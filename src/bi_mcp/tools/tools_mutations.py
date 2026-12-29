"""Mutating tools — fire triggers, drive PTZ presets, flip profiles.

Only loaded when ``BI_MCP_ALLOW_MUTATIONS=1`` (see ``registry._MUTATION_MODULES``).
When the flag is off, this module is never imported — the tools simply do
not exist on the MCP surface.

Operating rules (see AGENTS.md § Mutation patterns):

  * **Read before write.** Always confirm state (e.g. ``bi_get_ptz_status``)
    before calling a mutation, so the LLM can verify the action targets the
    right object.
  * **Verify after write.** Re-read state to confirm the change landed.
  * **Revert global state before turn-end.** If you flip a profile, flip it
    back unless the user explicitly asked for a persistent change.
  * **Don't loop ``bi_trigger_camera``.** Each call generates a real alert
    that pollutes the user's database. Trigger once, observe, move on.
"""

from __future__ import annotations

import contextlib
import functools
import re
import time
from typing import Any, Iterator

import jsonschema

from .. import shapers
from .. import reg as reg_mod
from ..client import (
    BiClients,
    _elide_caller_text,
    bi_authored_reason,
    is_terminal_status_message,
)
from ..errors import (
    BiAdminAuthFailed,
    BiAuthFailed,
    BiBadRequest,
    BiError,
    BiMutationsDisabled,
    BiUnreachable,
    BiVerifyInconclusive,
)
from ..utils.logging import log_tool_usage
from .registry import mutations_enabled, register_tool
from .tools_status import COMMON_SCHEMA


def _require_mutations() -> None:
    """Defensive guard. The registry already skips this module when mutations
    are off — this only fires if a caller bypasses the registry."""
    if not mutations_enabled():
        raise BiMutationsDisabled(
            "Mutating tools require BI_MCP_ALLOW_MUTATIONS=1 in bi-mcp/.env"
        )


def _lock_number(value: Any) -> int | None:
    """`lock` as a number: `status` sends it as text, `camconfig` as an integer.
    None for anything else, so 1.8 or true is unreadable instead of 1."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    return value if _is_int(value) else None


# In the description of every tool that can hand back previous values.
_WRITE_CONTRACT = (
    "Refused, with nothing sent, if the current value can't be read first. "
    "verified:false (see verify_error_kind) means the change wasn't confirmed; "
    "ok:false means the reply was lost or unclear, so the write may have run. "
    "With raw=true both raise an error that lists the previous values (except a "
    "reboot Blue Iris accepted, where missing the stream drop is normal). In all "
    "of these cases re-read the state before sending anything again. "
)


@contextlib.contextmanager
def _fresh_admin(client: BiClients) -> Iterator[Any]:
    """A new admin session for what is read before a write. The session that
    wrote last can read old values for 2-3 s (see fresh_admin_session)."""
    try:
        with client.fresh_admin_session() as fresh:
            yield fresh
    except BiAdminAuthFailed:
        raise
    except BiAuthFailed as e:
        raise BiAdminAuthFailed(str(e)) from e


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _send_write(send: Any, cmd: str, **payload: Any) -> tuple[dict[str, Any], str | None]:
    """Send a write. Returns ``(reply, None)``, or ``({}, why)`` if the reply
    was lost: the write may have run, so the caller must still verify it and
    hand back the previous values. A refused or unsent write raises."""
    try:
        return send(cmd, **payload), None
    except BiError as e:
        if not e.reply_lost:
            raise
        return {}, str(e)


def _send_once(tool: str, check: str, send: Any, cmd: str, **payload: Any) -> dict[str, Any]:
    """Send a write that has no previous value to hand back. A lost reply raises,
    and says the write may have run: these tools act again on a second send."""
    raw, lost = _send_write(send, cmd, **payload)
    if lost:
        raise BiError(
            f"{tool}: the write was sent, but its reply was lost ({lost}). It may have run. {check}",
            hint="Don't resend it blindly: a second one may run as well.",
        )
    return raw


def _raw_reply(tool: str, raw: Any, lost: str | None, problem: str | None, previous: str) -> Any:
    """The ``raw=true`` result of a write. A raw reply has nowhere to carry a
    lost or unclear reply or a failed verify, so those raise, with the previous
    values."""
    after = problem or "The read-back shows the change."
    if lost:
        what = f"the write was sent, but its reply was lost ({lost}). {after}"
    elif raw.get("result") != "success":
        what = f"Blue Iris did not confirm the write (no 'success' in its reply). {after}"
    elif problem:
        what = f"Blue Iris replied to the write, but it could not be verified: {problem}"
    else:
        return {**raw, "data": reg_mod.hide_address_secrets(raw["data"])} if "data" in raw else raw
    raise BiError(
        f"{tool}: {what} Check the current state before retrying. Previous values: {previous}."
    )


def _pick_clipcreate_client(client: BiClients):
    """Return the BiClient whose user has the `clipcreate` capability.

    The BI `export` cmd is gated on the per-user **`clipcreate`** privilege
    (the "Create clips" checkbox on the Users page — manual § 6605), NOT
    on `admin`. Both axes are independent: a non-admin user with
    `clipcreate=true` can export, and an admin user with `clipcreate=false`
    cannot.

    Selection order:

      1. If an explicit admin client is configured, log it in and try it
         FIRST. The operator set `BI_ADMIN_USER` intentionally — and a
         stale/locked `BI_USER` credential must not prevent the admin
         account from being used for export.
      2. If the admin candidate doesn't qualify (or isn't configured),
         fall back to the read client (logging it in if needed).
      3. Both candidates have their `login_data` checked against
         `clipcreate`. If either reports `true`, that client is picked.
      4. If a candidate's `login_data` *omits* the `clipcreate` key
         (older BI builds may), treat the field as unknown and accept
         the candidate — defer the access decision to BI rather than
         refuse spuriously.
      5. Raise `BiBadRequest` only after every configured user has been
         consulted and none qualifies.

    Returns the picked `BiClient` (not a `BiClients` pair). Callers use
    `picked.call_raw("export", ...)` directly.
    """
    def _has_clipcreate(login_data: Any) -> bool | None:
        """True/False if the field is present; None if BI didn't include it."""
        if not isinstance(login_data, dict) or "clipcreate" not in login_data:
            return None
        return bool(login_data["clipcreate"])

    explicit_admin = client._explicit_admin  # noqa: SLF001
    read_client = client.read

    # Lazy-login helpers wrapped so a failed read login doesn't taint the
    # admin path (and vice versa). Each helper returns the BiClient on
    # success or None if its login_data still isn't usable afterward.
    def _ensure_login(bic, on_auth_fail_reraise_as=None):
        if bic.login_data is not None:
            return bic
        from ..errors import BiAuthFailed
        try:
            bic.ensure_login()
        except BiAuthFailed as e:
            if on_auth_fail_reraise_as is not None:
                raise on_auth_fail_reraise_as(str(e)) from e
            raise
        return bic if bic.login_data is not None else None

    candidates: list[tuple[str, Any]] = []  # (label, BiClient or None)
    auth_failure: Exception | None = None  # remember the first soft-fail

    # --- Try explicit admin FIRST when configured. -------------------------
    # This is the split-account shape (configuration shape 1, see BiClients
    # docstring). If BI_USER is stale, we must not touch it before giving
    # the admin a chance.
    if explicit_admin is not None:
        from ..errors import BiAdminAuthFailed, BiAuthFailed
        try:
            _ensure_login(explicit_admin, on_auth_fail_reraise_as=BiAdminAuthFailed)
            candidates.append(("admin", explicit_admin))
        except BiAuthFailed as e:
            # Don't bail yet — the read client may still be able to export.
            # Remember the failure so the final error message reflects it.
            auth_failure = e

    # --- Decide whether to also consult the read client. -------------------
    # Optimisation: if the admin already qualifies, skip the read login
    # entirely (P2 fix). Only fall through to read when the admin didn't
    # work OR isn't configured.
    admin_qualifies = (
        explicit_admin is not None
        and explicit_admin.login_data is not None
        and _has_clipcreate(explicit_admin.login_data) is True
    )

    if not admin_qualifies:
        try:
            _ensure_login(read_client)
            candidates.append(("read", read_client))
        except Exception as e:
            # If we already have an admin candidate (logged in OK above),
            # don't kill the whole call on a read-login failure — let the
            # admin path try. Otherwise re-raise — there's no usable client.
            if not candidates:
                raise
            if auth_failure is None:
                auth_failure = e  # surface in final error if needed

    # --- First pass: pick the first candidate that explicitly qualifies. ---
    for _label, bic in candidates:
        if _has_clipcreate(bic.login_data) is True:
            return bic

    # --- Second pass: accept candidates with the field missing. ------------
    for _label, bic in candidates:
        if _has_clipcreate(bic.login_data) is None:
            return bic

    # --- No candidate qualifies. Build a helpful diagnostic. ---------------
    if not candidates:
        # Both logins failed. Surface the first auth failure verbatim — it's
        # the actionable signal (creds wrong, BI unreachable, etc.).
        if auth_failure is not None:
            raise auth_failure  # noqa: TRY301 (re-raise captured)
        raise BiBadRequest(
            "bi_export_clip could not authenticate any Blue Iris user "
            "(no candidates logged in successfully)."
        )

    user_descriptions = []
    for label, bic in candidates:
        user = (bic.login_data or {}).get("user") or f"<{label} user>"
        user_descriptions.append(f"'{user}' ({label})")
    raise BiBadRequest(
        "bi_export_clip requires the 'Create clips' privilege on the Blue "
        "Iris user that runs the export. Checked: "
        + ", ".join(user_descriptions) + ". None has `clipcreate=true`. The "
        "BI `export` cmd is gated on this capability independently of admin "
        "(manual § 6605: 'A user must have the Create clips privilege in "
        "order to create snapshots, create manual video recordings, or to "
        "crop and export video'). Fix: BI Console → Settings → Users → "
        "<the chosen user> → check 'Create clips' → OK. Then restart the MCP "
        "server: it reads permissions only when it logs in."
    )


# ---------------------------------------------------------------------------
# bi_trigger_camera — fire a synthetic camera trigger
# ---------------------------------------------------------------------------


@log_tool_usage("bi_trigger_camera")
def _tool_trigger_camera(client: BiClients, args: dict) -> Any:
    _require_mutations()
    camera = args.get("camera")
    if not camera:
        raise BiBadRequest(
            "bi_trigger_camera requires a 'camera' argument (camera short name)"
        )
    # BI 5.9.9.71 gates the `trigger` cmd behind admin (returns "Access denied"
    # for non-admin users), even though the manual doesn't flag it as such.
    # Route through admin so the fresh-process lazy-probe works correctly.
    if client.resolve_admin() is None:
        from ..errors import BiAdminRequired
        raise BiAdminRequired(
            "bi_trigger_camera requires admin Blue Iris credentials; the "
            "`trigger` JSON cmd is gated behind admin. Set BI_ADMIN_USER/"
            "BI_ADMIN_PASS in bi-mcp/.env, or grant admin to BI_USER."
        )
    _find_camera(client.admin_call("camlist"), camera, "bi_trigger_camera")
    payload: dict[str, Any] = {"camera": camera}
    # Per BI manual § *trigger*: `memo` and `jpeg` are optional pass-through
    # fields that set the alert's database memo / use a supplied JPEG.
    for k in ("memo", "jpeg"):
        if k in args:
            payload[k] = args[k]
    raw = _send_once(
        "bi_trigger_camera",
        "Look for the alert with bi_list_alerts before triggering again.",
        client.admin_call_raw, "trigger", **payload,
    )  # fmt: skip
    if args.get("raw"):
        return raw
    return shapers.shape_trigger_result(raw)


# ---------------------------------------------------------------------------
# bi_set_ptz_preset — recall a PTZ preset
# ---------------------------------------------------------------------------


