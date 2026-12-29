"""Blue Iris .reg camera-settings parser.

Camera settings exports from BI are *binary regf hives*, not text registry
files. Parsing them uses the ``python-registry`` package, which ships as a
normal ``bi-mcp`` dependency. The parser runs in-process — no sibling venv
or subprocess fork.

The returned dict shape is::

    {
        "<subkey path>": {
            "<value name>": <value>,
            ...
        },
        ...
    }

Empty subkeys / value-less subkeys are dropped. Binary values
(``REG_BINARY``) are encoded as ``{"_type": "binary", "hex": ..., "len": ...}``.
Passwords, service keys, web headers, program arguments, and all of an http(s) web
action but its host come back as ``(hidden #<tag>)``: see ``_hide_secrets``.
"""

from __future__ import annotations

import hmac
import os
import re
import time
from binascii import hexlify
from pathlib import Path
from typing import Any

from Registry import Registry, RegistryParse

from .errors import BiBadRequest, BiError, BiNotFound

# BI_MCP_REG_DIR resolves at *call* time relative to the current working
# directory, not at import time relative to the source file. This is because
# bi-mcp can be installed as a wheel / via uvx, in which case __file__ lives
# inside the venv's site-packages tree — not next to the user's
# cam settings/ directory. Claude Code launches the server from the project
# dir (e.g. .../blueiris/), so CWD is the right anchor.
#
# Default (when unset) is ./cam settings/ relative to the launch directory.

STALE_THRESHOLD_DAYS = 7.0

# Camera short names per BI convention: alphanumerics, underscore, hyphen.
# Reject anything else — most importantly path separators and "..", which
# would let a caller escape BI_MCP_REG_DIR.
_CAMERA_SHORT_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

# In-process parser bounds. A normal BI camera hive is ~4 levels deep and
# ~100-200 top-level keys, so these are generous ceilings that only trip
# on pathological input (corrupted hive, future BI schema explosion, or
# a deliberately-crafted file). On trip we raise BiError rather than spin
# the MCP server's tool thread for an unbounded time.
_MAX_HIVE_DEPTH = 50
_MAX_HIVE_KEYS = 100_000



# --- hiding secrets ---------------------------------------------------------
#
# Decided by field, not by what a value looks like: a web action's address and
# body are free text, and a secret can take any form there. So for http(s) only
# the host is shown. MQTT topics and payloads stay readable; the audit needs them.

# Passwords, stream and plate-reader keys, web headers. Not plain `token`: those
# are ONVIF profile names.
_SECRET_NAME_RE = re.compile(
    r"(?:pw|pwd|pass|password|passwd|secret|key|alpr_token|headers)$", re.IGNORECASE
)
_MQTT = 2  # web_proto1
_HOST_RE = re.compile(r"(?:[a-z]+://)?(?:[\w.-]+|\[[0-9a-f:]+\])(?::\d+)?(?=[/?#]|$)", re.IGNORECASE)
_DO_COMMAND = 12  # type; its `args` are Blue Iris's own, not a program's
# Best effort for the text that is still shown (MQTT, descriptions, ...): where a
# credential seems to start. Everything after it is hidden, since where one ends
# can't be told.
_SECRET_STARTS_RE = re.compile(
    r"""(?ix)
      [\w-]*(?:token|key|password|passwd|pwd|pass|pw|secret|auth|authorization|signature)
        [\\"']* \s* [=:] \s*
    | --?[\w-]*(?:token|key|password|passwd|pwd|pass|pw|secret)\s+
    | ://(?=\S*@)
    | \bbot(?=\d+:)
    | \bwebhooks?/
    | \bhooks\.slack\.com/services/
    """
)
_TAG_KEY = os.urandom(32)

# Camera stream and control addresses: `camconfig` names, then `.reg` names. Camera
# makers use any name for the password (`loginpas`, `psw`, `p`), so here every value
# is hidden unless its name is known to be harmless. A key that is part of the path
# itself can't be told from the path.
_ADDRESSES = frozenset(
    {"ippath", "subpath", "ip_path", "ip_subpath", "ip_apath", "ptz_page", "image_page", "events_page", "uri"}
)
_HARMLESS_PARAMS = frozenset(
    """action audio bitrate camera ch channel cmd codec compression fps height proto quality rate res
    resolution stream streamtype subtype trackid transportmode unicast video videocodec width""".split()
)
_PARAM_RE = re.compile(r"[^?&;/]+")


def camera_short_token(value: Any, short: str) -> Any:
    """Substitute a camera's short name with the ``<CAM>`` token inside
    string values so per-camera paths like ``ai/SecCam_3/motion`` don't
    false-positive as outliers.

    Uses word-boundary matching to avoid mangling prefix-overlapping
    names: substituting ``SecCam_1`` inside ``ai/SecCam_10/motion`` must
    NOT yield ``ai/<CAM>0/motion``. The boundary requires that neither
    neighbor character is alphanumeric or underscore — matching the
    camera-short regex used by ``reg.resolve_reg_file``.

    Non-string values pass through unchanged; lists recurse.
    """
    if isinstance(value, str):
        if short not in value:
            return value
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(short)}(?![A-Za-z0-9_])"
        return re.sub(pattern, "<CAM>", value)
    if isinstance(value, list):
        return [camera_short_token(v, short) for v in value]
    return value


