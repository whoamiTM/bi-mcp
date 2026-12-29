"""Response shapers: trim and normalise raw Blue Iris JSON for Claude.

Each shaper takes the raw ``data`` block returned by ``BiClient.call()`` and
returns a shaped dict/list with:

  * Unix epoch timestamps converted to ISO 8601 strings
  * Empty arrays / null fields dropped
  * Long lists capped by a default limit (overridable per-call)
  * Field names left as Blue Iris reports them (no renaming) — keeps the
    shaped output 1:1 mappable back to the manual's response tables

When a caller passes ``raw=True`` at the tool layer, these functions are
skipped and the raw response is returned verbatim.

Reference: ``BlueIris_Manual.md`` § *JSON Interface* (line 8353+).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from .errors import BiError

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _iso(epoch: Any) -> str | None:
    """Convert a Unix epoch (int/float seconds) to an ISO 8601 UTC string."""
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _drop_empty(d: dict[str, Any]) -> dict[str, Any]:
    """Drop keys whose value is None, '', [], or {}. Keeps 0 and False."""
    return {k: v for k, v in d.items() if v not in (None, "", [], {})}


def _replace_ts(d: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    out = dict(d)
    for k in keys:
        if k in out:
            iso = _iso(out[k])
            if iso is not None:
                out[k] = iso
    return out


# ---------------------------------------------------------------------------
# per-tool shapers
# ---------------------------------------------------------------------------


def shape_session_info(login_data: dict[str, Any]) -> dict[str, Any]:
    """Shape the `login` response data."""
    if not isinstance(login_data, dict):
        return {"raw": login_data}
    keep = (
        "system name", "version", "support", "tzone",
        "admin", "changeprofile", "ptz", "audio", "clips", "clipcreate",
        "dio", "timelimits",
        "profiles", "schedules", "streams",
    )
    out = {k: login_data[k] for k in keep if k in login_data}
    return _drop_empty(out)


def shape_status(raw: Any, profiles: list[str] | None = None) -> dict[str, Any]:
    """Shape the `status` response — system state snapshot.

    When ``profiles`` is supplied (the array from ``bi_get_session``'s login
    payload, 0-indexed where element 0 is "Inactive"), resolve the bare
    ``profile`` int to a ``profile_name`` string alongside it. The raw int
    is preserved untouched. Out-of-range, negative, non-int, or missing
    inputs leave ``profile_name`` absent rather than guessing.
    """
    if not isinstance(raw, dict):
        return {"raw": raw}
    # `warnings` is a count ("current number of warnings in Messages"), not
    # an epoch — never ISO-ify it.
    out = _replace_ts(raw, ("lastupdate",))
    profile = raw.get("profile")
    if (
        isinstance(profiles, list)
        and isinstance(profile, int)
        and not isinstance(profile, bool)
        and 0 <= profile < len(profiles)
    ):
        out["profile_name"] = profiles[profile]
    return out


_STALE_WHEN_DISABLED_KEYS = ("nAlerts", "nTriggers", "nClips", "nNoSignal", "ManRecElapsed")

# camlist epoch fields. BI 5.9.9.71 sends `alertutc` (UTC seconds); the
# manual's `lastalertutc`/`newalertsutc` names are kept for other builds.
_CAMLIST_TS_KEYS = ("alertutc", "lastalertutc", "newalertsutc")


def _drop_empty_camlist(cam: dict[str, Any]) -> dict[str, Any]:
    """`_drop_empty`, but keep `error: ""` — BI's "camera OK" value."""
    out = _drop_empty(cam)
    if cam.get("error") == "":
        out["error"] = ""
    return out


def shape_camlist(raw: Any, limit: int | None = None) -> list[dict[str, Any]]:
    """Shape the `camlist` response — array of cameras.

    Counter semantics (per BI manual § *camlist*, lines 8702-8721):
      * ``nAlerts``, ``nTriggers``, ``nClips``, ``nNoSignal`` — camera-wide
        counters since last reset. Live for enabled cameras; frozen at
        whatever they were when a camera was disabled.
      * ``newalerts`` — per-camera, per-user unread badge counter. It and
        ``nAlerts`` are reset separately, so either can be the larger.
      * ``ManRecElapsed`` — msec elapsed in the current manual-record
        session; frozen on disable.

    For disabled cameras (``isEnabled == False``), the four ``n*`` counters
    and ``ManRecElapsed`` are moved under a ``stale_when_disabled`` sub-dict
    so callers don't misread them as live state. Enabled cameras keep all
    fields at top level. Keys absent in the input are not synthesized.
    """
    if not isinstance(raw, list):
        return [{"raw": raw}]
    out: list[dict[str, Any]] = []
    for cam in raw:
        if not isinstance(cam, dict):
            continue
        shaped = _replace_ts(cam, _CAMLIST_TS_KEYS)
        if shaped.get("isEnabled") is False:
            stale = {
                k: shaped[k] for k in _STALE_WHEN_DISABLED_KEYS if k in shaped
            }
            if stale:
                for k in stale:
                    del shaped[k]
                shaped["stale_when_disabled"] = stale
        out.append(_drop_empty_camlist(shaped))
    if limit is not None:
        out = out[: max(0, int(limit))]
    return out


def shape_camera_config_deep(raw: Any) -> Any:
    """Shape the `camconfig` response — a single camera's config dict.

    Manual § *camconfig*. The response is a flat dict with a few nested sub-dicts (`setmotion`,
    `setpost`, etc.). We don't enumerate every key — BI may add fields over
    time — we just drop empties recursively and ISO-ify recognised timestamps.
    """
    if not isinstance(raw, dict):
        return {"raw": raw}
    ts_keys = ("lastalertutc", "newalertsutc", "utc", "lastupdate")

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            cleaned = {}
            for k, v in node.items():
                walked = _walk(v)
                if walked in (None, "", [], {}):
                    continue
                cleaned[k] = walked
            return _replace_ts(cleaned, ts_keys)
        if isinstance(node, list):
            return [_walk(x) for x in node]
        return node

    return _walk(raw)


def shape_motion_config(raw: Any) -> dict[str, Any]:
    """Shape `camconfig` for `bi_get_camera_motion_config`.

    Surfaces the two nested config subtrees BI exposes on the wire (`setmotion`
    and `setpost`) under stable names, with verbatim raw twins for callers that
    need to escape the shaping.

    Empirical recon 2026-05-23 (BI 5.9.9.71) across PTZ master, fixed cam, and
    clone confirmed:
      * `camconfig` exposes exactly `setmotion` + `setpost`. There is no
        `setai`. AI thresholds remain `bi_get_reg(key_path="AI\\<n>")`-only.
      * All 12 `setmotion` keys present on every camera topology — no
        clone-inherit branch needed, no PTZ-vs-fixed shape branch needed.
      * Wire-side `setmotion.usemask` ↔ `.reg Motion.mask`. Type coercion for
        showmotion/shadows/luminance: int (.reg) → bool (wire). Shaper does NOT
        normalize either — wire shape is preserved verbatim so the raw twin
        and the shaped view always agree.

    The tool layer (`_tool_get_camera_motion_config`) enforces the invariant
    that `raw` is a dict containing both `setmotion` and `setpost` as dicts
    before calling this shaper — so we don't re-validate here. Callers who
    invoke the shaper directly outside that tool path must enforce the same
    invariant themselves or accept that malformed input may produce an
    incomplete-looking but structurally-valid response.
    """
    motion = raw["setmotion"]
    post = raw["setpost"]
    return _drop_empty({
        "motion": dict(motion),
        "post": dict(post),
        "motion_raw": dict(motion),
        "post_raw": dict(post),
        "_source": "camconfig",
    })


def shape_camera_config(raw: Any, short_name: str) -> dict[str, Any] | None:
    """From a `camlist` response, pick the single camera matching short_name."""
    if not isinstance(raw, list):
        return None
    for cam in raw:
        if isinstance(cam, dict) and (
            cam.get("optionValue") == short_name
            or cam.get("shortName") == short_name
            or cam.get("name") == short_name
        ):
            return _drop_empty_camlist(_replace_ts(cam, _CAMLIST_TS_KEYS))
    return None


def log_entries(raw: Any) -> list[Any]:
    """The `log` reply as a list. With nothing newer than ``aftertime``, BI
    (5.9.9.71) answers a bare success with no data. Any other reply that isn't a
    list can't be read, and must not pass for "nothing happened"."""
    if raw == {"result": "success"}:
        return []
    if not isinstance(raw, list):
        raise BiError(f"log returned an unexpected payload: {type(raw).__name__}, not a list")
    return raw