@log_tool_usage("bi_set_ptz_preset")
def _tool_set_ptz_preset(client: BiClients, args: dict) -> Any:
    _require_mutations()
    camera = args.get("camera")
    if not camera:
        raise BiBadRequest(
            "bi_set_ptz_preset requires a 'camera' argument (camera short name)"
        )
    preset = args.get("preset")
    if preset is None:
        raise BiBadRequest("bi_set_ptz_preset requires a 'preset' number (1-20)")
    try:
        preset_int = int(preset)
    except (TypeError, ValueError) as e:
        raise BiBadRequest(f"'preset' must be an integer (got {preset!r})") from e
    if not (1 <= preset_int <= 20):
        raise BiBadRequest(f"'preset' must be 1..20 (got {preset_int})")

    _find_camera(client.call("camlist"), camera, "bi_set_ptz_preset")
    # Per BI manual § *ptz*: button 101..120 = "Go to preset position 1..20".
    button = 100 + preset_int
    raw = _send_once(
        "bi_set_ptz_preset",
        "Check bi_get_ptz_status before sending it again.",
        client.call_raw, "ptz", camera=camera, button=button,
    )  # fmt: skip
    if args.get("raw"):
        return raw
    shaped = shapers.shape_ptz_command_result(raw)
    shaped["camera"] = camera
    shaped["preset"] = preset_int
    return shaped


# ---------------------------------------------------------------------------
# bi_set_profile — flip the active global profile
# ---------------------------------------------------------------------------


def _current_profiles(session: Any) -> list[Any]:
    """The profile names, by number, from a new login. The ones from the first
    login go stale when profiles are renamed or reordered."""
    with session() as fresh:
        names = fresh.ensure_login().get("profiles")
    if not isinstance(names, list) or not names:
        raise BiError(
            "bi_set_profile refused: the profile names could not be read. Nothing "
            "was sent. Retry once Blue Iris is responsive."
        )
    return names


def _profile_from_text(text: str, names: list[Any]) -> int:
    """The one number `text` can mean. Collects every reading, as a number, as -1
    and as each profile's name (ignoring case and padding), before choosing."""
    key = text.strip().casefold()
    readings = {n for n in range(-1, 8) if key == str(n)}
    if key:
        readings |= {
            i
            for i, name in enumerate(names)
            if isinstance(name, str) and name.strip().casefold() == key
        }
    if len(readings) != 1:
        raise BiBadRequest(
            f"'profile' {text!r} must mean exactly one profile, but could mean "
            f"{sorted(readings) or 'none'}. Nothing was sent. Use a name no other "
            f"profile shares, or the number as an integer. Available: {names!r}"
        )
    return readings.pop()


@log_tool_usage("bi_set_profile")
def _tool_set_profile(client: BiClients, args: dict) -> Any:
    _require_mutations()
    profile = args.get("profile")
    if profile is None:
        raise BiBadRequest(
            "bi_set_profile requires a 'profile' argument (profile number 0-7, "
            "or -1 to toggle schedule hold/run)"
        )
    # Per BI manual § *status*: profile is "a single digit 0-7 for the profile
    # number to set temporarily, send again to hold; or -1 to toggle the
    # hold/run state". Three behaviors are possible:
    #   * profile=N where N != current profile → switch to N, lock stays 0/run
    #   * profile=N where N == current profile → engage schedule hold (lock=1)
    #     (this is the BI "send again to hold" semantic — and the only way
    #     to enter hold via JSON; there is no `lock=0/1` arg on `status`)
    #   * profile=-1 → toggle hold/run state. With lock=0 → lock=1, vice versa.
    # Profiles are addressed by *number*, not by name, at the JSON level; we
    # accept names too for ergonomics and resolve them via the login data.
    # The admin login if there is one. Otherwise BI_USER, if Blue Iris lets it
    # change the profile (`changeprofile`, manual § login and § Users).
    admin = client.resolve_admin() is not None
    if not admin and (client.login_data or {}).get("changeprofile") is not True:
        from ..errors import BiAdminRequired
        raise BiAdminRequired(
            "bi_set_profile needs a login that may change the profile: tick "
            "'Profile/Schedule changes' for BI_USER in Blue Iris (Settings > Users), or set "
            "BI_ADMIN_USER/BI_ADMIN_PASS in bi-mcp/.env."
        )
    session = functools.partial(_fresh_admin, client) if admin else client.fresh_read_session

    if _is_int(profile):
        profile_num = profile
    elif isinstance(profile, str):
        profile_num = _profile_from_text(profile, _current_profiles(session))
    else:
        raise BiBadRequest(
            f"'profile' must be -1, 0..7, or a profile name (got {profile!r})"
        )

    if not (-1 <= profile_num <= 7):
        raise BiBadRequest(
            f"'profile' must be -1 or 0..7 (got {profile_num})"
        )

    # MANDATORY pre-read. Two things depend on it: (a) the agent needs both
    # `previous_profile` AND `previous_lock` to revert (BI's `status` has
    # two state axes that can both change); (b) we refuse no-op same-profile
    # calls before they enter hold-toggle territory by accident.
    with session() as fresh:
        pre = fresh.call("status")
    pre = pre if isinstance(pre, dict) else {}
    previous_profile = pre.get("profile")
    previous_lock = _lock_number(pre.get("lock"))
    if not _is_int(previous_profile) or previous_lock is None:
        raise BiError(
            "bi_set_profile refused: the current profile and lock could not be "
            "read, so the change could be neither verified nor undone. Nothing "
            "was sent. Retry once Blue Iris is responsive."
        )

    # Refuse the BI "send same profile to engage hold" footgun. The agent
    # almost never intends this, and there is no clean revert from the
    # subsequent lock state without a separate -1 toggle. If the user
    # genuinely wants to enter hold, they should call with profile=-1.
    if profile_num != -1 and profile_num == previous_profile:
        raise BiBadRequest(
            f"bi_set_profile requested profile={profile_num}, which is already "
            f"the active profile. BI interprets 'send same profile again' as "
            f"'engage schedule hold' — refusing to fire this no-op-that-becomes-hold "
            f"silently. To toggle hold/run, call with profile=-1. To verify the "
            f"current profile, use bi_get_status."
        )

    raw, lost = _send_write(
        client.admin_call_raw if admin else client.call_raw, "status", profile=profile_num
    )

    # MANDATORY post-write verify, via a fresh admin session + verify_call
    # (the verify-after-write pattern shared with bi_set_camera). Once the
    # write was accepted nothing below raises on verify trouble: `ok` stays
    # write-acceptance, verify uncertainty goes in `verified` +
    # `verify_error_kind`, and previous_profile/previous_lock are always
    # returned so the agent can revert. Raising here used to drop the
    # revert data and, for -1, invite a retry that toggled hold twice.
    actual_profile: Any = None
    actual_lock: int | None = None
    verified: bool
    verify_error_kind: str | None = None
    verify_error: str | None = None
    try:
        with client.fresh_admin_session() if admin else client.fresh_read_session() as fresh:
            post = client.verify_call(fresh, "status")
    except BiError as e:
        # ANY verify-side failure — auth/unreachable blips (typed
        # BiVerifyInconclusive) and the structural ones verify_call lets
        # through (HTTP 5xx, non-JSON, 404) — happens after BI accepted the
        # write, so it must not drop the revert data. Loud via kind+message.
        verified = False
        verify_error_kind = (
            e.kind if isinstance(e, BiVerifyInconclusive) else "verify_error"
        )
        verify_error = f"{type(e).__name__}: {e}"
    else:
        actual_profile = post.get("profile") if isinstance(post, dict) else None
        actual_lock = _lock_number(post.get("lock") if isinstance(post, dict) else None)
        if not _is_int(actual_profile) or actual_lock is None:
            actual_profile = None
            verified = False
            verify_error_kind = "verify_error"
            verify_error = "the read-back had no usable profile and lock."
        elif profile_num == -1:
            # We toggled hold/run. Verify lock changed direction.
            if actual_lock == previous_lock:
                verified = False
                verify_error_kind = "verify_mismatch"
                verify_error = (
                    f"profile=-1 was meant to toggle schedule hold/run, but "
                    f"post-write lock={actual_lock!r} matches previous lock="
                    f"{previous_lock!r}. Check bi_get_status before retrying — "
                    "a second -1 toggles again."
                )
            else:
                verified = True
        elif actual_profile != profile_num:
            verified = False
            verify_error_kind = "verify_mismatch"
            verify_error = (
                f"sent profile={profile_num} but post-write status shows "
                f"profile={actual_profile!r}. The change may have been blocked "
                f"by a schedule hold (lock={actual_lock!r}) or refused by Blue "
                f"Iris. Previous profile was {previous_profile}."
            )
        else:
            verified = True

    if args.get("raw"):
        return _raw_reply(
            "bi_set_profile", raw, lost, verify_error,
            f"profile={previous_profile}, lock={previous_lock}",
        )  # fmt: skip
    shaped = shapers.shape_profile_set_result(raw, previous_profile=previous_profile)
    if lost:
        shaped["reason"] = f"{lost}. {shaped['reason']}"
    # Surface the post-write state. `previous_profile`, `previous_lock` and
    # `lock` are included so the agent can revert either axis cleanly.
    shaped["profile"] = actual_profile
    shaped["lock"] = actual_lock
    shaped["previous_profile"] = previous_profile
    shaped["previous_lock"] = previous_lock
    shaped["verified"] = verified
    if verify_error_kind is not None:
        shaped["verify_error_kind"] = verify_error_kind
        shaped["verify_error"] = verify_error
    return shaped


# ---------------------------------------------------------------------------
# bi_export_clip — async MP4/AVI/WMV export from a clip range
# ---------------------------------------------------------------------------


# Manual § *export* (BlueIris_Manual.md § 8963). Three call modes:
#   mode="create" → submit a new export job. Returns {item: {path:"@record",
#                   status:"queued"|...}}; agent polls via mode="status".
#   mode="status" → poll one queued/active/done/error item by its export
#                   @record path. Returns {item: {...}}.
#   mode="list"   → no path; returns the full export queue as {items: [...]}.
#
# The destructive `delete=true` flag from the BI cmd is intentionally NOT
# exposed (AGENTS.md Rule 5 — point users at the BI UI for destructive ops,
# consistent with our non-wrap of delalert/delclip/moveclip).

_EXPORT_FORMATS = {0: "AVI", 1: "MP4", 2: "WMV", 3: "BVR"}


def _validate_timelapse(spec: str) -> None:
    """Manual § *export*: timelapse is 'A.B@C.D' — input-fps@output-fps.
    Both halves must parse as positive floats."""
    if "@" not in spec:
        raise BiBadRequest(
            f"'timelapse' must be in 'input_fps@output_fps' form (e.g. '2.0@30.0'); got {spec!r}"
        )
    in_s, out_s = spec.split("@", 1)
    try:
        in_f = float(in_s)
        out_f = float(out_s)
    except ValueError as e:
        raise BiBadRequest(
            f"'timelapse' halves must be floats; got {spec!r}"
        ) from e
    if in_f <= 0 or out_f <= 0:
        raise BiBadRequest(
            f"'timelapse' fps values must be > 0; got {spec!r}"
        )