def _hidden(value: Any, short: str) -> str:
    """Stands in for a hidden value. The tag is equal for equal values, so the
    audit still sees a camera that differs; its key is new in every process, so it
    can't be used to guess the value."""
    text = repr(camera_short_token(value, short) if short else value).encode("utf-8", "replace")
    return f"(hidden #{hmac.new(_TAG_KEY, text, 'sha256').hexdigest()[:12]})"


def _hide_in_address(address: str, short: str) -> str:
    """Shows the harmless start of an address and hides all from the first doubtful
    part on: where a secret ends can't be told."""
    start = _SECRET_STARTS_RE.search(address)
    end = 0 if "@" in address else start.start() if start else len(address)
    query = address.find("?")
    host = _HOST_RE.match(address) if "://" in address else None
    for m in _PARAM_RE.finditer(address, host.end() if host else 0):
        name, eq, value = m.group().partition("=")
        if eq:
            harmless = name.lower() in _HARMLESS_PARAMS and re.fullmatch(r"[\w.-]*", value)
        else:  # part of the path, or a bare value in the query
            harmless = ":" not in name and (query < 0 or m.start() < query)
        if not harmless:
            end = min(end, m.start())
            break
    return address if end == len(address) else address[:end] + _hidden(address[end:], short)


def _hide_secrets(vals: dict[str, Any], short: str) -> dict[str, Any]:
    """One key's values, with secrets hidden. See the note above."""
    lower = {k.lower(): v for k, v in vals.items()}
    out: dict[str, Any] = {}
    for k, v in vals.items():
        name = k.lower()
        web = name in ("web_path", "web_params") and lower.get("web_proto1") != _MQTT
        if not v or not isinstance(v, (str, bytes, list, tuple)):
            pass
        elif name in _ADDRESSES and isinstance(v, str):
            v = _hide_in_address(v, short)
        elif (
            _SECRET_NAME_RE.search(name)
            or name == "web_params" and web
            or name == "args" and lower.get("type") != _DO_COMMAND
        ):  # fmt: skip
            v = _hidden(v, short)
        elif web:
            host = _HOST_RE.match(v) if isinstance(v, str) and "@" not in v else None
            if not host:
                v = _hidden(v, short)
            elif host.end() < len(v):
                # Address and query apart: the audit groups by address, and the
                # query is where a key usually is.
                address, _, query = v.partition("?")
                v = f"{host.group()} {_hidden(address, short)}"
                if query:
                    v += f" {_hidden(query, short)}"
        elif isinstance(v, str):
            start = _SECRET_STARTS_RE.search(v)
            if start and start.end() < len(v):
                v = v[: start.end()] + _hidden(v, short)
        out[k] = v
    return out


def hide_address_secrets(config: Any) -> Any:
    """A `camconfig` reply with any password in its stream addresses hidden."""
    if not isinstance(config, dict):
        return config
    paths = {k: config[k] for k in ("ippath", "subpath") if k in config}
    return {**config, **_hide_secrets(paths, "")}


def _serialize(v: Any) -> Any:
    # python-registry returns mostly native types for ints / strings; binary
    # values come back as bytes. Hex-encode bytes so the result is portable.
    if isinstance(v, bytes):
        return {"_type": "binary", "hex": hexlify(v).decode("ascii"), "len": len(v)}
    if isinstance(v, (list, tuple)):
        return [_serialize(x) for x in v]
    return v


def _walk(
    key: Any,
    prefix: str = "",
    depth: int = 0,
    budget: dict[str, int] | None = None,
    short: str = "",
) -> dict[str, dict[str, Any]]:
    if budget is None:
        budget = {"keys": 0}
    if depth > _MAX_HIVE_DEPTH:
        raise BiError(
            f"hive nesting exceeds {_MAX_HIVE_DEPTH} levels at {prefix!r} — "
            "refusing to recurse further (likely corrupted hive)"
        )
    budget["keys"] += 1
    if budget["keys"] > _MAX_HIVE_KEYS:
        raise BiError(
            f"hive contains more than {_MAX_HIVE_KEYS} keys — "
            "refusing to continue parsing (likely corrupted hive)"
        )
    out: dict[str, dict[str, Any]] = {}
    name = prefix or key.name()
    vals: dict[str, Any] = {}
    for val in key.values():
        try:
            vals[val.name()] = val.value()
        except (UnicodeDecodeError, RegistryParse.RegistryStructureDoesNotExist):
            continue
    if vals:
        out[name] = {k: _serialize(v) for k, v in _hide_secrets(vals, short).items()}
    for sub in key.subkeys():
        sub_path = f"{name}\\{sub.name()}" if name else sub.name()
        out.update(_walk(sub, sub_path, depth + 1, budget, short))
    return out


