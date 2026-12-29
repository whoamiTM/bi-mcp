"""Clip-list tool — full clip inventory, complementary to bi_list_alerts."""

from __future__ import annotations

from typing import Any

from .. import shapers
from ..client import BiClients
from ..errors import BiBadRequest
from ..utils.logging import log_tool_usage
from ..utils.time import database_list, date_window, list_filters
from .registry import register_tool
from .tools_status import COMMON_SCHEMA, OUTSIDE_TEXT


@log_tool_usage("bi_list_clips")
def _tool_list_clips(client: BiClients, args: dict) -> Any:
    # Per BI manual § *cliplist*: `camera` is required (short name or group
    # name). Use 'Index' for all cameras, matching `alertlist`'s convention.
    camera = args.get("camera")
    if not camera:
        raise BiBadRequest(
            "bi_list_clips requires a 'camera' argument (camera short name, e.g. "
            "'SecCam_3', or 'Index' for all cameras)"
        )
    payload: dict[str, Any] = {"camera": camera}
    # `delete=true` deletes ALL items matched by the query — a destructive
    # mutation deliberately not forwarded. Same reasoning as
    # `bi_list_alerts` stripping `reset`.
    if "tiles" in args:
        payload["tiles"] = args["tiles"]
    payload.update(list_filters(args))
    payload.update(date_window(args))
    # limit: null/absent = default; a non-integer is a caller error.
    limit_arg = args.get("limit")
    try:
        limit = 50 if limit_arg is None else int(limit_arg)
    except (TypeError, ValueError) as e:
        raise BiBadRequest(f"limit must be an integer (got {limit_arg!r})") from e
    raw = database_list(client, client.call("cliplist", **payload))
    if args.get("raw"):
        # An explicit limit still caps a raw list (entries stay verbatim).
        if args.get("limit") is not None and isinstance(raw, list):
            return raw[: max(0, limit)]
        return raw
    return shapers.note_truncation(shapers.shape_cliplist(raw, limit=limit), raw, "clips", most=4096)


def register() -> None:
    register_tool(
        "bi_list_clips",
        _tool_list_clips,
        description=(
            "Recent recorded clips for a camera: path, duration, resolution, flags, "
            "memo. Complementary to bi_list_alerts (clips include continuous "
            "recordings; alerts are AI/motion events). Requires 'camera' short name "
            "(or 'Index' for all). Optional 'view' (filter; see schema for full enum), "
            "'startdate'/'enddate' accept unix epoch int, ISO-8601 with a time zone, or relative "
            "shorthand ('-2h', '-1d'), and match when a clip STARTED: a recording already "
            "running at 'startdate' is not listed, so for 'was it recording at T' use "
            "bi_get_timeline. 'search' (memo substring, server-side), "
            "'tiles' (true=one entry per day, useful for calendar views). 'limit' "
            "default 50; a cut list ends with a 'truncated' entry. Blue Iris sends "
            "at most the newest 4096 (raw=true doesn't say so). Crossover note: alert-side view values (e.g. 'alerts', "
            "'people', 'zonea') will return *alert* items in this response — they "
            "have an 'msec' field meaning alert length (not clip length) and lack "
            "the 'zones' field. UI3 v91 fixed a bug where this was mishandled." + OUTSIDE_TEXT
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "camera": {
                    "type": "string",
                    "description": "Camera short name (required). Use 'Index' for all cameras.",
                },
                "startdate": {
                    "description": (
                        "Earliest clip start. Int (UTC sec), ISO-8601 with a time zone, or relative "
                        "shorthand like '-2h', '-1d'."
                    ),
                },
                "enddate": {
                    "description": (
                        "Latest clip start. Int (UTC sec), ISO-8601 with a time zone, or relative "
                        "shorthand like '-2h', '-1d'."
                    ),
                },
                "view": {
                    "type": "string",
                    "description": (
                        "Database view filter. Per BI manual § *cliplist*: 'all', "
                        "'new', 'stored', 'alerts', 'aux1'..'aux5', 'flagged', 'export', "
                        "'archive', 'confirmed', 'canceled'. Per UI3 source (extra "
                        "alert-side values that work here, returning alert items): "
                        "'people', 'vehicles', 'zonea'..'zoneh', 'dio', 'onvif', "
                        "'audio', 'external', 'cancelled' (British)."
                    ),
                },
                "search": {"type": "string", "description": "Memo substring filter (server-side)."},
                "tiles": {
                    "type": "boolean",
                    "description": "If true, return one entry per day instead of one per clip.",
                },
                "limit": {"type": "integer", "description": "Max clips returned (default 50). An explicit limit also caps raw=true output."},
            },
            "required": ["camera"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "title": "List BI clips"},
    )