def _build_export_payload(args: dict) -> dict[str, Any]:
    """Build the JSON payload for an `export` create call.

    Validates everything the manual documents up front so the agent gets a
    typed error instead of a BI-flavored one. Cross-field rules:

      * reencode=false is incompatible with format=WMV (2), overlay=true,
        and any timelapse value.
      * timelapse is incompatible with audio=true and reencode=false.
    """
    path = args.get("path")
    if not path:
        raise BiBadRequest(
            "bi_export_clip mode='create' requires a 'path' (the source clip's "
            "@record id, e.g. from bi_list_clips or bi_list_alerts)"
        )
    startms = args.get("startms")
    if startms is None:
        raise BiBadRequest(
            "bi_export_clip mode='create' requires 'startms' (start position "
            "in ms inside the source clip; BI snaps to the nearest keyframe)"
        )
    try:
        startms_int = int(startms)
    except (TypeError, ValueError) as e:
        raise BiBadRequest(f"'startms' must be an integer (got {startms!r})") from e
    if startms_int < 0:
        raise BiBadRequest(f"'startms' must be >= 0 (got {startms_int})")

    payload: dict[str, Any] = {"path": path, "startms": startms_int}

    if "msec" in args and args["msec"] is not None:
        try:
            msec_int = int(args["msec"])
        except (TypeError, ValueError) as e:
            raise BiBadRequest(f"'msec' must be an integer (got {args['msec']!r})") from e
        if msec_int <= 0:
            raise BiBadRequest(f"'msec' must be > 0 (got {msec_int}); omit it to export to end of file")
        payload["msec"] = msec_int

    fmt = args.get("format")
    if fmt is not None:
        try:
            fmt_int = int(fmt)
        except (TypeError, ValueError) as e:
            raise BiBadRequest(f"'format' must be an integer 0-3 (got {fmt!r})") from e
        if fmt_int not in _EXPORT_FORMATS:
            raise BiBadRequest(
                f"'format' must be 0=AVI, 1=MP4, 2=WMV, 3=BVR (got {fmt_int})"
            )
        payload["format"] = fmt_int
    else:
        fmt_int = 1  # MP4 default per manual

    profile = args.get("profile")
    if profile is not None:
        try:
            profile_int = int(profile)
        except (TypeError, ValueError) as e:
            raise BiBadRequest(f"'profile' must be an integer 0-2 (got {profile!r})") from e
        if not (0 <= profile_int <= 2):
            raise BiBadRequest(f"'profile' must be 0-2 (got {profile_int})")
        payload["profile"] = profile_int

    audio = args.get("audio")
    overlay = args.get("overlay")
    reencode = args.get("reencode")
    timelapse = args.get("timelapse")

    if audio is not None:
        payload["audio"] = bool(audio)
    if overlay is not None:
        payload["overlay"] = bool(overlay)
    if reencode is not None:
        payload["reencode"] = bool(reencode)
    if timelapse is not None:
        if not isinstance(timelapse, str):
            raise BiBadRequest(
                f"'timelapse' must be a string like '2.0@30.0' (got {type(timelapse).__name__})"
            )
        _validate_timelapse(timelapse)
        payload["timelapse"] = timelapse

    # Cross-field rules from manual § *export*:
    if reencode is False:
        if fmt_int == 2:
            raise BiBadRequest(
                "reencode=false is incompatible with format=2 (WMV); per BI manual "
                "§ *export*, 'direct-to-disk' export cannot transcode to WMV"
            )
        if overlay is True:
            raise BiBadRequest(
                "reencode=false is incompatible with overlay=true; per BI manual § *export*"
            )
        if timelapse is not None:
            raise BiBadRequest(
                "reencode=false is incompatible with timelapse; per BI manual § *export*"
            )
    if timelapse is not None:
        # audio defaults to true at BI; refuse the combo unless caller passed audio=false explicitly.
        if audio is not False:
            raise BiBadRequest(
                "timelapse is incompatible with audio=true (the default); per BI manual "
                "§ *export*, pass audio=false alongside timelapse"
            )
        if reencode is False:
            # already caught above, but keep the symmetric check for clarity
            raise BiBadRequest(
                "timelapse is incompatible with reencode=false; per BI manual § *export*"
            )

    return payload


@log_tool_usage("bi_export_clip")
def _tool_export_clip(client: BiClients, args: dict) -> Any:
    _require_mutations()

    mode = args.get("mode", "create")
    if mode not in ("create", "status", "list"):
        raise BiBadRequest(
            f"bi_export_clip 'mode' must be 'create', 'status', or 'list' (got {mode!r})"
        )

    # Pick the BI user that actually has `clipcreate`. BI gates the `export`
    # cmd on this capability independently of admin (manual § 6605); this
    # tool used to refuse non-admin users with `clipcreate=true`, which is
    # wrong — they're a supported configuration. See `_pick_clipcreate_client`
    # for the selection order. The picker also handles the preflight error
    # for users that lack clipcreate, with a typed BiBadRequest naming every
    # candidate it checked.
    picked = _pick_clipcreate_client(client)

    if mode == "list":
        # No `path` → BI returns the full export-queue array.
        raw = picked.call_raw("export")
    elif mode == "status":
        path = args.get("path")
        if not path:
            raise BiBadRequest(
                "bi_export_clip mode='status' requires 'path' (the export @record "
                "returned by a prior mode='create' call). Omit path + use mode='list' "
                "to see the whole queue."
            )
        # A polled export's lifecycle ends *outside* the export-queue namespace:
        # once BI marks the job done, `cmd=export,path=@…` returns
        # `{result:"fail", reason:"Clip not BVR"}` (see AGENTS.md Rule 6.5).
        # `BiClient.call_raw` raises a **bare `BiError`** on `result:"fail"`,
        # which would otherwise force every polling loop into try/except. Catch
        # ONLY that specific reason and shape it back as `{ok:false, reason:…}`.
        #
        # Three-layer narrowing:
        #
        #   (a) `type(e) is BiError` — bare base class only. Every other
        #       failure path raises a typed *subclass* of `BiError`
        #       (`BiUnreachable`, `BiAuthFailed`/`BiAdminAuthFailed`,
        #       `BiBadRequest`, `BiNotFound`), and those must propagate so
        #       polling loops surface real outages instead of mistaking a
        #       network fault for "export completed".
        #
        #   (b) The exception message must report a known terminal status
        #       (`"Clip not BVR"` is the BI reason for queue graduation
        #       observed in 5.9.9.71). Other `result:"fail"` reasons —
        #       stale/typoed `@record`, "Not found", BI-side rate limits,
        #       etc. — also raise bare BiError, but they are NOT the
        #       documented graduation case. Silently shaping them as
        #       `{ok:false}` would let a caller mistake "BI rejected your
        #       path" for "export completed".
        #
        #       The check delegates to `is_terminal_status_message` — the
        #       same `_TERMINAL_STATUSES` source the client classifies
        #       against. A literal `"Clip not BVR" in str(e)` here matched
        #       only one casing, so `"CLIP NOT BVR"` classified terminal
        #       (no re-login) and then raised instead of returning the
        #       documented envelope. Sharing the predicate also means a
        #       status added to `_TERMINAL_STATUSES` reaches both sides
        #       with no second edit here.
        #
        #   (c) `raw=True` must surface the typed BiError verbatim — we
        #       cannot fabricate an envelope here because the `raw` contract
        #       (per `tools_status.py`) is "the exact BI payload", and once
        #       BI rejected the cmd there *is* no BI payload to return.
        #       The shaped path keeps the `{ok:false}` ergonomic behavior;
        #       raw callers see the underlying error.
        try:
            raw = picked.call_raw("export", path=path)
        except BiError as e:
            if type(e) is not BiError:
                raise  # typed subclass — durable failure, not a queue miss
            if not is_terminal_status_message(str(e)):
                raise  # bare BiError but unknown reason — also surface it
            if args.get("raw"):
                raise  # raw=true contract: no fabricated envelopes
            raw = {"result": "fail", "data": {"reason": str(e)}}
    else:  # create
        payload = _build_export_payload(args)
        raw = _send_once(
            "bi_export_clip",
            "Look for the job with mode='list' before exporting again.",
            picked.call_raw, "export", **payload,
        )  # fmt: skip

    if args.get("raw"):
        return raw
    shaped = shapers.shape_export_result(raw)
    shaped["mode"] = mode
    return shaped


# ---------------------------------------------------------------------------
# bi_update_record — set memo / flags on one alert or clip
# ---------------------------------------------------------------------------


# Manual § *update* (BlueIris_Manual.md § 9317): adjust a database entry by
# its @record path. Sets `memo` (≤35 chars) and toggles flag bits via the
# (flags, mask) pair. We expose two ergonomic layers:
#
#   * Raw: `flags` + `mask` integers, passed straight through. BI applies
#     mask to select which bits change and flags for the on/off state.
#   * Named bits: booleans `flagged`, `protected`, `archive`, `export_flag`
#     compile into a (flags, mask) pair under the hood so the agent doesn't
#     have to do bitmath.
#
# The named and raw paths are mutually exclusive — mixing them produces a
# (flags, mask) pair whose semantics are easy to get wrong, so we reject
# the combination up front. Manual-listed internal-use fields
# (`exportfolder`, `exportprofile`, `timelapseprofile`, `date`) are
# intentionally NOT exposed in v1 — the manual calls them out as internal
# and no curation workflow needs them. Add later if a real use case appears.

_FLAG_BITS: dict[str, int] = {
    "flagged": 2,
    "protected": 4,
    "archive": 64,
    "export_flag": 512,
}

_MEMO_MAX = 35  # Manual § *update*: "up to 35 characters"


def _build_update_payload(args: dict) -> dict[str, Any]:
    """Validate args, return the BI payload."""
    path = args.get("path")
    if not path:
        raise BiBadRequest(
            "bi_update_record requires 'path' (the @record id of the alert or "
            "clip to update; e.g. from bi_list_alerts or bi_list_clips)"
        )
    if not isinstance(path, str) or not path.startswith("@"):
        raise BiBadRequest(
            f"'path' must be an @record string (got {path!r}). @records come "
            "from bi_list_alerts / bi_list_clips."
        )

    payload: dict[str, Any] = {"path": path}

    # --- memo ---------------------------------------------------------------
    if "memo" in args and args["memo"] is not None:
        memo = args["memo"]
        if not isinstance(memo, str):
            raise BiBadRequest(
                f"'memo' must be a string (got {type(memo).__name__})"
            )
        if len(memo) > _MEMO_MAX:
            raise BiBadRequest(
                f"'memo' must be ≤{_MEMO_MAX} characters per BI manual § *update* "
                f"(got {len(memo)})"
            )
        payload["memo"] = memo

    # --- flags / mask -------------------------------------------------------
    raw_flags = args.get("flags")
    raw_mask = args.get("mask")
    raw_pair_present = raw_flags is not None or raw_mask is not None

    named_present = {name: args.get(name) for name in _FLAG_BITS if args.get(name) is not None}

    if raw_pair_present and named_present:
        raise BiBadRequest(
            "bi_update_record: pass either raw 'flags'+'mask' OR named flag args "
            f"({'/'.join(_FLAG_BITS)}), not both. Mixing the two produces "
            "ambiguous bit semantics."
        )

    if raw_pair_present:
        if raw_flags is None or raw_mask is None:
            raise BiBadRequest(
                "bi_update_record: 'flags' and 'mask' must be passed together. "
                "'mask' picks which bits to change; 'flags' picks the on/off state "
                "of those bits. Pass one without the other and BI's semantics "
                "are undefined."
            )
        try:
            flags_int = int(raw_flags)
            mask_int = int(raw_mask)
        except (TypeError, ValueError) as e:
            raise BiBadRequest(
                f"'flags' and 'mask' must be integers (got flags={raw_flags!r}, mask={raw_mask!r})"
            ) from e
        if not (0 <= flags_int <= 0xFFFFFFFF):
            raise BiBadRequest(f"'flags' must be in 0..0xFFFFFFFF (got {flags_int})")
        if not (0 <= mask_int <= 0xFFFFFFFF):
            raise BiBadRequest(f"'mask' must be in 0..0xFFFFFFFF (got {mask_int})")
        payload["flags"] = flags_int
        payload["mask"] = mask_int
    elif named_present:
        flags_int = 0
        mask_int = 0
        for name, value in named_present.items():
            if not isinstance(value, bool):
                raise BiBadRequest(
                    f"'{name}' must be a boolean (got {type(value).__name__})"
                )
            bit_value = _FLAG_BITS[name]
            mask_int |= bit_value
            if value:
                flags_int |= bit_value
        payload["flags"] = flags_int
        payload["mask"] = mask_int

    # --- at-least-one-mutation guard ---------------------------------------
    if "memo" not in payload and "flags" not in payload:
        raise BiBadRequest(
            "bi_update_record: no fields to update. Pass 'memo' and/or a flag "
            f"argument ({'/'.join(_FLAG_BITS)}, or raw 'flags'+'mask')."
        )

    return payload