def shape_log(raw: Any, limit: int = 100) -> list[dict[str, Any]]:
    """Shape the `log` response — array of log entries.

    Per-entry fields (empirical, BI 5.9.9.71): ``date`` (UTC sec), ``level``,
    ``obj``, ``msg``, optional ``count`` (a string in the raw payload).
    """
    if not isinstance(raw, list):
        return [{"raw": raw}]
    out: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        shaped = _drop_empty(_replace_ts(entry, ("date",)))
        if "count" in shaped:
            try:
                shaped["count"] = int(shaped["count"])
            except (TypeError, ValueError):
                pass
        out.append(shaped)
    return out[: max(0, int(limit))]


def shape_alerts(raw: Any, limit: int = 50) -> list[dict[str, Any]]:
    """Shape the `alertlist` response — array of alerts.

    Per manual: `date` is the alert UTC epoch (seconds). `offset` is the
    millisecond offset within the parent clip — NOT a timestamp.
    """
    if not isinstance(raw, list):
        return [{"raw": raw}]
    out: list[dict[str, Any]] = []
    for a in raw:
        if not isinstance(a, dict):
            continue
        out.append(_drop_empty(_replace_ts(a, ("utc", "date"))))
    return out[: max(0, int(limit))]


def note_truncation(
    shown: list[Any],
    raw: Any,
    noun: str,
    advice: str = "Raise 'limit' or narrow the dates to see the rest.",
    *,
    most: int | None = None,
) -> list[Any]:
    """Append a last entry saying the list was cut, so a cut list can't pass for
    the whole. Unchanged when everything is shown. ``most`` is where Blue Iris
    itself cuts, newest first and without saying so (seen live, not in the manual)."""
    total = len(raw) if isinstance(raw, list) else 0
    notes = []
    if total > len(shown):
        notes.append(f"Showing the first {len(shown)} of {total} {noun} Blue Iris returned. " + advice)
    if most is not None and total >= most:
        notes.append(
            f"Blue Iris never sends more than {most} {noun} at once, so older ones may be missing: "
            "ask again with 'enddate' set to the date of the oldest one."
        )
    return [*shown, {"truncated": " ".join(notes)}] if notes else shown


def shape_clip_info(raw: Any, asked: str) -> dict[str, Any]:
    """Shape the `clipstats` response — forensic detail for one clip/alert.

    BI answers a recorded alert's path with the parent recording's. ``path`` is
    the one ``asked`` for, and the recording's goes under ``clip``, as in
    bi_list_alerts. A still's reply differs only by its '.jpg'.

    Per manual: `offset` is the millisecond offset within the parent clip —
    NOT a timestamp. Don't run it through `_replace_ts`.
    """
    if not isinstance(raw, dict):
        return {"raw": raw}
    out = _drop_empty(_replace_ts(raw, ("utc", "date")))
    replied = str(out.get("path") or asked)
    if replied.split(".")[0] != asked.split(".")[0]:
        out.update(path=asked, clip=replied)
    return out


def shape_timeline(raw: Any, startdate: int | None = None, msecpp: int = 1000) -> Any:
    """Shape the `timeline` response — 24h activity per camera.

    Per BI manual § JSON Interface, the cmd replies with a single object
    ``{colors, alerts, clips}`` where alerts/clips are span arrays carrying no
    timestamp fields (time is derived as ``utc = startdate + x*msecpp``). We
    add that time as ``start``/``end``, and otherwise pass the dict through — notably *keeping* empty ``alerts``/``clips``
    arrays so callers can distinguish "no activity" from "field absent", and
    preserving any unknown future BI keys.
    """
    if isinstance(raw, list):
        return [
            _drop_empty(_replace_ts(t, ("utc", "from", "to"))) if isinstance(t, dict) else t
            for t in raw
        ]
    if isinstance(raw, dict):
        out = dict(raw)
        for key in ("alerts", "clips"):
            if startdate is not None and isinstance(raw.get(key), list):
                out[key] = [_with_times(item, startdate, msecpp) for item in raw[key]]
        return out
    return raw


def _with_times(item: Any, startdate: int, msecpp: int) -> Any:
    if not isinstance(item, dict):
        return item
    times = {
        name: _iso(startdate + item[x] * msecpp / 1000)
        for name, x in (("start", "x1"), ("end", "x2"))
        if isinstance(item.get(x), (int, float))
    }
    return {**item, **times}


def shape_ptz_status(raw: Any) -> Any:
    """Shape the `ptz` query response — position + preset list.

    Additive shaping: every field BI returns is preserved under its original
    name. We add two derived fields alongside for ergonomics:

    * ``preset_map`` → ``{"N": description, ...}`` map keyed by preset
      number as a string, with empty / placeholder descriptions
      ("", "(undefined)") dropped. Per UI3 source (ui3.js ~7160), the
      original ``presets`` array is **1-indexed by position** and can be
      either an array of strings (``presets[0]`` = preset 1's description)
      or an array of ``{num, desc}`` objects.
    * ``active_preset`` → ``{"num": presetnum, "description": "..."}``
      when ``presetnum`` is set (>0) and resolvable from the preset map.

    The original ``presetnum`` (int) and ``presets`` (array) fields are
    left untouched so any caller that already reads them keeps working.
    """
    if not isinstance(raw, dict):
        return raw

    out: dict[str, Any] = dict(raw)

    presets_in = raw.get("presets")
    preset_map: dict[int, str] = {}
    if isinstance(presets_in, list):
        for i, entry in enumerate(presets_in):
            if isinstance(entry, str):
                desc, num = entry, i + 1
            elif isinstance(entry, dict):
                num = entry.get("num")
                desc = entry.get("desc", "")
                try:
                    num = int(num) if num is not None else i + 1
                except (TypeError, ValueError):
                    num = i + 1
            else:
                continue
            if desc in (None, "", "(undefined)"):
                continue
            preset_map[num] = desc
    if preset_map:
        out["preset_map"] = {str(k): v for k, v in sorted(preset_map.items())}

    presetnum = raw.get("presetnum")
    if isinstance(presetnum, int) and presetnum > 0:
        active: dict[str, Any] = {"num": presetnum}
        if presetnum in preset_map:
            active["description"] = preset_map[presetnum]
        out["active_preset"] = active

    inconsistencies = _ptz_preset_inconsistencies(presets_in)
    if inconsistencies:
        out["preset_inconsistencies"] = inconsistencies

    return _drop_empty(out)


_PRESET_DESC_RE = re.compile(r"^Preset\s*(\d+)$", re.IGNORECASE)


def _ptz_preset_inconsistencies(presets_in: Any) -> list[dict[str, Any]]:
    """Flag presets whose numbering hints at slot drift.

    Two heuristics, both informational only:
      1. Dict-form entries whose ``num`` field disagrees with the
         1-indexed position.
      2. String- or dict-form entries whose description matches
         ``^Preset\\s*(\\d+)$`` and the captured digit differs from the
         slot number — typically the result of an earlier preset being
         deleted without renumbering.

    Returns an empty list when no inconsistencies are detected. Named
    presets (e.g. "SecCam_1") never match the regex and so never flag.
    """
    if not isinstance(presets_in, list):
        return []
    out: list[dict[str, Any]] = []
    for i, entry in enumerate(presets_in):
        slot = i + 1
        if isinstance(entry, str):
            desc, num = entry, None
        elif isinstance(entry, dict):
            desc = entry.get("desc", "") or ""
            num = entry.get("num")
            try:
                num = int(num) if num is not None else None
            except (TypeError, ValueError):
                num = None
        else:
            continue

        if num is not None and num != slot:
            out.append({
                "slot": slot,
                "num": num,
                "desc": desc,
                "hint": f"preset has num={num} but is stored at slot {slot}",
            })
            continue

        m = _PRESET_DESC_RE.match(desc.strip()) if isinstance(desc, str) else None
        if m:
            implied = int(m.group(1))
            if implied != slot:
                entry_out: dict[str, Any] = {
                    "slot": slot,
                    "desc": desc,
                    "hint": (
                        f"description suggests preset {implied} but it's "
                        f"stored at slot {slot} — likely an earlier preset "
                        "was deleted without renumbering"
                    ),
                }
                out.append(entry_out)
    return out


# ---------------------------------------------------------------------------
# new shapers (Phase 1+2)
# ---------------------------------------------------------------------------


def shape_cliplist(raw: Any, limit: int = 50) -> list[dict[str, Any]]:
    """Shape the `cliplist` response — array of clips.

    Per manual § *cliplist*: each entry has ``camera``, ``path``, ``offset``
    (ms inside parent clip — NOT a timestamp), ``clip`` (record id), ``date``
    (UTC seconds), ``color``, ``flags`` (int bitmask: 2=flagged, 4=protected,
    64=archive, 512=export), ``res`` (resolution string), etc. We ISO-ify the
    ``date`` and ``utc`` epochs but leave ``offset`` numeric. With nothing to
    list, BI (5.9.9.71) answers a bare success with no data.
    """
    if raw == {"result": "success"}:
        return []
    if not isinstance(raw, list):
        return [{"raw": raw}]
    out: list[dict[str, Any]] = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        out.append(_drop_empty(_replace_ts(c, ("utc", "date"))))
    return out[: max(0, int(limit))]