def _walk_hive(r: Any, key_path: str | None, short: str) -> dict[str, dict[str, Any]]:
    """The flat-by-subkey-path dict of an open hive, or of ``key_path`` in it.

    Raises ``Registry.RegistryKeyNotFoundException`` if ``key_path`` is set
    and doesn't exist in the hive. Other parser failures propagate as
    whatever exception ``python-registry`` raises.
    """
    root = r.root()
    if key_path:
        key = root.find_key(key_path)
        # `find_key` is case-insensitive and tolerates a trailing backslash,
        # so echo the hive's CANONICAL path (relative to the root, as the
        # full-hive branch below does), never the caller's spelling — the
        # shaper's annotators match page names exactly (audit A1).
        canonical = key.path()[len(root.path()) + 1:]
        return _walk(key, prefix=canonical, short=short)
    # Share one budget across every top-level subtree — otherwise a hive
    # with many top-level subkeys could do N×_MAX_HIVE_KEYS work before
    # the guard trips.
    budget: dict[str, int] = {"keys": 0}
    out: dict[str, dict[str, Any]] = {}
    for sub in root.subkeys():
        out.update(_walk(sub, prefix=sub.name(), budget=budget, short=short))
    return out


def _reg_dir() -> Path:
    """Resolve the directory where .reg exports live. Env override wins;
    default is ``./cam settings/`` relative to the current working directory."""
    override = os.environ.get("BI_MCP_REG_DIR")
    if override:
        return Path(override).expanduser()
    return Path.cwd() / "cam settings"


def resolve_reg_file(camera_short: str) -> Path:
    """Map a camera short name to its .reg file path.

    Validates the short name against a strict pattern (alphanumeric +
    ``_``/``-``) before composing the path — without this, a caller could
    pass ``../../etc/passwd`` and escape BI_MCP_REG_DIR. Raises
    ``BiNotFound`` if no matching file exists, or ``BiBadRequest`` if the
    name is malformed.
    """
    if not camera_short:
        raise BiBadRequest("bi_get_reg requires a camera short name")
    if not _CAMERA_SHORT_RE.fullmatch(camera_short):
        raise BiBadRequest(
            f"Invalid camera short name {camera_short!r}: must contain only "
            "letters, digits, underscores, and hyphens (no path separators, "
            "spaces, or '..')."
        )
    reg_dir = _reg_dir()
    target = reg_dir / f"{camera_short}.reg"
    if not target.exists():
        raise BiNotFound(
            f"No .reg export found at {target}. Re-export the camera (right-click "
            f"in Blue Iris → Camera settings → Copy/import → Export) and save it "
            f"into {reg_dir}, or set BI_MCP_REG_DIR to point at a different "
            f"directory."
        )
    return target


def list_reg_cameras() -> list[str]:
    """Return camera short names with a ``.reg`` export in ``_reg_dir()``,
    sorted alphabetically. Used by audit tools that need to walk the whole
    install without a pre-built roster."""
    reg_dir = _reg_dir()
    if not reg_dir.is_dir():
        return []
    shorts: list[str] = []
    for p in reg_dir.glob("*.reg"):
        stem = p.stem
        if _CAMERA_SHORT_RE.fullmatch(stem):
            shorts.append(stem)
    shorts.sort()
    return shorts


def _read(
    camera_short: str, key_path: str | None, *, whole: bool
) -> tuple[dict[str, Any], dict[str, Any], float]:
    reg_file = resolve_reg_file(camera_short)
    try:
        # One open file for all of it: a refresh can replace the export at any time.
        with open(reg_file, "rb") as f:
            age = (time.time() - os.fstat(f.fileno()).st_mtime) / 86400.0
            r = Registry.Registry(f)
        parsed = _walk_hive(r, key_path, reg_file.stem)
        everything = _walk_hive(r, None, reg_file.stem) if whole and key_path else parsed
    except Registry.RegistryKeyNotFoundException as e:
        raise BiNotFound(f"key {key_path!r} not found in {reg_file.name}") from e
    except Exception as e:
        raise BiError(f"failed to parse {reg_file}: {e}") from e
    return parsed, everything, age


def parse_reg(camera_short: str, key_path: str | None = None) -> tuple[dict[str, Any], float]:
    """Parse the .reg file for ``camera_short``.

    Returns ``(parsed_data, mtime_age_days)``. ``parsed_data`` is keyed by
    backslash-joined registry subpath relative to the hive root (which is
    itself the camera short name); see module docstring for the shape.

    Raises ``BiNotFound`` if the .reg file is missing or ``key_path`` is
    absent from the hive. ``BiError`` for any other parse failure — the
    in-process parser surfaces python-registry exceptions directly, so the
    catch-all here is the only crash-isolation boundary the MCP server has.
    """
    parsed, _, age = _read(camera_short, key_path, whole=False)
    return parsed, age


def parse_reg_with_whole(
    camera_short: str, key_path: str | None = None
) -> tuple[dict[str, Any], dict[str, Any], float]:
    """``parse_reg``, plus the whole hive from the same read of the file, for what
    the asked-for part can't show by itself."""
    return _read(camera_short, key_path, whole=True)