# BI reason fragments (case-insensitive) that prove `clipstats` rejected the
# path because it isn't backed by a clip file (alert-only @records, etc.).
# Anything else from BI — including auth, unreachable, rate-limit, server
# error — must propagate with its original typed class so callers get the
# right recovery hint.
_CLIPSTATS_NOT_A_CLIP_FRAGMENTS = (
    "not bvr",      # observed in BI 5.9.9.71's export-graduation path
    "not a clip",   # defensive: undocumented but plausible BI phrasing
    "no clip",
)


# BI reasons that mean "the read user lacks the permission `update` needs",
# i.e. the ones that authorise the admin-credentialed retry below. Hoisted
# from the inline `or` they used to be spelled as so the SAME tuple can be
# handed to `_elide_caller_text`'s fragment guard — a needle that is a strict
# piece of one of these must not be elided, or it shreds the marker it is a
# piece of (`memo="authorized"` vs BI's own "Not authorized"). One tuple, so
# the matcher and its guard can never name different markers.
_UPDATE_ACCESS_DENIED_FRAGMENTS = (
    "access denied",
    "not authorized",
)


def _read_record_state(client: BiClients, path: str) -> tuple[Any, Any]:
    """Pre-read memo + flags for the target @record via `clipstats`.

    Returns ``(memo, flags)`` from BI's reply. Either may be ``None`` if BI
    didn't include the field.

    Exception handling is deliberately narrow:

      * **Typed subclasses** of ``BiError`` (``BiUnreachable``,
        ``BiAuthFailed``/``BiAdminAuthFailed``, ``BiBadRequest``,
        ``BiNotFound``, …) propagate unchanged. These represent durable
        infrastructure / auth / validation failures that need their own
        recovery path; remapping them to ``BiBadRequest`` would hide
        outages behind a misleading "alert-only" message.

      * A **bare** ``BiError`` whose message matches a known "not a clip"
        reason fragment is remapped to ``BiBadRequest`` with the v1
        "clip-backed records only" hint. This is the documented limit.

      * A bare ``BiError`` with any other reason is re-raised unchanged
        so transient/unknown BI faults surface with their original
        wording instead of being misclassified.
    """
    try:
        # A new session: the one that wrote last may read old values.
        with client.fresh_read_session() as fresh:
            raw = fresh.call("clipstats", path=path)
    except BiError as e:
        if type(e) is BiError:
            # Narrow to text BI actually authored before matching. Two
            # separate sources of caller-controlled text had to go:
            #
            #   * the wrapper (`"Blue Iris cmd=<cmd> failed: "`), stripped by
            #     the same anchored parse the terminal-status predicate uses —
            #     a second private copy of that parsing is how these two
            #     matchers drifted apart in the first place; and
            #   * `path` itself, which is free text and which BI ECHOES inside
            #     its own reason ("Not found: @no clip"). Extraction alone does
            #     not remove it, so `path` is elided from the reason too.
            #
            # Without both, the caller's own path manufactured the verdict:
            # `path="@no clip"` turned a plain "not found" into a confident
            # (and wrong) "your record isn't clip-backed".
            #
            # Substring semantics against the remaining text are KEPT on
            # purpose — BI's real not-a-clip wording is undocumented and
            # varies, so only the search SPACE is narrowed, not the match.
            # Elision goes through `_elide_caller_text` rather than a bare
            # `str.replace`: see that helper for why an empty/short needle
            # made a raw replace shred BI's own wording (false NEGATIVE).
            reason = _elide_caller_text(
                bi_authored_reason(str(e)), path, _CLIPSTATS_NOT_A_CLIP_FRAGMENTS
            )
            if any(frag in reason for frag in _CLIPSTATS_NOT_A_CLIP_FRAGMENTS):
                raise BiBadRequest(
                    f"bi_update_record pre-read: Blue Iris rejected {path!r} "
                    f"via clipstats as not a clip-backed record ({e}). v1 "
                    "supports clip-backed @records only. If this is an "
                    "alert-only @record, the tool will be extended; for now "
                    "use the BI UI."
                ) from e
        raise
    if not isinstance(raw, dict):
        return None, None
    data = raw.get("data") if "data" in raw else raw
    if not isinstance(data, dict):
        return None, None
    return data.get("memo"), data.get("flags")


def _record_problems(
    payload: dict[str, Any],
    old_memo: str,
    old_flags: int,
    memo: str,
    flags: int,
    preserve_flagged: bool,
) -> list[str]:
    """How a record differs from what this write should have left: the old
    record plus the change, and nothing else."""
    problems = []
    side_effects = []
    if memo != payload.get("memo", old_memo):
        if "memo" in payload:
            problems.append(
                f"sent memo={payload['memo']!r} but post-write clipstats shows memo={memo!r}."
            )
        else:
            side_effects.append("memo")
    mask = payload.get("mask", 0)
    want = (old_flags & ~mask) | (payload.get("flags", 0) & mask)
    names = {bit: name for name, bit in _FLAG_BITS.items()}
    for bit in (1 << n for n in range(32)):
        on = bool(flags & bit)
        if on == bool(want & bit):
            continue
        if mask & bit:
            problems.append(
                f"requested flag bit {bit} {'OFF' if on else 'ON'} but post-write "
                f"flags={flags} has it {'ON' if on else 'OFF'}."
            )
        # Only a memo write clears `flagged`, so the opt-out covers only that.
        elif bit in names and (
            preserve_flagged or "memo" not in payload or names[bit] != "flagged"
        ):
            side_effects.append(f"{names[bit]} {not on}->{on}")
    if side_effects:
        problems.append(
            f"Blue Iris also changed what wasn't asked for ({', '.join(side_effects)}). "
            "Restore it from the previous values."
        )
    return problems


@log_tool_usage("bi_update_record")
def _tool_update_record(client: BiClients, args: dict) -> Any:
    _require_mutations()
    payload = _build_update_payload(args)
    path = payload["path"]

    # Read-before-write (AGENTS.md Rule 1). Capture so the response can
    # surface previous_memo / previous_flags for revert, AND so we can
    # auto-preserve the `flagged` bit on memo-only writes (see below).
    previous_memo, previous_flags = _read_record_state(client, path)

    # --- Auto-preserve `flagged` on memo writes --------------------
    # BI 5.9.9.71 quirk (AGENTS.md Rule 7): sending `update` with only
    # `memo` (no flags/mask) silently clears the `flagged` bit. To avoid
    # losing user curation state on what looks like a harmless memo edit,
    # we synthesize a (flags, mask) pair that pins the `flagged` bit to
    # its current value whenever:
    #
    #   * the caller is changing memo,
    #   * the caller did NOT set the `flagged` bit themselves, and
    #   * `preserve_flagged` is not explicitly false.
    #
    # We pin ONLY the `flagged` bit (not all four) because that is the
    # only side effect characterized on this BI build. Expanding to other
    # bits would mutate state we haven't observed BI touching. Callers
    # who want raw BI semantics can pass `preserve_flagged=False`.
    # Validate `preserve_flagged` as a strict boolean. Truthy/falsy coercion
    # is unsafe here: this flag controls safety-critical branching (auto-pin
    # of the flagged bit AND the safety-net's flagged-drift carve-out). A
    # string `'false'` would coerce to True (preserving when caller meant
    # opt-out), and an int `1` is truthy but `1 is False` is False (so the
    # safety net would skip its carve-out). The named flag args validate
    # the same way — mirror that.
    if "preserve_flagged" in args:
        preserve_flagged = args["preserve_flagged"]
        if not isinstance(preserve_flagged, bool):
            raise BiBadRequest(
                f"'preserve_flagged' must be a boolean "
                f"(got {type(preserve_flagged).__name__})"
            )
    else:
        preserve_flagged = True
    needed = []
    # Both, whatever is being changed: Blue Iris can clear a flag on a memo write.
    if not isinstance(previous_memo, str):
        needed.append("memo")
    if not _is_int(previous_flags):
        needed.append("flags")
    if needed:
        raise BiError(
            f"bi_update_record on {path!r} refused: clipstats gave no usable "
            f"{' and '.join(needed)}, so the change could not be undone. Nothing "
            "was sent. Retry once Blue Iris is responsive."
        )
    flagged_was_preserved = False
    if (
        preserve_flagged
        and "memo" in payload
        and not payload.get("mask", 0) & _FLAG_BITS["flagged"]
    ):
        flagged_bit = _FLAG_BITS["flagged"]
        payload["mask"] = payload.get("mask", 0) | flagged_bit
        payload["flags"] = (payload.get("flags", 0) & ~flagged_bit) | (
            previous_flags & flagged_bit
        )
        flagged_was_preserved = True

    # First try via the read client. If BI rejects with admin-required-style
    # access denial, fall through to admin (mirrors what `trigger` turned out
    # to need on 5.9.9.71). The manual doesn't mark `update` as admin-only,
    # so optimistically attempt the lighter-privilege path first.
    try:
        raw, lost = _send_write(client.call_raw, "update", **payload)
    except BiError as e:
        # Narrow to text BI actually authored before matching — the SAME
        # anchoring the not-a-clip remap (`_read_record_state`) and the
        # export graduation guard (`is_terminal_status_message`) already use.
        # This is the third site of the identical hazard: `str(e)` carries
        # both the wrapper frame AND the caller's `path`, which BI echoes
        # back inside its own reason ("Not found: @access denied"). Matching
        # the whole message let a caller-planted path steer an
        # admin-credentialed retry of a MUTATION from what was really a
        # non-auth failure. Substring semantics against the REMAINDER are
        # kept on purpose — BI's real access-denial wording varies; only the
        # search space is narrowed, not the match.
        #
        # `memo` is elided alongside `path` because it is the OTHER
        # caller-controlled string in this very payload. Whether BI echoes a
        # rejected memo back is unverified on 5.9.9.71 — but the cost of
        # assuming it does not is an admin-credentialed retry of a mutation
        # steered by caller text, and the cost of assuming it does is at most
        # a real "access denied" going un-graduated when the caller happened
        # to put that phrase in their own memo (loud, and self-inflicted).
        # Defence in depth on the cheaper side of that trade.
        #
        # Both elisions carry this site's own marker tuple, so a needle that
        # is a strict PIECE of a marker is left alone: `memo="authorized"` is
        # 10 chars, clears the length floor, and would otherwise shred BI's
        # genuine "Not authorized" into "not  " — killing the very admin
        # retry this block exists to make, and (with no admin configured)
        # costing the caller the actionable `BiAdminRequired` below. See
        # `_is_marker_fragment`: a strict fragment carries no marker, so
        # skipping it cannot admit a forge.
        reason = bi_authored_reason(str(e))
        msg = _elide_caller_text(
            _elide_caller_text(reason, path, _UPDATE_ACCESS_DENIED_FRAGMENTS),
            str(payload.get("memo", "")),
            _UPDATE_ACCESS_DENIED_FRAGMENTS,
        )
        if type(e) is BiError and any(
            frag in msg for frag in _UPDATE_ACCESS_DENIED_FRAGMENTS
        ):
            if client.resolve_admin() is None:
                from ..errors import BiAdminRequired
                raise BiAdminRequired(
                    "bi_update_record was refused by Blue Iris on the read user "
                    "(Access denied). Configure admin credentials (BI_ADMIN_USER/"
                    "BI_ADMIN_PASS) and retry — the `update` cmd is gated on a "
                    "permission the read user lacks."
                ) from e
            raw, lost = _send_write(client.admin_call_raw, "update", **payload)
        else:
            raise

    # Verify-after-write (AGENTS.md Rule 2). Re-read clipstats and confirm
    # the requested changes landed. We deliberately use clipstats (not the
    # update reply) because BI's `update` echo can be partial.
    # The write was already sent, so trouble below is reported, not raised: the
    # caller still needs previous_memo / previous_flags to revert.
    post_memo: Any = None
    post_flags: Any = None
    verify_error_kind: str | None = None
    problems: list[str] = []
    try:
        post_memo, post_flags = _read_record_state(client, path)
    except BiError as e:
        if isinstance(e, BiUnreachable):
            verify_error_kind = "verify_unreachable"
        elif isinstance(e, BiAuthFailed):
            verify_error_kind = "verify_auth_blip"
        else:
            verify_error_kind = "verify_error"
        problems.append(f"post-write clipstats read failed: {e}")
    else:
        unusable = [
            name
            for name, ok in (("memo", isinstance(post_memo, str)), ("flags", _is_int(post_flags)))
            if not ok
        ]
        if unusable:
            verify_error_kind = "verify_error"
            problems.append(
                f"post-write clipstats had no usable {' and '.join(unusable)}, so the "
                "change can't be confirmed."
            )
        else:
            problems += _record_problems(
                payload, previous_memo, previous_flags, post_memo, post_flags, preserve_flagged
            )

    if args.get("raw"):
        return _raw_reply(
            "bi_update_record", raw, lost, " ".join(problems) or None,
            f"memo={previous_memo!r}, flags={previous_flags!r}",
        )  # fmt: skip
    shaped = shapers.shape_update_record_result(
        raw,
        previous_memo=previous_memo,
        previous_flags=previous_flags,
    )
    if lost:
        shaped["reason"] = f"{lost}. {shaped['reason']}"
    # Always surface the verified post-write state, even if BI's `update`
    # echo omitted it. clipstats is authoritative.
    shaped["path"] = path
    shaped["verified"] = not problems
    if problems:
        shaped["verify_error_kind"] = verify_error_kind or "verify_mismatch"
        shaped["verify_error"] = " ".join(problems)
    if post_memo is not None:
        shaped["memo"] = post_memo
    if isinstance(post_flags, int):
        shaped["flags"] = post_flags
        shaped["flags_decoded"] = {
            name: bool(post_flags & bit) for name, bit in _FLAG_BITS.items()
        }
    if flagged_was_preserved:
        shaped["flagged_auto_preserved"] = True
    return shaped