def shape_sysconfig(raw: Any) -> dict[str, Any]:
    """Shape the `sysconfig` response.

    Per manual § *sysconfig*: read-side returns ``archive`` (bool, FTP backup
    enable), ``schedule`` (bool, global-schedule use), ``manrecsec`` (manual
    record time limit in seconds, 0=unlimited). BI builds may include additional
    fields (MQTT state, DIO output state) inline. We drop empties; everything
    else passes through.
    """
    if not isinstance(raw, dict):
        return {"raw": raw}
    return _drop_empty(raw)


_NO_WRITE_RESULT = (
    "Blue Iris did not confirm the write (no 'success' in its reply). It may or "
    "may not have run: check the current state before retrying."
)


def shape_trigger_result(raw: Any) -> dict[str, Any]:
    """Shape the `trigger` response envelope (not the alert that follows).

    BI returns ``{result:"success"}`` on a fired trigger. We surface a
    consistent ``{ok: True}`` so callers can check truthiness, and pass
    through any ``data`` BI included.
    """
    if not isinstance(raw, dict):
        return {"raw": raw, "ok": False}
    ok = raw.get("result") == "success"
    out: dict[str, Any] = {"ok": ok}
    data = raw.get("data")
    if data:
        out["data"] = data
    if not ok:
        reason = (raw.get("data") or {}).get("reason") if isinstance(raw.get("data"), dict) else None
        out["reason"] = reason or (
            "unknown" if raw.get("result") == "fail" else _NO_WRITE_RESULT
        )
    return out


def shape_ptz_command_result(raw: Any) -> dict[str, Any]:
    """Shape a `ptz` write-side response (e.g. preset recall).

    Same envelope as `trigger`: ``{result:"success"}``. We surface ``{ok: True}``.
    """
    if not isinstance(raw, dict):
        return {"raw": raw, "ok": False}
    ok = raw.get("result") == "success"
    out: dict[str, Any] = {"ok": ok}
    if not ok:
        data = raw.get("data")
        reason = data.get("reason") if isinstance(data, dict) else None
        out["reason"] = reason or (
            "unknown" if raw.get("result") == "fail" else _NO_WRITE_RESULT
        )
    return out


def shape_profile_set_result(raw: Any, previous_profile: Any = None) -> dict[str, Any]:
    """Shape the `status` (set-profile mode) response.

    BI's ``status`` cmd returns the full status payload after the set; we
    surface the new active profile + the prior profile so a caller can revert.
    """
    if not isinstance(raw, dict):
        return {"raw": raw, "ok": False}
    data = raw.get("data") if "data" in raw else raw
    ok = raw.get("result") == "success"
    out: dict[str, Any] = {"ok": ok}
    if isinstance(data, dict) and "profile" in data:
        out["profile"] = data["profile"]
    if previous_profile is not None:
        out["previous_profile"] = previous_profile
    if not ok:
        reason = (data or {}).get("reason") if isinstance(data, dict) else None
        out["reason"] = reason or (
            "unknown" if raw.get("result") == "fail" else _NO_WRITE_RESULT
        )
    return out


def _shape_export_item(item: dict[str, Any]) -> dict[str, Any]:
    """Shape one export-queue entry.

    BI returns per-item fields (manual § *export* reply table): ``path``,
    ``status`` (queued/active/error/done), ``msec``, ``progress`` (0-100 when
    active), ``uri`` (relative to the New folder; full URL is /clips/{uri}),
    ``utc`` (source clip start, epoch seconds), ``error`` (when status=error),
    ``filesize`` (formatted when status=done). The manual spells the size
    field with a typo (``lesize``) in the docs table; we tolerate both names.
    """
    if not isinstance(item, dict):
        return {"raw": item}
    out = dict(item)
    if "utc" in out:
        iso = _iso(out["utc"])
        if iso is not None:
            out["utc"] = iso
    # Manual table prints "lesize" (a documentation typo from "filesize");
    # real BI builds return "filesize". Normalize either way.
    if "lesize" in out and "filesize" not in out:
        out["filesize"] = out.pop("lesize")
    return _drop_empty(out)


def shape_export_result(raw: Any) -> dict[str, Any]:
    """Shape the `export` cmd reply.

    Three reply shapes from one cmd (manual § *export*):

      * **create / single-status** — a single export-item dict with
        ``path``, ``status``, etc. Returned wrapped in BI's standard
        ``{result, data}`` envelope.
      * **queue list** (no ``path`` sent) — an array of export-item dicts
        under ``data``.
      * **failure** — ``{result: "fail", data: {reason: "..."}}``.

    ``ok`` needs ``result: "success"``. We surface ``ok`` plus either ``item`` (single) or ``items`` (list).
    """
    if not isinstance(raw, dict):
        return {"raw": raw, "ok": False}
    out: dict[str, Any] = {"ok": raw.get("result") == "success"}
    data = raw.get("data") if "data" in raw else raw
    if raw.get("result") == "fail":
        reason = data.get("reason") if isinstance(data, dict) else None
        out["reason"] = reason or "fail"
        return out
    if not out["ok"]:
        # Keep the item: a job that was queued anyway is found by its path.
        out["reason"] = (
            "Blue Iris did not confirm this (no 'success' in its reply). Check "
            "mode='list' before exporting again."
        )
    if isinstance(data, list):
        out["items"] = [_shape_export_item(it) for it in data if isinstance(it, dict)]
        return out
    # Envelope keys aren't item fields: a success reply with nothing else
    # (``{}``, ``{result:"success"}``, ``data: null``/``{}``) carries no
    # export item and must not read as ok.
    item = (
        {k: v for k, v in data.items() if k not in ("result", "session")}
        if isinstance(data, dict)
        else {}
    )
    if not item:
        return {"ok": False, "reason": "Blue Iris returned no export item"}
    out["item"] = _shape_export_item(item)
    return out


# Flag bit definitions for the BI `update` cmd (manual § *update*).
# Mirrored in tools_mutations._FLAG_BITS so the tool layer can build flags/mask
# without importing the shaper.
UPDATE_FLAG_BITS: dict[str, int] = {
    "flagged": 2,
    "protected": 4,
    "archive": 64,
    "export_flag": 512,
}


def _decode_update_flags(flags: Any) -> dict[str, bool] | None:
    """Decode an integer ``flags`` field into the named bits we expose.

    Returns ``None`` if ``flags`` isn't an int. Unknown bits are not surfaced
    here — the raw integer remains in the response under ``flags``.
    """
    if not isinstance(flags, bool) and isinstance(flags, int):
        return {name: bool(flags & bit) for name, bit in UPDATE_FLAG_BITS.items()}
    return None


def shape_update_record_result(
    raw: Any,
    *,
    previous_memo: Any = None,
    previous_flags: Any = None,
) -> dict[str, Any]:
    """Shape the `update` cmd reply for ``bi_update_record``.

    The BI ``update`` cmd returns a ``{result, data}`` envelope. ``data``
    echoes the post-update record fields (typically ``memo`` and ``flags``).
    We surface:

      * ``ok`` — derived from ``result``.
      * ``memo`` / ``flags`` — post-update values (when BI echoed them).
      * ``flags_decoded`` — named-bit view of ``flags`` (flagged/protected/
        archive/export_flag) for ergonomic inspection.
      * ``previous_memo`` / ``previous_flags`` / ``previous_flags_decoded`` —
        captured by the tool's read-before-write so callers can revert.
      * ``reason`` — on failure.
    """
    if not isinstance(raw, dict):
        return {"raw": raw, "ok": False}
    data = raw.get("data") if "data" in raw else raw
    out: dict[str, Any] = {"ok": raw.get("result") == "success"}
    if raw.get("result") == "fail":
        reason = data.get("reason") if isinstance(data, dict) else None
        out["reason"] = reason or "fail"
        return out
    if not out["ok"]:
        out["reason"] = _NO_WRITE_RESULT
    if isinstance(data, dict):
        if "memo" in data:
            out["memo"] = data["memo"]
        if "flags" in data:
            out["flags"] = data["flags"]
            decoded = _decode_update_flags(data["flags"])
            if decoded is not None:
                out["flags_decoded"] = decoded
    if previous_memo is not None:
        out["previous_memo"] = previous_memo
    if previous_flags is not None:
        out["previous_flags"] = previous_flags
        prev_decoded = _decode_update_flags(previous_flags)
        if prev_decoded is not None:
            out["previous_flags_decoded"] = prev_decoded
    return out


