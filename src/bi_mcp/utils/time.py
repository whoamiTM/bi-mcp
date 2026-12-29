"""Shared checks for BI tools: times, date windows, list filters and lists with no data."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from ..errors import BiBadRequest, BiError


_REL_RE = re.compile(r"^-(\d+)([smhd])$")
_REL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _epoch(value: int | float, arg_name: str) -> int:
    if isinstance(value, bool) or not (value == 0 or 1e9 <= value < 1e10):
        raise ValueError(
            f"{arg_name}={value!r} is not an epoch time in seconds. Accepted: epoch "
            "seconds, ISO-8601 with a time zone, or relative ('-15m','-2h','-1d')."
        )
    return int(value)


def parse_since(value: Any, *, arg_name: str = "since") -> int:
    """Parse a time arg into a UTC epoch (seconds).

    Accepts:
      * int / numeric string — epoch seconds (0 = from the beginning). Anything
        else that isn't a 2001-2286 epoch is refused: ``20261228`` or
        milliseconds would otherwise silently mean 1970 or the far future.
      * Relative shorthand like ``-15m``, ``-2h``, ``-1d``.
      * ISO-8601 string parseable by ``datetime.fromisoformat``, with a time
        zone. Without one it is refused: we can't tell local time from UTC.
    """
    if isinstance(value, (int, float)):
        return _epoch(value, arg_name)
    if not isinstance(value, str) or not value:
        raise ValueError(
            f"{arg_name} must be an int (UTC seconds), ISO-8601 string, "
            "or relative shorthand like '-15m', '-2h', '-1d'"
        )
    s = value.strip()
    if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
        return _epoch(int(s), arg_name)
    m = _REL_RE.match(s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return _epoch(int(time.time()) - n * _REL_UNITS[unit], arg_name)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(
            f"{arg_name}={value!r} not parseable. Accepted: int epoch seconds, "
            "ISO-8601 ('2026-05-23T14:00:00Z'), or relative ('-15m','-2h','-1d')."
        ) from e
    if dt.tzinfo is None:
        raise ValueError(
            f"{arg_name}={value!r} has no time zone. Add the offset for the time you "
            "mean ('2026-05-23T14:00:00-04:00'), or 'Z' for UTC."
        )
    return _epoch(dt.timestamp(), arg_name)


def refuse_future(epoch: int, arg_name: str) -> None:
    """Nothing is later than now, so the empty answer would read as "none".
    Five minutes of slack: Blue Iris runs on another clock."""
    if epoch > time.time() + 300:
        raise BiBadRequest(f"{arg_name} is in the future, so nothing can match.")


def date_window(args: dict[str, Any]) -> dict[str, int]:
    """The ``startdate``/``enddate`` given, as epochs. Refuses a window that
    can't match anything: Blue Iris answers it with an empty list."""
    out: dict[str, int] = {}
    for k in ("startdate", "enddate"):
        if args.get(k) is not None:
            try:
                out[k] = parse_since(args[k], arg_name=k)
            except ValueError as e:
                raise BiBadRequest(str(e)) from e
    if out.get("enddate") == 0:
        raise BiBadRequest("enddate 0 is 1970, so nothing can match. Leave it out for 'until now'.")
    if "startdate" in out:
        refuse_future(out["startdate"], "startdate")
        if out["startdate"] > out.get("enddate", out["startdate"]):
            raise BiBadRequest("startdate is after enddate, so nothing can match.")
    return out


# Manual § alertlist and § cliplist, plus the extra ones UI3 sends. Blue Iris
# ignores case.
_VIEWS = (
    "all", "new", "stored", "alerts", "aux1", "aux2", "aux3", "aux4", "aux5", "aux6", "aux7",
    "flagged", "export", "archive", "people", "vehicles", "confirmed", "canceled", "cancelled",
    "zonea", "zoneb", "zonec", "zoned", "zonee", "zonef", "zoneg", "zoneh",
    "dio", "onvif", "audio", "external",
)  # fmt: skip


def refuse_empty(args: dict[str, Any], *names: str) -> None:
    """An empty filter would match everything, as if it had not been given."""
    for k in names:
        value = args.get(k)
        if value == [] or (isinstance(value, str) and not value.strip()):
            raise BiBadRequest(f"'{k}' is empty. Leave it out to not filter by it.")


def known_camera(camlist: Any, camera: str, *, group_ok: bool, advice: str = "") -> str:
    """``camera`` as Blue Iris spells it, or refuse. For commands that don't check
    it: `timeline` answers an unknown name with every camera's activity, and the
    log is matched here, where a near miss would find nothing."""
    if not isinstance(camlist, list):
        raise BiError(f"camlist returned an unexpected payload: {type(camlist).__name__}, not a list")
    names = [
        str(c["optionValue"])
        for c in camlist
        if isinstance(c, dict) and c.get("optionValue") and (group_ok or "group" not in c)
    ]
    for name in names:
        if name.casefold() == str(camera).casefold():
            return name
    what = "camera or group" if group_ok else "camera"
    raise BiBadRequest(f"There is no {what} {camera!r}. Blue Iris has: {', '.join(names)}.{advice}")


def refuse_busy_database(client: Any) -> None:
    """Raise if Blue Iris is working on its clip database. During the daily compact
    (2 min live, 700k records) `cliplist` and `alertlist` answer a bare success with
    no data, as if nothing were there, and `timeline` doesn't answer."""
    status = client.call("status")
    doing = status.get("clipprocess") if isinstance(status, dict) else None
    if isinstance(doing, str) and doing.strip() not in ("", "-"):
        raise BiError(
            f"Blue Iris gave no data, and its clip database is busy ({' '.join(doing.split())}). "
            "This does not show that there is nothing.",
            hint="Try again in a few minutes. The daily compact usually causes this.",
        )


def database_list(client: Any, raw: Any) -> Any:
    """An `alertlist` or `cliplist` reply, with "no data" as an empty list, unless
    the database is busy."""
    if raw != {"result": "success"}:
        return raw
    refuse_busy_database(client)
    return []


def list_filters(args: dict[str, Any]) -> dict[str, Any]:
    """``view`` and ``search``, checked. Blue Iris answers a view it doesn't know
    with an empty list."""
    refuse_empty(args, "search")
    view = args.get("view")
    if view is not None and str(view).lower() not in _VIEWS:
        raise BiBadRequest(f"There is no view {view!r}. Views: {', '.join(_VIEWS)}.")
    return {k: args[k] for k in ("view", "search") if args.get(k) is not None}