# ---------------------------------------------------------------------------
# bi_set_camera — wrap BI `camconfig` set-half
# ---------------------------------------------------------------------------


# Per-field semantics established by live probes 2026-05-22 against BI 5.9.9.71.
# Full table + cross-cutting rules in the auto-memory file
# ``reference_camconfig_set_half_semantics.md``. Read that before changing this
# tool — several fields have non-obvious behavior (output reply echoes the
# PRE-write value, pause codes are additive, reset is a stream-reload not a counter-reset, etc.).

# Pause input: BI accepts integer codes -1..10 (manual § *camconfig*). For
# ergonomics we also accept named strings — same shape as bi_set_profile.
# Names chosen to be short and unambiguous. The numeric code BI expects on the
# wire is the int on the right.
_PAUSE_NAMES: dict[str, int] = {
    "off": 0,
    "indefinite": -1,
    "30s": 1,
    "5m": 2,
    "30m": 3,
    "1h": 4,
    "2h": 5,
    "3h": 6,
    "5h": 7,
    "10h": 8,
    "24h": 9,
    "15m": 10,
}

# Ops whose only meaningful value is `true` — sending `false` makes no sense
# (you cannot "un-reboot"). The tool refuses `false` explicitly so a caller
# doesn't accidentally get a no-op success.
_TRUE_ONLY_OPS = frozenset({"reset", "reboot"})

# The op-key set — anything outside this is an unknown op. JSON-schema
# additionalProperties:false catches typos at the protocol layer, but this
# constant is the authoritative tool-side enumeration.
_OP_KEYS: frozenset[str] = frozenset({
    "hide", "enable", "audio", "output", "manrec", "pause",
    "profile", "lock", "reset", "reboot",
})

# Seen live on 5.9.9.71 (2026-12-29): a held profile (lock=1) survives
# disable/enable; after lock=false (reads back 2) the same cycle clears it.
_CLEAR_OVERRIDE = (
    "first send the profile you want with lock=false (it reads back lock=2), "
    "then enable=false, then enable=true"
)

# Ops verified via re-reading `camconfig` (BI's authoritative config snapshot).
# These fields are present in the camconfig reply AND propagate synchronously.
_VERIFY_VIA_CAMCONFIG: frozenset[str] = frozenset({
    "enable", "audio", "output", "profile_lock", "pause",
})

# Ops verified via `camlist` (the only read channel that exposes them).
# hide: hidden (sync)
# manrec: isManRec (sync)
_VERIFY_VIA_CAMLIST: frozenset[str] = frozenset({"hide", "manrec"})

# Ops verified by observing the camera stream transition (isOnline dip / FPS
# drop). `reset` reloads the stream (~5s); `reboot` reboots the hardware
# (~75s). Verify is best-effort here — we sample camlist briefly and surface
# what we observed.
_VERIFY_VIA_STREAM_DIP: frozenset[str] = frozenset({"reset", "reboot"})

# Write-side op name → read-side key in the camconfig reply. Most ops are
# symmetric (write 'audio' → read 'audio'). The exception is `enable`: BI
# accepts `enable` on the write but returns the state under `enabled` on
# the read. Phase 0 confirmed this is the only asymmetry among the camconfig-
# verified ops; the rest (audio, output, pause) match write↔read.
_CAMCONFIG_READ_KEY: dict[str, str] = {"enable": "enabled"}


def _coerce_pause(value: Any) -> int:
    """Accept BI pause code (int -1..10) or named string, return the int code.

    Raises BiBadRequest on invalid input.
    """
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
        value = int(value)  # the CLI passes text
    if isinstance(value, bool):
        # bool is a subclass of int in Python — refuse it explicitly so
        # `pause=True` doesn't quietly become pause=1 (add 30s).
        raise BiBadRequest(
            f"'pause' must be an int code -1..10 or a name "
            f"({'/'.join(_PAUSE_NAMES)}); got bool {value!r}"
        )
    if isinstance(value, int):
        if not (-1 <= value <= 10):
            raise BiBadRequest(
                f"'pause' int must be -1..10 (got {value}). "
                "Per BI manual: -1=indefinite, 0=off, 1=add30s, 2=add5m, "
                "3=add30m, 4=add1h, 5=add2h, 6=add3h, 7=add5h, 8=add10h, "
                "9=add24h, 10=add15m. NOTE: codes 1..10 are ADDITIVE — calling "
                "the same code twice extends the pause, doesn't replace it."
            )
        return value
    if isinstance(value, str):
        if value not in _PAUSE_NAMES:
            raise BiBadRequest(
                f"'pause' name {value!r} not recognized. "
                f"Valid names: {', '.join(_PAUSE_NAMES)}. Or pass an int -1..10."
            )
        return _PAUSE_NAMES[value]
    raise BiBadRequest(
        f"'pause' must be an int code -1..10 or a name string "
        f"(got {type(value).__name__})"
    )


def _pick_op(args: dict) -> tuple[str, dict[str, Any]]:
    """Validate args, return ``(op_name, write_payload_excluding_camera)``.

    Enforces:
      * camera is present and non-empty
      * exactly one op is specified (``profile`` + ``lock`` count as one)
      * ``lock`` is only valid with ``profile``
      * ``reset`` / ``reboot`` are only valid as ``true``
      * pause is coerced via _coerce_pause

    Returns the op name (used by the verify dispatcher and the shaper) and
    the BI-side payload to send (minus the ``camera`` key, which the caller
    adds).
    """
    # Don't re-add: BI accepts duplicate names, a duplicate wiped another
    # camera's config on a live install, and a rename that timed out may still
    # land later, so no check here can rule a duplicate out.
    if "rename" in args:
        raise BiBadRequest(
            "bi_set_camera no longer renames cameras: a duplicate name destroys "
            "another camera's config and can't be ruled out over the API. Nothing "
            "was sent. Rename the camera in the Blue Iris UI."
        )
    mutation_keys = [k for k in args if k in _OP_KEYS]
    if not mutation_keys:
        raise BiBadRequest(
            f"bi_set_camera requires exactly one mutation op. Pass one of: "
            f"{', '.join(sorted(_OP_KEYS - {'lock'}))} (pair `lock` with `profile`)."
        )

    has_profile = "profile" in mutation_keys
    has_lock = "lock" in mutation_keys
    if has_lock and not has_profile:
        raise BiBadRequest(
            "bi_set_camera: 'lock' is only valid when paired with 'profile'. "
            "Per-camera profile override needs the profile value; 'lock' is a "
            "modifier that holds the profile across schedule changes."
        )

    # profile + lock together = one op for the one-mutation rule.
    op_count_keys = [k for k in mutation_keys if k != "lock"]
    if len(op_count_keys) > 1:
        raise BiBadRequest(
            f"bi_set_camera accepts one mutation per call (got {sorted(op_count_keys)}). "
            "Profile+lock counts as one op; everything else is independent. "
            "Rationale: the 10 ops are semantically unrelated and bundling them "
            "would obscure verify-after-write."
        )

    op_key = op_count_keys[0]

    # Validate true-only ops.
    if op_key in _TRUE_ONLY_OPS and args[op_key] is not True:
        raise BiBadRequest(
            f"bi_set_camera: '{op_key}' only accepts true (got {args[op_key]!r}). "
            f"There is no '{op_key}=false' semantic in BI."
        )

    # Build payload (BI-side keys only; camera added by caller).
    payload: dict[str, Any] = {}
    if op_key == "hide":
        if not isinstance(args["hide"], bool):
            raise BiBadRequest(
                f"'hide' must be a boolean (got {type(args['hide']).__name__})"
            )
        payload["hide"] = args["hide"]
        op_name = "hide"
    elif op_key == "enable":
        if not isinstance(args["enable"], bool):
            raise BiBadRequest(
                f"'enable' must be a boolean (got {type(args['enable']).__name__})"
            )
        payload["enable"] = args["enable"]
        op_name = "enable"
    elif op_key == "audio":
        if not isinstance(args["audio"], bool):
            raise BiBadRequest(
                f"'audio' must be a boolean (got {type(args['audio']).__name__})"
            )
        payload["audio"] = args["audio"]
        op_name = "audio"
    elif op_key == "output":
        if not isinstance(args["output"], bool):
            raise BiBadRequest(
                f"'output' must be a boolean (got {type(args['output']).__name__})"
            )
        payload["output"] = args["output"]
        op_name = "output"
    elif op_key == "manrec":
        if not isinstance(args["manrec"], bool):
            raise BiBadRequest(
                f"'manrec' must be a boolean (got {type(args['manrec']).__name__})"
            )
        payload["manrec"] = args["manrec"]
        op_name = "manrec"
    elif op_key == "pause":
        payload["pause"] = _coerce_pause(args["pause"])
        op_name = "pause"
    elif op_key == "profile":
        try:
            profile_int = int(args["profile"])
        except (TypeError, ValueError) as e:
            raise BiBadRequest(
                f"'profile' must be an integer -1..7 (got {args['profile']!r})"
            ) from e
        if not (-1 <= profile_int <= 7):
            raise BiBadRequest(
                f"'profile' must be in -1..7 (got {profile_int}). NOTE: "
                "profile=-1 is silently coerced to the current global profile "
                f"on an enabled camera. To clear an override, {_CLEAR_OVERRIDE}."
            )
        payload["profile"] = profile_int
        if has_lock:
            if not isinstance(args["lock"], bool):
                raise BiBadRequest(
                    f"'lock' must be a boolean (got {type(args['lock']).__name__})"
                )
            payload["lock"] = args["lock"]
        op_name = "profile_lock"
    elif op_key in ("reset", "reboot"):
        # _TRUE_ONLY_OPS guard already ran.
        payload[op_key] = True
        op_name = op_key
    else:
        # Unreachable — _OP_KEYS would have filtered it.
        raise BiBadRequest(f"bi_set_camera: unknown op {op_key!r}")

    return op_name, payload