def shape_camera_set_result(
    raw: Any,
    *,
    op: str,
    camera: str,
    previous: Any = None,
    new: Any = None,
    verify_method: str | None = None,
    verified: bool | None = None,
    extras: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shape the response from ``bi_set_camera`` (wraps BI ``camconfig`` set-half).

    Pattern mirrors :func:`shape_update_record_result`: the tool runs a
    pre-read, write, post-read flow and hands this shaper everything needed
    for an ergonomic response. The shaper itself does no I/O.

    Args:
      raw: the raw BI ``camconfig`` set reply (``{result, session, data}``).
      op: the op name from the tool layer (``"hide"``,
          ``"enable"``, ``"audio"``, ``"output"``, ``"manrec"``, ``"pause"``,
          ``"profile_lock"``, ``"reset"``, ``"reboot"``).
      camera: the target camera short name.
      previous: the pre-write value (op-specific shape; e.g. a bool for
          hide, ``{"profile": int, "lock": int}`` for
          profile_lock).
      new: the verified post-write value (same shape as ``previous``).
      verify_method: one of ``"camconfig"`` (write reply or post-camconfig
          read), ``"camlist"`` (post-camlist read), ``"isOnline_dip"``
          (reset/reboot — confirmed via stream-transition observation), or
          ``None`` (fire-and-forget; e.g. reboot when verify is skipped).
      verified: explicit verification status, surfaced in the response as
          a separate field from ``ok``. None = verify wasn't run (or
          succeeded on a non-stream-dip op, where reaching the shaper at
          all means verify passed). True = post-write read confirmed the
          change. False = post-write read could not confirm (verify-side
          blip per ``BiVerifyInconclusive``, or stream-dip not observed
          within the sampling window). **``verified`` does NOT affect
          ``ok``.** ``ok`` reflects BI's write-acceptance only; callers
          must check ``verified`` (and ``verify_error_kind`` when False)
          to know whether the change is *confirmed* landed. This split
          exists because some ops (`pause` is additive, `reboot`/`reset`
          are disruptive) are not safely retryable, so an inconclusive
          verify must not look like a retry-triggering failure.
      extras: op-specific extras merged into the response (e.g. for pause:
          ``{"seconds_remaining": int, "is_paused": bool}``).
    """
    if not isinstance(raw, dict):
        return {"raw": raw, "ok": False, "op": op, "camera": camera}
    write_accepted = raw.get("result") == "success"
    # `ok` reflects BI's write acceptance only. Verification certainty lives
    # entirely in `verified` (and `verify_error_kind` when False). This is
    # deliberate: see docstring above. Codex adversarial review 2026-05-23
    # flagged the old `ok = accepted AND verified` shape as a duplicate-
    # action hazard for non-idempotent ops (pause additive, reboot/reset
    # disruptive) under transient verify outages.
    ok = write_accepted
    out: dict[str, Any] = {"ok": ok, "op": op, "camera": camera}
    if raw.get("result") == "fail":
        data = raw.get("data") if "data" in raw else raw
        reason = data.get("reason") if isinstance(data, dict) else None
        out["reason"] = reason or "fail"
        return out
    if not write_accepted:
        # Keep going: the caller needs `previous` and the verify outcome.
        out["reason"] = _NO_WRITE_RESULT
    if verified is not None:
        out["verified"] = verified
    if previous is not None:
        out["previous"] = previous
    if new is not None:
        out["new"] = new
    if verify_method is not None:
        out["verify_method"] = verify_method
    if extras:
        out.update(extras)
    return out


# Per-profile pages where BI exposes the "Sync this profile with profile 1"
# checkbox at the top of the tab. When that box is checked, BI either omits
# the `<Page>\<N>` subkey entirely OR writes it with `sync: 1`
# — in both cases the live config for profile N is whatever `<Page>\1` (or
# `<Page>` with no number, for Motion's off-by-one quirk) contains.
#
# When the box is unchecked, BI writes `sync: 0` and the subkey's fields
# become the live config for profile N.
#
# Cross-camera sync (a different mechanism) lives on profile 1 with
# `camsync: "<other_cam>"`; the live config is then the other camera's, for the
# profile in question.
# Any other profile can only copy profile 1 (manual § Configuration
# Synchronization), so a camera name left in its `camsync` means nothing.
#
# Motion uses an off-by-one numbering quirk ("legacy reasons", per
# reg.py docstring): `Motion` (no number) is profile 1, `Motion\1` is
# profile 2, etc. The other pages use straight 1:1 indexing. So for
# Motion we annotate from `Motion\1` upward; for the others, from
# `<Page>\2` upward.
_PROFILE_SYNC_PAGES = ("Alerts", "Motion", "AI", "Clips", "Watchdog")
_PROFILE_SYNC_MIN_N: dict[str, int] = {
    "Motion": 1,  # Motion\1 == profile 2
    # Other pages default to 2 (handled below).
}


def _is_profile_sync_passthrough(key: str, val: Any) -> bool:
    """Return True iff `<key, val>` represents a sync-with-profile-1
    passthrough (profile >= 2 under a per-profile page, with `sync == 1`).

    See `_annotate_profile_sync_passthroughs` for the encoding context.
    """
    if not isinstance(val, dict):
        return False
    parts = key.split("\\")
    if len(parts) != 2:
        return False
    page, tail = parts
    if page not in _PROFILE_SYNC_PAGES:
        return False
    if not tail.isdigit():
        return False
    if int(tail) < _PROFILE_SYNC_MIN_N.get(page, 2):
        return False
    return val.get("sync") == 1


def _profile_1_page(key: str) -> str:
    """The key that holds profile 1's settings for the page ``key`` is on."""
    page = key.split("\\")[0]
    return page if page == "Motion" else f"{page}\\1"


def _copied_camera(profile_1: Any, camera_short: str) -> str | None:
    """The camera that profile 1 copies on this page, if it copies one."""
    if not isinstance(profile_1, dict) or profile_1.get("sync") != 1:
        return None
    peer = str(profile_1.get("camsync") or "")
    return peer if peer and peer.casefold() != camera_short.casefold() else None


def synced_with(
    parsed: dict[str, Any], camera_short: str = "", whole: dict[str, Any] | None = None
) -> dict[str, str]:
    """The keys of ``parsed`` whose values may not be the ones in use, and where to
    look instead. The only place that decides this for a .reg read.

    A key under a numbered profile (`AI\\3\\staticobjects\\0`) follows that profile.
    Any other key of a page (`Alerts\\OnTrigger\\0`) serves all its profiles, so it is
    in doubt when profile 1 copies a camera: the manual does not say if it is copied.
    """
    pages = parsed if whole is None else whole
    out: dict[str, str] = {}
    for key, val in parsed.items():
        page, *rest = key.split("\\")
        if page not in _PROFILE_SYNC_PAGES or not isinstance(val, dict):
            continue
        first = _profile_1_page(key)
        peer = _copied_camera(pages.get(first), camera_short)
        numbered = bool(rest) and rest[0].isdigit()
        section = f"{page}\\{rest[0]}" if numbered else page
        if section == first or _is_profile_sync_passthrough(section, pages.get(section)):
            if peer:
                out[key] = f"{peer} (its settings for the same profile)"
            elif section != first:
                out[key] = "profile_1"
        elif peer and not numbered:
            out[key] = f"{peer} (may be used instead of these: check both cameras)"
    return out


