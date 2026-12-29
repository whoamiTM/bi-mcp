"""Shared time-parsing helpers for BI tools."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any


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
        return int(time.time()) - n * _REL_UNITS[unit]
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
    return int(dt.timestamp())