def _verify_camconfig(
    client: BiClients, camera: str, op_name: str, payload: dict[str, Any]
) -> tuple[Any, dict[str, Any]]:
    """Verify-via-camconfig path. Returns (new_value, full_camconfig_data).

    Used for: enable, audio, output, profile_lock, pause. All of these are
    fields BI exposes in the camconfig read reply.

    Phase 0 finding: in BI 5.9.9.71 the session that issued the camconfig
    write can read back stale values for several fields (output, audio in
    some cases). A throwaway admin client (separate BI session) defeats
    that staleness without mutating the shared admin singleton — see
    ``BiClients.fresh_admin_client``.
    """
    delays = (0.0, 1.0, 2.0)  # ~3s total — enough for in-session staleness to clear
    last_post: dict[str, Any] | None = None
    last_value: Any = None
    with client.fresh_admin_session() as fresh:
        for delay in delays:
            if delay > 0:
                time.sleep(delay)
            post = client.verify_call(fresh, "camconfig", camera=camera)
            last_post = last_value = None  # an earlier read may be stale
            if not isinstance(post, dict):
                continue
            last_post = post
            if op_name == "profile_lock":
                actual_profile = post.get("profile")
                actual_lock = _lock_number(post.get("lock"))
                last_value = {"profile": actual_profile, "lock": actual_lock}
            else:
                read_key = _CAMCONFIG_READ_KEY.get(op_name, op_name)
                last_value = post.get(read_key)
    if last_post is None:
        raise BiError(
            f"bi_set_camera verify: camconfig post-read returned non-dict "
            f"after retries. Cannot confirm op={op_name!r} landed."
        )
    return last_value, last_post


def _verify_camlist(
    client: BiClients, camera: str, op_name: str
) -> tuple[Any, dict[str, Any] | None]:
    """Verify-via-camlist path with retry for async-propagation fields.

    Returns ``(new_value, camlist_row)`` or ``(None, None)`` if the camera
    can't be found in camlist. The retry budget mirrors the Phase 0
    observations: hide/manrec are sync, but the extra polls cost nothing.

    Uses a throwaway admin client (separate BI session) to defeat the
    same-session camlist staleness observed for `enable`
    writes — see ``BiClients.fresh_admin_client`` and the semantics memory.
    """
    target_field = {
        "hide": "hidden",
        "manrec": "isManRec",
    }.get(op_name)
    if target_field is None:
        raise BiError(
            f"bi_set_camera internal: _verify_camlist called with unhandled "
            f"op={op_name!r}"
        )

    delays = (0.0, 1.0, 2.0, 3.0)  # ~6s total budget
    last_row: dict[str, Any] | None = None
    last_value: Any = None
    with client.fresh_admin_session() as fresh:
        for delay in delays:
            if delay > 0:
                time.sleep(delay)
            raw = client.verify_call(fresh, "camlist")
            last_row = last_value = None  # an earlier read may be stale
            if not isinstance(raw, list):
                continue
            for cam in raw:
                if isinstance(cam, dict) and cam.get("optionValue") == camera:
                    last_row = cam
                    last_value = cam.get(target_field)
                    break
            # We don't break on a "correct" value because the caller still wants
            # to see what we landed on, not just a yes/no. The dispatcher's
            # mismatch check below will decide.
    return last_value, last_row


def _verify_stream_dip(
    client: BiClients,
    camera: str,
    op_name: str,
    *,
    pre_isOnline: bool | None,
) -> dict[str, Any]:
    """Verify-via-stream-transition path for reset/reboot.

    Returns ``{observed_offline_transition: bool, samples: [...]}``.

    ``observed_offline_transition`` is True only when a True→False transition
    is observed in the (pre-baseline + sampled) timeline. A cam that started
    offline and stayed offline does NOT count — there's no transition to
    detect. This guards against false positives when reset is fired against
    a cam that's already disconnected (the dispatcher refuses that case
    upfront, but this defense-in-depth check matters if the cam goes
    transient-offline between the pre-read and the write).

    For ``reset``: a clean reset reliably produces a True→False dip within
    the sampling window (~10s, Phase 0 saw the dip at ~T+1..3s and recovery
    at ~T+4..6s).
    For ``reboot``: the ~75s hardware reboot cycle won't drop isOnline until
    ~T+15s, so the 10s window usually MISSES the transition. The dispatcher
    treats that as ``verified=False`` (write accepted, effect unproven) and
    downgrades ``ok`` accordingly — see the dispatcher's reboot branch.
    """
    budget_s = 10.0
    interval_s = 1.5
    deadline = time.monotonic() + budget_s
    samples: list[dict[str, Any]] = []
    # Treat the pre-write isOnline as an implicit first sample so a fast
    # transition (cam offline by the time of our first sample) still counts.
    last_online: bool | None = pre_isOnline
    saw_transition = False
    with client.fresh_admin_session() as fresh:
        while time.monotonic() < deadline:
            try:
                raw = client.verify_call(fresh, "camlist")
            except BiError:
                if saw_transition:
                    break  # the dip is already proven; a later failure can't undo it
                raise
            if isinstance(raw, list):
                for cam in raw:
                    if isinstance(cam, dict) and cam.get("optionValue") == camera:
                        current_online = cam.get("isOnline")
                        sample = {
                            "isOnline": current_online,
                            "FPS": cam.get("FPS"),
                            "error": cam.get("error"),
                        }
                        samples.append(sample)
                        if (
                            last_online is True
                            and current_online is False
                        ):
                            saw_transition = True
                        last_online = current_online
                        break
            time.sleep(interval_s)
    return {"observed_offline_transition": saw_transition, "samples": samples}


def _find_camera(camlist: Any, camera: str, tool: str = "bi_set_camera") -> dict[str, Any]:
    """The row of the one camera with this name; raises if there isn't exactly one."""
    if not isinstance(camlist, list):
        raise BiBadRequest(
            f"{tool} on {camera!r} refused: the camera list could not be "
            "read. Nothing was sent.",
            hint="Retry once Blue Iris is responsive.",
        )
    rows = [
        cam
        for cam in camlist
        if isinstance(cam, dict) and str(cam.get("optionValue")).casefold() == camera.casefold()
    ]
    if not any(cam["optionValue"] == camera for cam in rows):
        raise BiBadRequest(
            f"{tool}: camera {camera!r} not found in camlist. Nothing was "
            "sent. Use bi_list_cameras to verify the short name."
        )
    if len(rows) > 1:
        raise BiBadRequest(
            f"{tool} on {camera!r} refused: more than one camera has that "
            "name, so the change could hit the wrong one. Nothing was sent. "
            "Rename one in the Blue Iris UI."
        )
    # Every camera has a true/false isOnline; no group does.
    if "group" in rows[0] or not isinstance(rows[0].get("isOnline"), bool):
        raise BiBadRequest(
            f"{tool} on {camera!r} refused: that is a camera group, or its entry "
            "could not be read. Nothing was sent. Pass a single camera."
        )
    return rows[0]


def _usable(op_name: str, value: Any) -> bool:
    """Whether a value read for this op is one Blue Iris would really report.
    Without a usable value a change can't be undone (before) or judged (after)."""
    if op_name == "profile_lock":
        return isinstance(value, dict) and _is_int(value["profile"]) and _is_int(value["lock"])
    return _is_int(value) if op_name == "pause" else isinstance(value, bool)


# Seconds each additive pause code adds (manual § *camconfig*).
_PAUSE_SECONDS = {
    1: 30, 2: 300, 3: 1800, 4: 3600, 5: 7200, 6: 10800, 7: 18000, 8: 36000, 9: 86400, 10: 900,
}  # fmt: skip


def _pause_problem(code: int, before: int, after: int, elapsed: float) -> str | None:
    """Why the read-back doesn't confirm a pause, or None if it does. It counts
    down in seconds: 0 is not paused, -1 is indefinite. `elapsed` is the time
    since `before` was read; 5 s more or less is allowed for rounding."""
    if code == 0:
        landed = after == 0
    elif code == -1:
        landed = after < 0
    else:  # adds time
        want = max(before, 0) + _PAUSE_SECONDS[code]
        landed = after > 0 and want - elapsed - 5 <= after <= want + 5
    if landed:
        return None
    return (
        f"pause={code} was sent but the camera shows pause={after} (before: "
        f"{before}). Codes 1..10 add time, so check it before sending again."
    )