def _annotate_profile_sync_passthroughs(
    parsed: dict[str, Any],
    camera_short: str = "",
    whole: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a new outer dict where the subkeys whose own values are not in use
    are shallow-copied with ``_synced_with`` added: where the live ones are. Other
    values are reused by reference — the input dict and its inner dicts are NOT
    mutated, so callers can safely reuse `parsed` afterward.

    Two kinds of sync (manual § Configuration Synchronization):
      * A profile other than 1 with ``sync == 1`` copies profile 1:
        ``"profile_1"``. (In Motion's off-by-one, that is `Motion\\1` and up.)
      * Profile 1 with ``sync == 1`` and a ``camsync`` copies that camera. Then it
        and every profile that copies it use the OTHER camera's settings for the
        same profile, so the label names the camera.

    ``whole`` is the whole hive when ``parsed`` is a part of it: what is copied is
    up to profile 1's page. If the hive has no such page, that is Blue Iris's
    default: it copies no camera. Profiles absent from the hive also
    copy profile 1, but we can't annotate what isn't there.
    """
    labels = synced_with(parsed, camera_short, whole)
    return {k: {**v, "_synced_with": labels[k]} if k in labels else v for k, v in parsed.items()}


def _annotate_retriggers_label(parsed: dict[str, Any]) -> dict[str, Any]:
    """Return a new outer dict where any ``Alerts\\<N>`` block with an
    int ``retriggers`` field is shallow-copied with ``retriggers_label``
    added next to the raw value. Unknown ints get ``"unknown_<n>"`` so
    the field is always present when ``retriggers`` is. Non-matching
    entries are reused by reference; the input is not mutated.

    Encoding (empirically confirmed 2026-05-26 by flipping each UI value
    on SecCam_1):

      0 = "New triggers only"
      1 = "New and all retriggers"
      2 = "New zones/sources only (additive)"
      3 = "New zones/sources only (exclusive)"
    """
    out: dict[str, Any] = {}
    for key, val in parsed.items():
        if (
            isinstance(val, dict)
            and key.startswith("Alerts\\")
            and "\\OnTrigger" not in key
            and "\\OnReset" not in key
            and isinstance(val.get("retriggers"), int)
        ):
            ri = val["retriggers"]
            copy = dict(val)
            copy["retriggers_label"] = _RETRIGGERS.get(ri, f"unknown_{ri}")
            out[key] = copy
        else:
            out[key] = val
    return out


def _annotate_smartzones_label(parsed: dict[str, Any]) -> dict[str, Any]:
    """Annotate ``AI\\<N>`` subkeys: decode the ``smartzones`` int into a
    ``smartzones_label`` list of zone letters using the same ``trig_zones``
    bitmask encoding (bit 0 = A … bit 7 = H/Hotspot).

    Identification: ``AI\\<N>`` rows produced by the audit consistently show
    smartzones values of 127 (= 0b01111111, A-G) and 255 (= 0b11111111, A-H
    including Hotspot) across the install — an exact bit-for-bit match with
    the documented ``trig_zones`` bitmask. No UI capture required.

    The input dict is not mutated; only matching entries get a shallow copy
    with the label added.
    """
    out: dict[str, Any] = {}
    for key, val in parsed.items():
        if (
            isinstance(val, dict)
            and key.startswith("AI\\")
            and isinstance(val.get("smartzones"), int)
        ):
            copy = dict(val)
            copy["smartzones_label"] = _decode_bitmask(val["smartzones"], _ZONE_LABELS)
            out[key] = copy
        else:
            out[key] = val
    return out


_PTZ_SCHEDULE_SLOT_BYTES = 28
# bytes 0-1 (little-endian uint16) encode the slot's docmd opcode — the
# same numeric command BI uses for action-set "Do command" entries (see
# reference_bi_reg_decoder_tables.md ``docmd`` ranges). For "go to preset"
# slots the opcode is 2200 + preset_number (range 2201-2456 = preset
# 1-256). For "set profile" slots the opcode is in a different range
# (not fully mapped yet — observed 2210 for a UI-configured "profile 2
# → preset 11" slot, which is actually a preset-10 opcode, suggesting
# the slot is a plain "goto preset N" gated by profile-2 enablement
# elsewhere in the slot rather than a distinct action type).
#
# Verified 2026-05-31:
# - editing a "go to preset 3" slot to "go to preset 5" changed only
#   byte 0 (0x9b -> 0x9d) — preset increments fit in low byte alone.
# - a "go to preset 256" slot has bytes 0-1 = (0x98, 0x09) =
#   little-endian 0x0998 = 2456 = ``cmd - 2200 = preset 256``. Byte 0
#   alone (0x98) wrapped to 0; the high byte is what disambiguates.
# - a "preset 10" slot has bytes 0-1 = (0xa2, 0x08) = LE 0x08a2 = 2210
#   = preset 10. Same docmd encoding.
_PTZ_SCHEDULE_OPCODE_OFFSET = 0
_PTZ_SCHEDULE_OPCODE_BYTES = 2
# docmd preset range: cmd - 2200 = preset_number 1-256.
# Source: jaydeel ipcamtalk thread 85627, also in
# reference_bi_reg_decoder_tables.md.
_PTZ_SCHEDULE_PRESET_OPCODE_BASE = 2200
_PTZ_SCHEDULE_PRESET_OPCODE_MIN = 2201
_PTZ_SCHEDULE_PRESET_OPCODE_MAX = 2456

# Time encoding (verified 2026-05-31 by editing one slot from "sunset
# preset 256" to "absolute 3:00 PM preset 40"):
# - byte 10 = time-reference-type flag (0x1e = absolute, 0x1f = sunrise/
#   sunset-relative). Hypothesis based on single-bit diff.
# - byte 12 = trigger hour (24-hour clock). Slot was edited from 21
#   (sunset 9pm-ish, the computed absolute time) to 15 (3pm). Even
#   sunrise/sunset-relative slots appear to store the resolved
#   absolute trigger time here.
# - byte 14 = trigger minute. Edited from 36 to 0.
_PTZ_SCHEDULE_TIME_TYPE_OFFSET = 10
_PTZ_SCHEDULE_TIME_HOUR_OFFSET = 12
_PTZ_SCHEDULE_TIME_MINUTE_OFFSET = 14
_PTZ_SCHEDULE_TIME_TYPE_ABSOLUTE = 0x1E
_PTZ_SCHEDULE_TIME_TYPE_RELATIVE = 0x1F
# byte 21 = profile bitmask. Confirmed 2026-05-31 by single-byte .reg diff:
# editing slot 0's profile from "all (1-7)" to "profile 1 only" changed
# byte 21 from 0xfe (0b11111110 = bits 1-7) to 0x02 (0b00000010 = bit 1
# only). No other byte changed. Same encoding as Alerts\<N>.profiles.
_PTZ_SCHEDULE_PROFILE_BYTE_OFFSET = 21


def _annotate_ptz_schedule_events(parsed: dict[str, Any]) -> dict[str, Any]:
    """Annotate ``PTZ`` with a decoded ``events_slots`` list when the binary
    ``events`` blob is present.

    Schedule → Events list ("search-back at startup/reset") stores its slots
    as a packed binary blob of fixed-size 28-byte entries. Empirically
    observed fields:

    - ``opcode`` (bytes 0-1 LE uint16) — the BI ``docmd`` opcode for the
      slot's action. For preset moves, opcode = 2200 + preset_number
      (range 2201-2456 = preset 1-256). Other opcodes (profile changes,
      brightness, etc.) live in different ranges per
      reference_bi_reg_decoder_tables.md ``docmd`` table.
    - ``preset`` (decoded from opcode) — present only when the opcode
      falls in the preset range 2201-2456. ``None`` otherwise; consumers
      should fall through to ``opcode`` for non-preset actions.
    - ``profile_mask`` (byte 21) — bitmask of profiles under which this
      slot fires, same encoding as ``Alerts\\<N>.profiles``. Confirmed
      2026-05-31 by single-byte .reg diff (0xfe -> 0x02 when slot edited
      from "all profiles" to "profile 1 only").
    - ``time_type`` (byte 10) — ``"absolute"`` (0x1e) vs
      ``"sunrise_sunset_relative"`` (0x1f). The (hour, minute) bytes
      store the resolved absolute trigger time in either case; the
      type flag preserves "this came from sunrise/sunset" for UI display.
    - ``time_hour`` / ``time_minute`` / ``time_hhmm`` (bytes 12, 14) —
      24-hour clock trigger time. Verified 2026-05-31 by editing a slot
      from sunset (21:36) to absolute 15:00.

    The full 28-byte slot is returned verbatim as ``raw_slot_hex`` for
    forensic re-diffing.

    Primary diagnostic use: reconciling a PTZ swing that has no
    corresponding BI log entry — the schedule slot is the silent mover.
    See reference_bi_scheduled_events_search_back.
    """
    out: dict[str, Any] = {}
    for key, val in parsed.items():
        if key != "PTZ" or not isinstance(val, dict):
            out[key] = val
            continue
        ev = val.get("events")
        if not (isinstance(ev, dict) and ev.get("_type") == "binary"):
            out[key] = val
            continue
        hex_str = ev.get("hex")
        blob_len = ev.get("len")
        if not isinstance(hex_str, str) or not isinstance(blob_len, int):
            out[key] = val
            continue
        # Empty blob is the documented "no scheduled events" state — every
        # spotter camera on this install ships with `len: 0, hex: ""`.
        # Emit ``events_slots: []`` so callers can distinguish "explicitly
        # zero slots configured" from "malformed blob, skipped" (no
        # annotation) and from "camera has no events key at all" (also
        # no annotation).
        if blob_len == 0:
            copy = dict(val)
            copy["events_slots"] = []
            out[key] = copy
            continue
        if blob_len % _PTZ_SCHEDULE_SLOT_BYTES != 0:
            out[key] = val
            continue
        try:
            raw = bytes.fromhex(hex_str)
        except ValueError:
            out[key] = val
            continue
        if len(raw) != blob_len:
            out[key] = val
            continue

        slots: list[dict[str, Any]] = []
        for idx in range(blob_len // _PTZ_SCHEDULE_SLOT_BYTES):
            start = idx * _PTZ_SCHEDULE_SLOT_BYTES
            chunk = raw[start : start + _PTZ_SCHEDULE_SLOT_BYTES]
            opcode = int.from_bytes(
                chunk[
                    _PTZ_SCHEDULE_OPCODE_OFFSET : _PTZ_SCHEDULE_OPCODE_OFFSET
                    + _PTZ_SCHEDULE_OPCODE_BYTES
                ],
                "little",
            )
            preset: int | None
            if (
                _PTZ_SCHEDULE_PRESET_OPCODE_MIN
                <= opcode
                <= _PTZ_SCHEDULE_PRESET_OPCODE_MAX
            ):
                preset = opcode - _PTZ_SCHEDULE_PRESET_OPCODE_BASE
            else:
                preset = None
            profile_mask = chunk[_PTZ_SCHEDULE_PROFILE_BYTE_OFFSET]
            if profile_mask == _PROFILES_NONE_SENTINEL:
                profiles_decoded: list[str] = []
            else:
                profiles_decoded = _decode_bitmask(profile_mask, _PROFILE_LABELS)
            time_type_byte = chunk[_PTZ_SCHEDULE_TIME_TYPE_OFFSET]
            time_type: str | None
            if time_type_byte == _PTZ_SCHEDULE_TIME_TYPE_ABSOLUTE:
                time_type = "absolute"
            elif time_type_byte == _PTZ_SCHEDULE_TIME_TYPE_RELATIVE:
                time_type = "sunrise_sunset_relative"
            else:
                time_type = None
            hour = chunk[_PTZ_SCHEDULE_TIME_HOUR_OFFSET]
            minute = chunk[_PTZ_SCHEDULE_TIME_MINUTE_OFFSET]
            # Sanity check the time bytes; if they're outside 0-23 / 0-59,
            # the offsets are wrong for this slot (or the slot doesn't
            # encode a clock time). Surface as None rather than a bad value.
            time_hhmm: str | None
            if 0 <= hour < 24 and 0 <= minute < 60:
                time_hhmm = f"{hour:02d}:{minute:02d}"
            else:
                time_hhmm = None
            slots.append(
                {
                    "slot_index": idx,
                    "opcode": opcode,
                    "preset": preset,
                    "profile_mask": profile_mask,
                    "profiles": profiles_decoded,
                    "time_type_byte": time_type_byte,
                    "time_type": time_type,
                    "time_hour": hour,
                    "time_minute": minute,
                    "time_hhmm": time_hhmm,
                    "raw_slot_hex": chunk.hex(),
                }
            )

        copy = dict(val)
        copy["events_slots"] = slots
        out[key] = copy
    return out


def shape_reg(
    parsed: dict[str, Any],
    camera_short: str,
    mtime_age_days: float,
    include_masks: bool = False,
    whole: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shape the parsed .reg hive output.

    ``parsed`` is the dict produced by ``reg.py::parse_reg`` (keyed by hive
    subpath). We attach a top-level ``meta`` block with the camera name, the
    file mtime age in days, and a ``stale`` flag for the warning path.

    Subkeys under Alerts/Motion/AI/Clips/Watchdog get a `_synced_with` marker
    when they copy profile 1 or another camera, naming which, so callers don't
    misread their stale field values as the live config. The input ``parsed`` dict is not mutated — passthrough
    entries are shallow-copied before annotation. See
    `_annotate_profile_sync_passthroughs`; give it ``whole``, the whole hive, when
    ``parsed`` is only a part.

    When ``include_masks`` is False (the default), ``maskbits_*`` binary
    blobs have their ``hex`` field stripped and replaced with
    ``_omitted: "hex"`` so a single ``PTZ\\Presets`` read doesn't blow
    token budgets. Set ``include_masks=True`` to get the full polygon
    bytes back; ``raw=true`` at the tool layer also bypasses this.
    """
    data = _annotate_profile_sync_passthroughs(parsed, camera_short, whole)
    data = _annotate_retriggers_label(data)
    data = _annotate_smartzones_label(data)
    data = _annotate_ptz_schedule_events(data)
    if not include_masks:
        data = _strip_maskbits_hex(data)
    return _drop_empty(
        {
            "camera": camera_short,
            "meta": {
                "mtime_age_days": round(mtime_age_days, 2),
                "stale": mtime_age_days > 7.0,
            },
            "data": data,
        }
    )


def _strip_maskbits_hex(data: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict where any value at a ``maskbits_*`` key matching
    the reg parser's binary shape (``{_type: "binary", hex, len}``) has
    its hex replaced with ``_omitted: "hex"``. Non-``maskbits_*`` binaries
    are left alone. Input is not mutated."""
    out: dict[str, Any] = {}
    for key, val in data.items():
        if isinstance(val, dict):
            out[key] = _strip_maskbits_in_subtree(val)
        else:
            out[key] = val
    return out


def _strip_maskbits_in_subtree(subtree: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in subtree.items():
        if (
            k.startswith("maskbits_")
            and isinstance(v, dict)
            and v.get("_type") == "binary"
            and "hex" in v
        ):
            stripped = {kk: vv for kk, vv in v.items() if kk != "hex"}
            stripped["_omitted"] = "hex"
            out[k] = stripped
        elif isinstance(v, dict):
            out[k] = _strip_maskbits_in_subtree(v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# action set decoding (Alerts\OnTrigger\N, Alerts\OnReset\N)
# ---------------------------------------------------------------------------
#
# The decoder tables below were derived empirically from the user's 11-camera
# install (Pass 1, 2026-05-17). Coverage is partial: only the action kinds the
# user has configured are mapped. Unknown codes fall through to type="unknown"
# with the raw integer preserved, so the tool degrades gracefully.

# type codes (Alerts\OnTrigger\N\type). Full 0-13 map confirmed by user
# 2026-05-17. The kind labels are known; per-type payload field names beyond
# type=3 (web/mqtt) and type=12 (do_command) still need Pass 2 mapping.
_ACTION_TYPE: dict[int, str] = {
    0: "sound",
    1: "push",
    2: "run",
    3: "web_or_mqtt",  # disambiguated via web_proto1
    4: "email",
    5: "sms",
    6: "phone",
    7: "dio",
    8: "toast",
    9: "ftp",
    10: "shield",
    11: "schedule",
    12: "do_command",
    13: "wait",
}

# web_proto1 enum (Alerts\OnTrigger\N\web_proto1) for type=3 actions.
# Source: jaydeel ipcamtalk thread 85627 (2026-05-21).
_WEB_PROTO: dict[int, str] = {
    0: "http",
    1: "https",
    2: "mqtt",
}

# run_action enum (Alerts\OnTrigger\N\run_action) for type=2 actions.
# Source: jaydeel ipcamtalk thread 85627 (2026-05-21).
_RUN_ACTION: dict[int, str] = {
    0: "run_program",
    1: "write_file_append",
    2: "write_file_replace",
    3: "delete_file",
}

# trig_allzones enum — zone-match mode for the trig_zones bitmask.
# Source: jaydeel ipcamtalk thread 85627 (2026-05-21).
_TRIG_ALLZONES: dict[int, str] = {
    0: "exact",  # "=" in BI UI
    1: "all",
    2: "any",
}

# retriggers enum — Alert tab "When this camera is re-triggered" dropdown.
# Lives at Alerts\<N>.retriggers (per-profile alert config).
# Source: empirical capture 2026-05-26 by flipping each UI value and diffing
# SecCam_1 .reg exports.
_RETRIGGERS: dict[int, str] = {
    0: "new_triggers_only",
    1: "new_and_all_retriggers",
    2: "new_zones_or_sources_additive",
    3: "new_zones_or_sources_exclusive",
}

# trig_source bitmask — which trigger sources fire this action.
# Source: jaydeel ipcamtalk thread 85627 (2026-05-21). The 7 named bits
# (Motion/ONVIF/Audio/External/DIO/Group/AI) account for every trigger-source
# checkbox in the BI alert-editor UI. Bit 7 (=128) is set on 100% of observed
# rows and corresponds to NO UI control — it's a BI-internal flag (probably
# row-enabled or schema-version). Masked out before decoding so it doesn't
# pollute the raw audit value.
_TRIG_SOURCE_INTERNAL_MASK = 0b10000000  # bit 7
_TRIG_SOURCE_BITS: dict[int, str] = {
    1: "motion",
    2: "onvif",
    3: "audio",
    4: "external",
    5: "dio",
    6: "group",
    14: "ai",
}


def _decode_bitmask(mask: int, labels: list[str]) -> list[str]:
    """Decode a bitmask integer into a list of label strings."""
    if not isinstance(mask, int):
        return []
    return [lbl for i, lbl in enumerate(labels) if mask & (1 << i)]


def _decode_bit_dict(mask: int, bits: dict[int, str]) -> list[str]:
    """Decode a bitmask using a sparse {bit_index: label} map (for non-contiguous bits)."""
    if not isinstance(mask, int):
        return []
    return [bits[b] for b in sorted(bits) if mask & (1 << b)]


# profiles: bits 0-7 = profiles 0-7. BI has 8 profiles total (manual line
# 6031: "There are 8 profiles, 0-7"). Profile 0 is BI's "Inactive" profile;
# profiles 1-7 are user-renameable. profiles=254 (0xfe) = bits 1-7 set =
# "all real profiles" (excludes 0/Inactive). Earlier 7-entry table dropped
# bit 7 silently, mis-reporting profile-7 enabled rows.
# Source: jaydeel ipcamtalk thread 85627 (2026-05-21) + manual § Profiles.
_PROFILE_LABELS = [str(n) for n in range(8)]

# Legacy sentinel: profiles=46 (0x2E) means "no profiles selected".
_PROFILES_NONE_SENTINEL = 46

# trig_zones: bits 0-7 = zones A-H. Per UI3 source (ui3.js ~6114), zone H is
# the "Hotspot" zone in the BI UI — labelled distinctly from regular zones
# A-G. We keep the letter for stability and call out the Hotspot meaning
# in the AGENTS-reference.md decoder table.
_ZONE_LABELS = list("ABCDEFGH")

# diobits: bits 0-31 = DIO 1-32 (1-indexed in BI UI).
# Source: jaydeel ipcamtalk thread 85627 (2026-05-21).
_DIO_LABELS = [str(n) for n in range(1, 33)]


# Individual `command` codes for type=12 (Do Command) actions.
# Source: jaydeel ipcamtalk thread 85627 (2026-05-21).
_DOCMD_INDIVIDUAL: dict[int, str] = {
    1: "admin_request",
    58491: "camera_restart",
    58508: "camera_trigger",
    58473: "camera_snapshot",
    32796: "camera_enable",
    32797: "camera_disable",
    32798: "camera_toggle_enable",
    58662: "camera_show",
    58663: "camera_hide",
    58664: "dio_1_on", 58665: "dio_2_on", 58666: "dio_3_on",
    58674: "dio_1_off", 58675: "dio_2_off",
    58684: "focus_far", 58685: "focus_near",
    58754: "iris_open", 58755: "iris_close",
    58720: "ir_leds_on", 58721: "ir_leds_off", 58722: "ir_leds_auto",
    58686: "pan_left", 58687: "pan_right",
    58688: "tilt_up", 58689: "tilt_down",
    58690: "ptz_home",
    58691: "zoom_in", 58692: "zoom_out",
    59060: "ptz_speed_increase", 59061: "ptz_speed_decrease",
    32945: "patrol_on", 32946: "patrol_off",
    58725: "ptz_preset_previous",
    58694: "mode_50hz", 58695: "mode_60hz", 58696: "mode_outdoor",
    32930: "overlay_toggle",
    32890: "pause_indefinite",
    32891: "pause_reset",
    32892: "pause_add_30s",
    32893: "pause_add_5m", 32901: "pause_add_15m", 32894: "pause_add_30m",
    32895: "pause_add_1h", 32896: "pause_add_2h", 32897: "pause_add_3h",
    32898: "pause_add_5h", 32899: "pause_add_10h",
    58500: "record_toggle",
    58723: "reboot_camera", 58782: "reboot_pc",
    58970: "shutter_1_6", 58971: "shutter_1_12", 58972: "shutter_1_30",
    58973: "shutter_1_60", 58974: "shutter_1_90",
    58976: "shutter_1_200", 58977: "shutter_1_250", 58978: "shutter_1_500",
    58979: "shutter_1_1000", 58980: "shutter_1_2000", 58981: "shutter_1_4000",
    58752: "wiper_off", 58753: "wiper_on",
}


def _decode_command(cmd: int) -> dict[str, Any]:
    """Decode the `command` integer in a type=12 (Do Command) action.

    Source: jaydeel ipcamtalk thread 85627 (2026-05-21).
    """
    if not isinstance(cmd, int):
        return {"command_raw": cmd}
    if 2201 <= cmd <= 2456:
        return {"command": "ptz_preset", "preset": cmd - 2200}
    if 33203 <= cmd <= 33210:
        return {"command": "action_set", "set": cmd - 33202}
    if 58697 <= cmd <= 58712:
        return {"command": "brightness", "value": cmd - 58697}
    if 58713 <= cmd <= 58719:
        return {"command": "contrast", "value": cmd - 58713}
    if 58985 <= cmd <= 58995:
        return {"command": "gain", "percent": (cmd - 58985) * 10}
    if 59050 <= cmd <= 59059:
        return {"command": "ptz_speed", "value": cmd - 59049}
    if 59027 <= cmd <= 59034:
        return {"command": "set_output", "output": cmd - 59026}
    if 59035 <= cmd <= 59042:
        return {"command": "reset_output", "output": cmd - 59034}
    if cmd in _DOCMD_INDIVIDUAL:
        return {"command": _DOCMD_INDIVIDUAL[cmd]}
    return {"command_raw": cmd}


def _shape_action_entry(idx: int, raw: dict[str, Any]) -> dict[str, Any]:
    """Shape one Alerts\\OnTrigger\\N entry into a semantic action dict."""
    t_int = raw.get("type")
    kind = _ACTION_TYPE.get(t_int, "unknown")

    out: dict[str, Any] = {
        "index": idx,
        "type": kind,
        "enabled": bool(raw.get("enabled", 0)),
        "description": raw.get("descript") or None,
    }
    if kind == "unknown":
        out["type_raw"] = t_int

    # filters block (common across all action types)
    filters: dict[str, Any] = {}
    if "profiles" in raw:
        p = raw["profiles"]
        if isinstance(p, int) and p == _PROFILES_NONE_SENTINEL:
            filters["profiles"] = []
        else:
            filters["profiles"] = _decode_bitmask(p, _PROFILE_LABELS)
    if "trig_zones" in raw:
        filters["zones"] = _decode_bitmask(raw["trig_zones"], _ZONE_LABELS)
    if "trig_allzones" in raw:
        mode_int = raw["trig_allzones"]
        mode = _TRIG_ALLZONES.get(mode_int)
        if mode:
            filters["zones_match"] = mode
        else:
            filters["zones_match_raw"] = mode_int
    if raw.get("trig_object"):
        # comma-separated, lowercase for stability (some entries use "Person")
        filters["objects"] = [s.strip().lower() for s in str(raw["trig_object"]).split(",") if s.strip()]
    if raw.get("trig_skip"):
        filters["skip"] = raw["trig_skip"]
    if "trig_source" in raw:
        ts = raw["trig_source"]
        if isinstance(ts, int):
            ts_for_decode = ts & ~_TRIG_SOURCE_INTERNAL_MASK
        else:
            ts_for_decode = ts
        decoded = _decode_bit_dict(ts_for_decode, _TRIG_SOURCE_BITS)
        if decoded:
            filters["trig_source"] = decoded
        # Preserve the original unmasked value so bi_audit_actions can
        # surface any row where bit 7 is clear (invalidating the
        # "always set" assumption documented in
        # reference_bi_trig_source_bit7.md).
        filters["trig_source_raw"] = ts
    # diobits is a universal per-row DIO trigger-gate bitmask (channel N = bit
    # N-1). Distinct from type=7's dio_number (output channel the row drives).
    if "diobits" in raw:
        db = raw["diobits"]
        if isinstance(db, int) and db != 0:
            filters["dio_trigger_gate"] = _decode_bitmask(db, _DIO_LABELS)
    if filters:
        out["filters"] = filters

    # type-specific fields
    if kind == "web_or_mqtt":
        proto_int = raw.get("web_proto1")
        out["protocol"] = _WEB_PROTO.get(proto_int, "unknown")
        if out["protocol"] == "unknown" and proto_int is not None:
            out["protocol_raw"] = proto_int
        for src, dst in [
            ("web_path", "path"),
            ("web_params", "payload"),
            ("web_headers", "headers"),
            ("web_attempts", "attempts"),
            ("web_timeout", "timeout_s"),
        ]:
            if raw.get(src) not in (None, "", 0):
                out[dst] = raw[src]
        if raw.get("mqtt_retain"):
            out["mqtt_retain"] = True

    elif kind == "do_command":
        out.update(_decode_command(raw.get("command")))
        if raw.get("args"):
            out["args"] = raw["args"]
        if raw.get("camname") and raw["camname"] != "(default)":
            out["target_camera"] = raw["camname"]
        if raw.get("remote"):
            out["execute_on_remote"] = True

    elif kind == "run":
        ra_int = raw.get("run_action")
        if ra_int is not None:
            sub = _RUN_ACTION.get(ra_int)
            if sub:
                out["run_action"] = sub
            else:
                out["run_action_raw"] = ra_int

    elif kind == "dio":
        # type=7 output channel is dio_number (single int, 1-based). Legacy
        # fallback to diobits for older exports that lacked the field.
        if "dio_number" in raw:
            out["dio_output"] = raw["dio_number"]
        elif "diobits" in raw:
            out["dio_outputs"] = _decode_bitmask(raw["diobits"], _DIO_LABELS)
        if raw.get("dio_time_ms") not in (None, 0):
            out["pulse_ms"] = raw["dio_time_ms"]
        if raw.get("camdio"):
            out["use_camera_dio"] = True

    elif kind == "sound":
        for src, dst in [
            ("sound_path", "path"),
            ("sound_volume", "volume"),
            ("sound_devname", "device_name"),
        ]:
            if raw.get(src) not in (None, "", 0):
                out[dst] = raw[src]
        if raw.get("sound_camera"):
            out["play_on_camera"] = True
        if raw.get("sound_device"):
            out["play_on_device"] = True
        if raw.get("sound_loop"):
            out["loop"] = True
            if raw.get("sound_looptime"):
                out["loop_seconds"] = raw["sound_looptime"]
        if raw.get("remote"):
            out["execute_on_remote"] = True

    elif kind == "push":
        for src, dst in [
            ("title", "title"),
            ("text", "body"),
            ("tags", "device_tag"),
            ("push_sound", "sound"),
            ("push_imagegroup", "image_group"),
            ("volume", "volume"),
        ]:
            if raw.get(src) not in (None, "", 0):
                out[dst] = raw[src]
        for flag in ("richpush", "richgif", "critical", "camgroup"):
            if raw.get(flag):
                out[flag] = True

    elif kind == "email":
        for src, dst in [
            ("email_recipient", "to"),
            ("email_subject", "subject"),
            ("email_body", "body"),
            ("email_server", "server"),
            ("email_imagegroup", "image_group"),
            ("email_mp4sec", "mp4_seconds"),
            ("email_waitsec", "wait_seconds"),
            ("emailquality", "image_quality"),
            ("emailscale", "image_scale_pct"),
        ]:
            if raw.get(src) not in (None, "", 0):
                out[dst] = raw[src]
        if raw.get("email_2images"):
            out["include_before_after"] = True
        if raw.get("email_alertimage"):
            out["include_alert_image"] = True
        if raw.get("email_images"):
            out["include_images"] = True
        if raw.get("mp4audio"):
            out["mp4_audio"] = True

    elif kind == "sms":
        for src, dst in [
            ("sms_to", "to"),
            ("sms_text", "body"),
            ("sms_subject", "subject"),
            ("sms_carrier", "carrier"),
            ("sms_gateway", "gateway"),
            ("sms_server", "server"),
            ("sms_imagegroup", "image_group"),
            ("sms_quality", "image_quality"),
            ("sms_scale", "image_scale_pct"),
        ]:
            if raw.get(src) not in (None, "", 0):
                out[dst] = raw[src]

    elif kind == "phone":
        for src, dst in [
            ("phone_number", "number"),
            ("phone_number2", "backup_number"),
            ("phone_soundpath", "sound_path"),
            ("phone_soundname", "sound_profile"),
            ("phone_retries", "retries"),
            ("phone_duration", "max_seconds"),
        ]:
            if raw.get(src) not in (None, "", 0):
                out[dst] = raw[src]
        if raw.get("phone_audio"):
            out["audio_enabled"] = True

    elif kind == "toast":
        if raw.get("text"):
            out["body"] = raw["text"]
        if raw.get("image"):
            out["include_hero_image"] = True

    elif kind == "ftp":  # Save JPEG/MP4 (local and/or FTP)
        # source enum: 1=specific_file, 2=group_image, 3=current_camera_image,
        # 4=alert_media. UI options "alert image" and "alert MP4" both write
        # source=4; mp4sec/mp4audio presence distinguishes them.
        src_int = raw.get("source")
        src_map = {1: "specific_file", 2: "group_image",
                   3: "current_camera_image", 4: "alert_media"}
        if src_int in src_map:
            out["source"] = src_map[src_int]
            if src_int == 4:
                if raw.get("mp4sec"):
                    out["alert_media_kind"] = "mp4"
                    out["mp4_seconds"] = raw["mp4sec"]
                    if raw.get("mp4audio"):
                        out["mp4_audio"] = True
                else:
                    out["alert_media_kind"] = "image"
                if raw.get("markup"):
                    out["include_ai_markup"] = True
        elif src_int is not None:
            out["source_raw"] = src_int
        if raw.get("local"):
            out["save_local"] = True
        if raw.get("ftp"):
            out["save_ftp"] = True
        for src, dst in [
            ("localfolder", "local_folder"),
            ("ftpserver", "ftp_server"),
            ("ftpfolder", "ftp_folder"),
            ("remote", "filename_template"),
            ("filename", "filename_override"),
            ("groupname", "group_name"),
            ("camname", "target_camera"),
        ]:
            if raw.get(src) not in (None, "", "(default)"):
                out[dst] = raw[src]

    elif kind == "shield":
        out["shield"] = bool(raw.get("shield", 0))

    elif kind == "schedule":
        if raw.get("bschedule"):
            # BI writes `schedule` as RegSZ (schedule name like "Day_Night").
            out["set_schedule"] = raw.get("schedule", "")
        if raw.get("bprofile"):
            out["set_profile"] = raw.get("profile")
        if raw.get("plock"):
            out["lock_profile"] = True

    elif kind == "wait":
        if raw.get("breaktime") is not None:
            out["max_wait_ms"] = raw["breaktime"]
        mode_int = raw.get("mode")
        if isinstance(mode_int, int):
            conds = []
            if mode_int & 1:
                conds.append("queues_empty")
            if mode_int & 2:
                conds.append("no_longer_triggered")
            if mode_int & 4:
                conds.append("retriggered")
            # empty list = wait full max_wait_ms unconditionally
            out["continue_when"] = conds
        for flag, dst in [
            ("cutclip", "cut_clip"),
            ("cancelq", "cancel_previous_actions"),
            ("reqtrigger", "cancel_if_no_longer_triggered"),
            ("newtime", "adopt_current_time"),
            ("newsources", "adopt_new_sources"),
        ]:
            if raw.get(flag):
                out[dst] = True
        if raw.get("crossing"):
            out["zone_crossing"] = raw["crossing"]

    # always preserve raw for debugging / unmapped fields
    out["raw"] = raw
    return out


def shape_actionset(
    parsed: dict[str, Any],
    camera_short: str,
    mtime_age_days: float,
    hook: str,
) -> dict[str, Any]:
    """Shape the Alerts hive into semantic on_trigger / on_reset action lists.

    ``hook`` is "on_trigger", "on_reset", or "both" — controls which hook lists
    are included in the output. ``parsed`` is the full Alerts subtree from
    ``reg.parse_reg(short, key_path="Alerts")``.
    """
    def collect(hook_name: str) -> dict[str, Any] | None:
        # OnTrigger / OnReset header key (e.g. {"enabled": 1, "count": 3})
        header_key = f"Alerts\\{hook_name}"
        header = parsed.get(header_key) or {}
        # Numeric children
        actions: list[dict[str, Any]] = []
        prefix = f"Alerts\\{hook_name}\\"
        for k, v in parsed.items():
            if k.startswith(prefix):
                tail = k[len(prefix):]
                if tail.isdigit():
                    actions.append(_shape_action_entry(int(tail), v))
        if not actions and not header:
            return None
        actions.sort(key=lambda a: a["index"])
        return {
            # None when the export doesn't say.
            "enabled": bool(header["enabled"]) if "enabled" in header else None,
            "declared_count": header.get("count"),
            "actions": actions,
        }

    out: dict[str, Any] = {
        "camera": camera_short,
        "meta": {
            "mtime_age_days": round(mtime_age_days, 2),
            "stale": mtime_age_days > 7.0,
            "decoder_coverage": "high",
            "decoder_note": (
                "all 13 type codes (0-13, sparse) labeled with per-type "
                "payload decode (sound/push/run/web/email/sms/phone/dio/"
                "toast/save/shield/schedule/do_command/wait); full filter "
                "decode (profiles, trig_zones, trig_allzones, trig_source, "
                "diobits-as-trigger-gate); save (type=9) source enum with "
                "alert-image/MP4 disambiguation; wait (type=13) continue-"
                "when bitmask. trig_source bit 7 is a BI-internal flag "
                "(no UI control) — masked out of the decoded list but "
                "preserved in trig_source_raw so bi_audit_actions can "
                "flag any row where the assumption breaks. See "
                "bi-mcp/AGENTS-reference.md for the full table."
            ),
        },
    }
    copied = _copied_camera(parsed.get("Alerts\\1"), camera_short)
    idle: list[str] = []
    if copied:
        idle.append(f"its Alerts page copies {copied}'s: {copied}'s action set may be used instead, so check both")
    if hook in ("on_trigger", "both"):
        block = collect("OnTrigger")
        if block is not None:
            out["on_trigger"] = block
    if hook in ("on_reset", "both"):
        block = collect("OnReset")
        if block is not None:
            out["on_reset"] = block
    idle += [
        f"its {name} set is switched off"
        for name in ("on_trigger", "on_reset")
        if out.get(name, {}).get("enabled") is False
    ]
    if idle:
        out["meta"]["rows_may_not_run"] = idle
    return _drop_empty(out)