@log_tool_usage("bi_set_camera")
def _tool_set_camera(client: BiClients, args: dict) -> Any:
    _require_mutations()

    camera = args.get("camera")
    if not camera or not isinstance(camera, str):
        raise BiBadRequest(
            "bi_set_camera requires a non-empty 'camera' argument (camera short name)"
        )

    op_name, payload = _pick_op(args)

    # camconfig set-half is admin-gated. Refuse early if no admin is configured.
    if client.resolve_admin() is None:
        from ..errors import BiAdminRequired
        raise BiAdminRequired(
            "bi_set_camera requires admin Blue Iris credentials; the `camconfig` "
            "set-half is admin-gated. Set BI_ADMIN_USER/BI_ADMIN_PASS in "
            "bi-mcp/.env, or grant admin to BI_USER."
        )

    # ----- Pre-read --------------------------------------------------------
    # Every op needs the camlist row, to confirm the name is one camera.
    # For ops whose verify channel is camconfig (or where the previous value
    # is one of the camconfig-exposed fields), pre-read camconfig to capture
    # the previous value. For ops whose previous value lives only in camlist
    # (hide, manrec), pre-read camlist.
    previous: Any = None
    pre_camconfig: dict[str, Any] | None = None
    pre_override: dict[str, Any] = {"profile": None, "lock": None}
    pre_camlist_row: dict[str, Any] | None = None
    read_at = time.monotonic()
    try:
        with _fresh_admin(client) as fresh:
            pre_camlist_row = _find_camera(fresh.call("camlist"), camera)
            raw_pre = (
                fresh.call("camconfig", camera=camera)
                if op_name in _VERIFY_VIA_CAMCONFIG
                else None
            )
        if op_name in _VERIFY_VIA_CAMCONFIG:
            if isinstance(raw_pre, dict):
                pre_camconfig = raw_pre
                pre_lock = _lock_number(raw_pre.get("lock"))
                pre_override = {"profile": raw_pre.get("profile"), "lock": pre_lock}
                if op_name == "profile_lock":
                    previous = pre_override
                else:
                    pre_read_key = _CAMCONFIG_READ_KEY.get(op_name, op_name)
                    previous = raw_pre.get(pre_read_key)
        elif op_name in _VERIFY_VIA_CAMLIST:
            previous = pre_camlist_row.get({"hide": "hidden", "manrec": "isManRec"}[op_name])
        # reset / reboot have no old value: you can't un-reset.
    except BiError as e:
        # Typed subclasses (BiBadRequest, BiUnreachable, BiAdminAuthFailed,
        # BiNotFound, ...) carry their own recovery hint — propagate as-is.
        # Only a bare BiError gets the op/camera context added.
        if type(e) is not BiError:
            raise
        raise BiError(
            f"bi_set_camera pre-read failed for op={op_name!r} on camera "
            f"{camera!r}: {e}"
        ) from e

    # Nothing below may run without a value to go back to.
    # Enabling or disabling a camera also resets its own profile and lock.
    if (op_name not in _VERIFY_VIA_STREAM_DIP and not _usable(op_name, previous)) or (
        op_name == "enable" and not _usable("profile_lock", pre_override)
    ):
        raise BiError(
            f"bi_set_camera op={op_name!r} on {camera!r} refused: the current "
            "value could not be read, so the change could not be undone. Nothing "
            "was sent. Retry once Blue Iris is responsive."
        )

    # A reset drops and reopens a live stream, so it needs one: on an offline
    # camera there is nothing to reload and no dip to verify against.
    if op_name == "reset":
        pre_online = pre_camlist_row.get("isOnline")
        if pre_online is not True:
            raise BiBadRequest(
                f"bi_set_camera reset on {camera!r} refused: camera is not known "
                f"to be online (pre-read isOnline={pre_online!r}). Nothing was "
                "sent. If the camera is disabled, enable it first; if it's "
                "failing to connect, investigate the connection."
            )

    # ----- Write -----------------------------------------------------------
    raw, lost = _send_write(client.admin_call_raw, "camconfig", camera=camera, **payload)

    # ----- Verify-after-write ---------------------------------------------
    # Verify-side auth/connectivity blips MUST NOT roll back to a hard
    # admin-auth error: the write already succeeded above, so the honest
    # response is "changed but unverified". Each branch below catches
    # ``BiVerifyInconclusive``, sets ``verified=False`` + ``verify_error_kind``,
    # and skips the per-op mismatch check (we have no post-read to compare).
    new_value: Any = None
    verify_method: str | None = None
    extras: dict[str, Any] = {}
    previous_text = f"previous={previous!r}"
    if op_name == "enable":
        extras["previous_profile"] = pre_override["profile"]
        extras["previous_lock"] = pre_override["lock"]
        if pre_override["lock"] == 1:
            extras["hold_warning"] = (
                "This camera's profile is on hold (lock=1). Disabling and enabling "
                f"doesn't clear it: the held profile comes back. To clear it, {_CLEAR_OVERRIDE}."
            )
        previous_text = (
            f"enabled={previous}, profile={pre_override['profile']}, lock={pre_override['lock']}"
        )
    verify_inconclusive: BiError | None = None
    verify_mismatch: str | None = None
    if op_name in _VERIFY_VIA_CAMCONFIG:
        verify_method = "camconfig"
        try:
            new_value, _post = _verify_camconfig(client, camera, op_name, payload)
        except BiError as e:  # any verify-side failure; write already accepted
            verify_inconclusive = e
        else:
            if not _usable(op_name, new_value):
                new_value = None
                verify_inconclusive = BiError("the read-back had no usable value.")
        if verify_inconclusive is None:
            # Per-op verification of landing — only meaningful when the
            # post-read actually came back.
            if op_name == "profile_lock":
                want_profile = payload.get("profile")
                want_lock = payload.get("lock")
                got_profile = new_value.get("profile") if isinstance(new_value, dict) else None
                got_lock = new_value.get("lock") if isinstance(new_value, dict) else None
                if want_profile is not None and got_profile != want_profile:
                    # Document the known BI quirk: profile=-1 on an enabled cam
                    # silently coerces to the current global. Surface a more
                    # useful error than a generic mismatch.
                    # The write was accepted, so report the mismatch with
                    # `previous` intact instead of raising.
                    if want_profile == -1:
                        verify_mismatch = (
                            f"profile=-1 was rejected by BI: "
                            f"post-read shows profile={got_profile!r} (likely the "
                            "current global). On an enabled camera, BI silently "
                            "coerces profile=-1 to the global profile. To clear "
                            f"the per-camera override, {_CLEAR_OVERRIDE}."
                        )
                    else:
                        verify_mismatch = (
                            f"sent profile={want_profile} but post-read "
                            f"shows profile={got_profile!r}. Change did not land."
                        )
                elif want_lock is False and got_lock == 2:
                    # Known BI 5.9.9.71 quirk: after an earlier lock=true,
                    # lock=false is sticky-coerced to the undocumented 2.
                    # The write was accepted; report what landed instead of
                    # raising (which dropped `previous`).
                    verify_mismatch = (
                        "sent lock=False but post-read shows lock=2 (BI "
                        "sticky-lock quirk). The hold is off; to fully clear "
                        "the override, call enable=false, then enable=true."
                    )
                elif want_lock is not None and got_lock != int(want_lock):
                    verify_mismatch = (
                        f"sent lock={want_lock} but post-read "
                        f"shows lock={got_lock!r}."
                    )
            elif op_name == "pause":
                # Seconds remaining, not the code sent, so compare direction.
                verify_mismatch = _pause_problem(
                    payload["pause"], previous, new_value, time.monotonic() - read_at
                )
                extras["pause_seconds_remaining"] = new_value
                extras["pause_additive_note"] = (
                    "BI pause codes 1..10 are additive — calling the same code "
                    "twice extends, doesn't replace. Send pause=0 to cancel."
                )
            else:
                want = payload.get(op_name)
                if want is not None and new_value != want:
                    # Special case: BI's `output` write reply is known to echo
                    # the PRE-write value, but post-camconfig should be correct.
                    # Any mismatch here is a real failure.
                    verify_mismatch = (
                        f"op={op_name!r} sent {want!r} but post-read "
                        f"shows {new_value!r}. Change did not land. "
                        f"(BI footgun: write reply may echo pre-write value; we "
                        f"verify via a separate camconfig read.)"
                    )
    elif op_name in _VERIFY_VIA_CAMLIST:
        verify_method = "camlist"
        try:
            new_value, _row = _verify_camlist(client, camera, op_name)
        except BiError as e:  # any verify-side failure; write already accepted
            verify_inconclusive = e
        else:
            if not _usable(op_name, new_value):
                new_value = None
                verify_inconclusive = BiError("the read-back had no usable value.")
        if verify_inconclusive is None:
            want = payload.get(op_name)
            # The camlist field has a different name but the same truthiness.
            if want is not None and new_value != want:
                verify_mismatch = (
                    f"op={op_name!r} sent {want!r} but post-read "
                    f"camlist shows {new_value!r} after retry. Change may have "
                    "been silently rejected by BI."
                )
    elif op_name in _VERIFY_VIA_STREAM_DIP:
        # Capture the pre-write online state for the dip detector. The
        # camlist row was captured during the dispatcher's pre-read above.
        pre_isOnline = (
            bool(pre_camlist_row.get("isOnline"))
            if isinstance(pre_camlist_row, dict) and pre_camlist_row.get("isOnline") is not None
            else None
        )
        verify_method = "isOnline_dip"
        try:
            dip_info = _verify_stream_dip(
                client, camera, op_name, pre_isOnline=pre_isOnline
            )
            if not any(isinstance(s["isOnline"], bool) for s in dip_info["samples"]):
                verify_inconclusive = BiError(
                    "no read showed whether the camera was online after the write."
                )
        except BiError as e:  # any verify-side failure; write already accepted
            verify_inconclusive = e
            dip_info = {"observed_offline_transition": False, "samples": []}
        extras.update(dip_info)
        saw_offline = bool(dip_info.get("observed_offline_transition"))
        if verify_inconclusive is not None:
            # Verify-side auth/connectivity blip — we observed nothing useful.
            # Treat as unverified (verified=False below) rather than fail-closed.
            # The write itself was accepted; operators wanting confirmation must
            # poll bi_list_cameras manually.
            verified_value: bool = False
        elif op_name == "reset":
            # Defense in depth: pre-check above already refused offline cams,
            # but the dip detector can still miss the transition (e.g. cam
            # cycled too fast, network blip). Report verified=False if no
            # True→False transition seen (not raised: the cmd was accepted).
            if not saw_offline:
                verify_mismatch = (
                    f"reset on {camera!r}: BI accepted the cmd "
                    "but no isOnline True→False transition was observed in "
                    "the sampling window (~10s). The reads may have missed it, "
                    "so this does not show whether the reset ran. Check the "
                    "camera before resetting it again."
                )
            verified_value = saw_offline
        else:  # reboot
            # Hardware reboot is too slow to fully verify here: BI keeps the
            # stream up for ~T+15s after the cmd is sent, then offline for
            # ~45s, then back online ~T+75s. A 10s sampling window will
            # usually NOT catch the dip. We surface `verified` honestly:
            # True iff we happened to catch the dip, False otherwise.
            # `ok` stays True (BI accepted the reboot cmd); operators
            # wanting hard confirmation must poll bi_list_cameras through
            # the full ~75s recovery cycle. Re-firing a reboot on the
            # "unverified" signal would mean a second hardware power
            # cycle, which is why we do NOT surface verify-uncertainty as
            # ok=False — Codex adversarial review 2026-05-23.
            verified_value = saw_offline
            extras["reboot_verify_note"] = (
                "Hardware reboot takes ~75s end-to-end (~15s before "
                "isOnline drops, ~45s offline, ~15s recovery). Our 10s "
                "sampling window usually MISSES the dip — `verified` will "
                "often be false even on a successful reboot. To confirm, "
                "poll bi_list_cameras until isOnline cycles false→true."
            )

    if args.get("raw"):
        # A reboot whose dip wasn't seen is normal, so it isn't a problem here.
        problem = str(verify_inconclusive) if verify_inconclusive else verify_mismatch
        unconfirmed = lost or raw.get("result") != "success"
        if unconfirmed and not problem and op_name == "reboot" and not verified_value:
            problem = "No stream drop was seen, so it is unknown whether the reboot ran."
        return _raw_reply("bi_set_camera", raw, lost, problem, previous_text)

    # `verified` is meaningful for stream-dip ops always, and for the other
    # ops only when verify was inconclusive (verify-side auth blip). When
    # verify ran cleanly on a non-stream-dip op, reaching here means the
    # mismatch check above passed — leave `verified=None` so the shaper
    # uses the "write accepted == ok" contract.
    verified_kwarg: bool | None = None
    if op_name in _VERIFY_VIA_STREAM_DIP:
        verified_kwarg = verified_value  # type: ignore[name-defined]
    elif verify_inconclusive is not None or verify_mismatch is not None:
        verified_kwarg = False
    elif raw.get("result") != "success":
        # BI never confirmed the write, so the read-back is the only evidence.
        verified_kwarg = True

    if verify_inconclusive is not None:
        extras["verify_error_kind"] = (
            verify_inconclusive.kind
            if isinstance(verify_inconclusive, BiVerifyInconclusive)
            else "verify_error"
        )
        extras["verify_error"] = str(verify_inconclusive)
    elif verify_mismatch is not None:
        extras["verify_error_kind"] = "verify_mismatch"
        extras["verify_error"] = verify_mismatch

    shaped = shapers.shape_camera_set_result(
        raw,
        op=op_name,
        camera=camera,
        previous=previous,
        new=new_value,
        verify_method=verify_method,
        verified=verified_kwarg,
        extras=extras,
    )
    if lost:
        shaped["reason"] = f"{lost}. {shaped['reason']}"
    return shaped


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


def _register_write(name: str, fn: Any, *, schema: dict[str, Any], **kwargs: Any) -> None:
    """Register a write tool behind a check of its arguments against its schema.
    The MCP server checks them too, but the CLI calls the tool directly, and an
    ignored typo there means a different write from the one asked for."""

    @functools.wraps(fn)
    def checked(client: BiClients, args: dict) -> Any:
        error = next(jsonschema.Draft202012Validator(schema).iter_errors(args), None)
        # A rename falls through to the tool's own refusal, which says why.
        if error is not None and not (name == "bi_set_camera" and "rename" in args):
            raise BiBadRequest(f"{name}: {error.message}. Nothing was sent.")
        return fn(client, args)

    register_tool(name, checked, schema=schema, **kwargs)


def register() -> None:
    _register_write(
        "bi_trigger_camera",
        _tool_trigger_camera,
        description=(
            "Fire a synthetic motion trigger on a camera. Used to test alert "
            "pipelines and AI configuration end-to-end. Optional 'memo' sets the "
            "alert's database memo. DO NOT LOOP — each call creates a real alert. "
            "Requires BI_MCP_ALLOW_MUTATIONS=1."
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "camera": {
                    "type": "string",
                    "description": "Camera short name (e.g. 'SecCam_3'). Required.",
                },
                "memo": {
                    "type": "string",
                    "description": "Optional memo text stored on the resulting alert.",
                },
                "jpeg": {
                    "type": "string",
                    "description": "Optional fully-qualified path to a JPEG to use for the alert.",
                },
            },
            "required": ["camera"],
            "additionalProperties": False,
        },
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "title": "Trigger BI camera",
        },
    )

    _register_write(
        "bi_set_ptz_preset",
        _tool_set_ptz_preset,
        description=(
            "Recall a PTZ preset (1-20) on a camera. Confirm the preset exists "
            "via bi_get_ptz_status first. Returns ok=True on success. Requires "
            "BI_MCP_ALLOW_MUTATIONS=1."
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "camera": {
                    "type": "string",
                    "description": "PTZ camera short name. Required.",
                },
                "preset": {
                    "type": "integer",
                    "description": "Preset number 1..20. Required.",
                },
            },
            "required": ["camera", "preset"],
            "additionalProperties": False,
        },
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "title": "Set BI PTZ preset",
        },
    )

    _register_write(
        "bi_export_clip",
        _tool_export_clip,
        description=(
            "Wrap the BI `export` cmd (manual § *export*). Async MP4/AVI/WMV "
            "export from a clip range. Three modes: "
            "mode='create' submits a job (requires path=@record of source clip "
            "+ startms; optional msec, format 0-3, profile 0-2, audio, overlay, "
            "reencode, timelapse 'in_fps@out_fps'). Returns the new export "
            "@record under item.path. "
            "mode='status' polls one queued/active/done/error item by its export "
            "@record (requires path). "
            "mode='list' returns the full export queue (no path). "
            "Validates manual-documented incompatibilities up front (reencode=false "
            "vs WMV/overlay/timelapse; timelapse vs audio=true). Does NOT expose "
            "the destructive delete=true flag — cancel via BI UI. Requires "
            "BI_MCP_ALLOW_MUTATIONS=1."
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "mode": {
                    "type": "string",
                    "enum": ["create", "status", "list"],
                    "description": "create=submit job, status=poll one item, list=queue snapshot. Default 'create'.",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "For mode='create': @record of the source clip/alert. "
                        "For mode='status': @record of the export item returned by a prior create."
                    ),
                },
                "startms": {
                    "type": "integer",
                    "description": "create only. Start offset in ms inside the source clip. BI snaps to the nearest keyframe.",
                },
                "msec": {
                    "type": "integer",
                    "description": "create only. Duration in ms. Omit to export to end of source file.",
                },
                "format": {
                    "type": "integer",
                    "enum": [0, 1, 2, 3],
                    "description": "create only. 0=AVI, 1=MP4 (default), 2=WMV, 3=BVR clipboard reference.",
                },
                "profile": {
                    "type": "integer",
                    "enum": [0, 1, 2],
                    "description": "create only. Encoding profile slot configured via BI's convert/export dialog.",
                },
                "audio": {
                    "type": "boolean",
                    "description": "create only. Include audio. Default true. Must be false when using timelapse.",
                },
                "overlay": {
                    "type": "boolean",
                    "description": "create only. Burn overlay onto frames. Default false. Incompatible with reencode=false.",
                },
                "reencode": {
                    "type": "boolean",
                    "description": "create only. Default true. false = direct-to-disk (fast, no transcode); incompatible with WMV, overlay=true, timelapse.",
                },
                "timelapse": {
                    "type": "string",
                    "description": "create only. Form 'input_fps@output_fps' e.g. '2.0@30.0'. Requires audio=false and reencode=true.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "title": "Export BI clip",
        },
    )

    _register_write(
        "bi_set_profile",
        _tool_set_profile,
        description=(
            "Switch the active global profile. Accepts: profile number (0-7), "
            "profile name (looked up in a new login, not a saved list), or -1 "
            "to toggle schedule hold/run. Mandatory pre-read of `status` captures "
            "{previous_profile, previous_lock}; mandatory post-read verifies "
            "the change actually landed. Same-profile calls (profile==current) "
            "are refused because BI interprets them as 'engage hold' (use -1 "
            "explicitly for that). Returns {ok, verified, profile, lock, "
            "previous_profile, previous_lock}. The profile can be set back; the schedule "
            "state can't: from run (lock=0) or hold (lock=1), switching ends on temporary "
            "(lock=2). If a hold is on, ask the user first. "
            + _WRITE_CONTRACT
            + "REVERT BEFORE TURN END unless the user asked for a persistent change. Requires "
            "BI_MCP_ALLOW_MUTATIONS=1."
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "profile": {
                    "type": ["integer", "string"],
                    "description": (
                        "Profile number (0-7), profile name, or -1 to toggle "
                        "schedule hold/run. A same-profile request (e.g. "
                        "profile=3 when 3 is already active) is rejected to "
                        "avoid the BI 'send-same-to-hold' footgun."
                    ),
                },
            },
            "required": ["profile"],
            "additionalProperties": False,
        },
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "title": "Set BI active profile",
        },
    )

    _register_write(
        "bi_update_record",
        _tool_update_record,
        description=(
            "Set memo (≤35 chars) and/or flag bits on one alert or clip @record, "
            "wrapping BI `update` (manual § *update*). How UI3 curates the "
            "alert/clip database — mark records flagged, protected, archive, or "
            "export. "
            "Two ways to drive flag bits: "
            "(a) named booleans 'flagged' / 'protected' / 'archive' / 'export_flag' "
            "(mutually exclusive with raw flags+mask), or "
            "(b) raw 'flags' + 'mask' integers passed together (mask selects which "
            "bits change, flags sets their on/off state). "
            "Mandatory pre-read via clipstats captures previous_memo + previous_flags "
            "for revert; mandatory post-read verifies the change landed. "
            + _WRITE_CONTRACT
            + "**BI 5.9.9.71 quirk**: a memo-only `update` silently clears the "
            "`flagged` bit. To protect curation state, this tool auto-preserves "
            "the existing `flagged` bit on any memo write that doesn't set it, by default; the response "
            "includes `flagged_auto_preserved: true` when this happens. Pass "
            "`preserve_flagged=false` to opt out (raw BI semantics). A memo or named "
            "flag that changed without being asked for is verified:false. "
            "v1 supports clip-backed @records only (alert-only records may be "
            "rejected by clipstats; revisit if it becomes friction). "
            "Internal-use fields (exportfolder, exportprofile, timelapseprofile, "
            "date) are intentionally not exposed. "
            "Requires BI_MCP_ALLOW_MUTATIONS=1."
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "path": {
                    "type": "string",
                    "description": (
                        "@record id of the alert or clip to update. Look it up right before: Blue "
                        "Iris renumbers records in its daily compact (e.g. from "
                        "bi_list_alerts or bi_list_clips). Required."
                    ),
                },
                "memo": {
                    "type": "string",
                    "description": "Up to 35 characters; replaces the existing memo on the record.",
                },
                "flagged": {
                    "type": "boolean",
                    "description": "Set the 'flagged' bit (BI flag 2). Mutually exclusive with raw flags+mask.",
                },
                "protected": {
                    "type": "boolean",
                    "description": "Set the 'protected' bit (BI flag 4). Mutually exclusive with raw flags+mask.",
                },
                "archive": {
                    "type": "boolean",
                    "description": "Set the 'archive' bit (BI flag 64). Mutually exclusive with raw flags+mask.",
                },
                "export_flag": {
                    "type": "boolean",
                    "description": "Set the 'export' bit (BI flag 512). Mutually exclusive with raw flags+mask.",
                },
                "flags": {
                    "type": "integer",
                    "description": (
                        "Raw flag bits (must be paired with 'mask'). 'mask' picks "
                        "which bits to change, 'flags' picks their on/off state. "
                        "Mutually exclusive with named flag args."
                    ),
                },
                "mask": {
                    "type": "integer",
                    "description": (
                        "Raw mask bits (must be paired with 'flags'). See 'flags'."
                    ),
                },
                "preserve_flagged": {
                    "type": "boolean",
                    "description": (
                        "Default true. On a memo write that doesn't set `flagged` "
                        "itself, the tool auto-pins the `flagged` bit to its current value to "
                        "work around a BI 5.9.9.71 quirk that clears it silently. "
                        "Pass false for raw BI semantics."
                    ),
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "title": "Update BI record memo/flags",
        },
    )

    _register_write(
        "bi_set_camera",
        _tool_set_camera,
        description=(
            "Wrap BI `camconfig` set-half (manual § *camconfig*). Per-camera "
            "troubleshooting / state ops. Pass `camera` plus exactly ONE of: "
            "`hide` (bool), `enable` (bool), `audio` "
            "(bool, audio processing), `output` (bool, first DIO), `manrec` "
            "(bool, start/stop manual recording), `pause` (int -1..10 or name "
            "'off'/'indefinite'/'30s'/'5m'/'15m'/'30m'/'1h'/'2h'/'3h'/'5h'/"
            "'10h'/'24h'), `profile` (-1..7 per-camera override; pair with "
            "optional `lock` to hold across schedule changes), `reset` "
            "(true=force stream reload; NOT a counter reset), or `reboot` "
            "(true=hardware reboot, ~75s outage). Profile+lock count as one "
            "op; all others are mutually exclusive. "
            "Mandatory pre-read captures `previous` so callers can revert. "
            "Mandatory post-read verifies the change actually landed — per "
            "op via either camconfig (enable/audio/output/profile_lock/pause) "
            "or camlist (hide/manrec) or stream-transition sampling "
            "(reset/reboot). `enable` also returns previous_profile and "
            "previous_lock, and a hold_warning if the camera's profile is on hold. "
            "The name must be exactly one camera, not a shared name or a group. "
            + _WRITE_CONTRACT
            + "**Footguns**: (1) BI silently accepts unknown camconfig fields "
            "and ignores them — schema enforces `additionalProperties:false` "
            "to catch typos. (2) `output` write reply echoes the PRE-write "
            "value; verify uses a separate camconfig read. (3) `pause` "
            "codes 1..10 are ADDITIVE — same code twice extends, doesn't "
            "replace; use pause=0 to cancel. (4) `profile=-1` on an enabled "
            "camera is silently coerced to the current global; to clear a "
            f"per-camera override, {_CLEAR_OVERRIDE}. (5) `reboot` verify samples "
            "only ~10s; full settle takes ~75s — poll bi_list_cameras manually. "
            "Cameras can't be renamed here: use the BI UI. "
            "REVERT changes before turn end unless the user asked for "
            "persistence. Requires BI_MCP_ALLOW_MUTATIONS=1."
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "camera": {
                    "type": "string",
                    "description": "Camera short name (e.g. 'SecCam_3'). Required.",
                },
                "hide": {
                    "type": "boolean",
                    "description": "Hide camera from view. Sync, no stream impact.",
                },
                "enable": {
                    "type": "boolean",
                    "description": "Enable/disable the camera entirely. A disabled camera reads profile -1, but a held profile comes back when it is enabled.",
                },
                "audio": {
                    "type": "boolean",
                    "description": "Toggle audio processing (NOT the live audio track in camlist). Triggers brief stream restart.",
                },
                "output": {
                    "type": "boolean",
                    "description": "Set first DIO output. WARNING: BI write reply echoes pre-write value; tool verifies via separate read.",
                },
                "manrec": {
                    "type": "boolean",
                    "description": "Start/stop manual recording. Verified via camlist.isManRec.",
                },
                "pause": {
                    "type": ["integer", "string"],
                    "description": (
                        "Pause the camera. Int code -1..10 OR named string. Codes: "
                        "-1=indefinite, 0=off (cancel), 1=add30s, 2=add5m, 3=add30m, "
                        "4=add1h, 5=add2h, 6=add3h, 7=add5h, 8=add10h, 9=add24h, "
                        "10=add15m. Names map to the same codes (e.g. '5m'=2, "
                        "'indefinite'=-1, 'off'=0). NOTE: codes 1..10 are ADDITIVE — "
                        "calling the same code twice extends the pause, doesn't "
                        "replace it. Use pause=0 / pause='off' to cancel."
                    ),
                },
                "profile": {
                    "type": "integer",
                    "description": (
                        "Per-camera profile override (-1..7). Different from global "
                        "bi_set_profile. Pair with optional `lock` to hold the "
                        "override across schedule changes. profile=-1 is silently "
                        "coerced to the current global on an enabled camera; see "
                        "footgun 4 for clearing an override."
                    ),
                },
                "lock": {
                    "type": "boolean",
                    "description": "Modifier for `profile` — holds the per-camera profile override across schedule changes. Only valid when `profile` is also passed.",
                },
                "reset": {
                    "type": "boolean",
                    "description": (
                        "Force a camera stream reload (drop+reopen the BI->camera "
                        "connection). For troubleshooting flaky streams. Only accepts "
                        "true. NOT an alert counter reset (no tool does that; use "
                        "the BI UI)."
                    ),
                },
                "reboot": {
                    "type": "boolean",
                    "description": (
                        "Send hardware reboot command to the camera. ~75s end-to-end "
                        "outage (~30s before offline, ~45s offline). Only accepts "
                        "true. Tool samples briefly (~10s) for the isOnline dip but "
                        "does NOT wait for full recovery; poll bi_list_cameras "
                        "manually if you need to confirm the camera is back."
                    ),
                },
            },
            "required": ["camera"],
            "additionalProperties": False,
        },
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "title": "Set BI camera state",
        },
    )
