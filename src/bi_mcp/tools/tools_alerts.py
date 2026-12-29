"""Alert + clip-info tools — the alert investigation chain."""

from __future__ import annotations

from typing import Any

from .. import shapers
from ..client import BiClients
from ..errors import BiBadRequest
from ..utils.logging import log_tool_usage
from ..utils.time import database_list, date_window, list_filters
from .registry import register_tool
from .tools_status import COMMON_SCHEMA, OUTSIDE_TEXT


@log_tool_usage("bi_list_alerts")
def _tool_list_alerts(client: BiClients, args: dict) -> Any:
    if not args.get("camera"):
        raise BiBadRequest(
            "bi_list_alerts requires a 'camera' argument (camera short name, e.g. "
            "'SecCam_3', or 'Index' for all cameras)"
        )
    payload: dict[str, Any] = {}
    # `reset=true` clears BI's new-alert counters — a mutation, deliberately
    # not forwarded.
    payload["camera"] = args["camera"]
    payload.update(list_filters(args))
    payload.update(date_window(args))
    # limit: null/absent = default; a non-integer is a caller error.
    limit_arg = args.get("limit")
    try:
        limit = 50 if limit_arg is None else int(limit_arg)
    except (TypeError, ValueError) as e:
        raise BiBadRequest(f"limit must be an integer (got {limit_arg!r})") from e
    raw = database_list(client, client.call("alertlist", **payload))
    if args.get("raw"):
        # An explicit limit still caps a raw list (entries stay verbatim).
        if args.get("limit") is not None and isinstance(raw, list):
            return raw[: max(0, limit)]
        return raw
    return shapers.note_truncation(shapers.shape_alerts(raw, limit=limit), raw, "alerts", most=2048)


@log_tool_usage("bi_get_clip_info")
def _tool_get_clip_info(client: BiClients, args: dict) -> Any:
    path = args.get("path") or args.get("clip")
    if not path:
        raise BiBadRequest(
            "bi_get_clip_info requires a 'path' argument (the clip path/identifier)"
        )
    raw = client.call("clipstats", path=path)
    if args.get("raw"):
        return raw
    return shapers.shape_clip_info(raw, path)


def register() -> None:
    register_tool(
        "bi_list_alerts",
        _tool_list_alerts,
        description=(
            "Recent alerts with AI memo (object, confidence, license plate), zones "
            "triggered, and clip path. Requires 'camera' short name (or 'Index' for all). "
            "**First stop for 'what fired when' / reconstructing an alert chain** — "
            "per-alert timestamps and memos, no dedup. Use this before bi_list_log "
            "when investigating a specific event. "
            "Optional 'startdate'/'enddate' accept unix epoch int, ISO-8601 "
            "('2026-05-27T14:09:02Z'), or relative shorthand ('-2h', '-1d'). "
            "'view' (filter; see schema for full enum), 'search' (memo substring). "
            "'limit' default 50; a cut list ends with a 'truncated' entry. Blue Iris sends "
            "at most the newest 2048 (raw=true doesn't say so). "
            "**By default Blue Iris leaves out alerts its AI cancelled, also with view='all': "
            "pass view='cancelled' for those** before concluding that nothing triggered. A camera "
            "can also be set to show them here, or to delete them (then only bi_list_log has them). "
            "Crossover note: if 'view' is set to 'flagged', BI may also return *clip* "
            "items here; those clips lack the 'zones' field and their 'msec' is the "
            "clip length, not alert length." + OUTSIDE_TEXT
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
                        "Earliest alert. Int (UTC sec), ISO-8601 with a time zone, or relative "
                        "shorthand like '-2h', '-1d'."
                    ),
                },
                "enddate": {
                    "description": (
                        "Latest alert. Int (UTC sec), ISO-8601 with a time zone, or relative "
                        "shorthand like '-2h', '-1d'."
                    ),
                },
                "view": {
                    "type": "string",
                    "description": (
                        "Database view filter. Per BI manual § *alertlist*: 'all', "
                        "'new', 'stored', 'alerts', 'aux1'..'aux7', 'flagged', 'export', "
                        "'archive', 'people', 'vehicles', 'confirmed', 'canceled'. "
                        "Per UI3 source (additional values it sends): 'zonea'..'zoneh', "
                        "'dio', 'onvif', 'audio', 'external', 'cancelled' (British). "
                        "Crossover: 'flagged' may also return clip items (no 'zones' "
                        "field)."
                    ),
                },
                "search": {"type": "string", "description": "Memo substring filter (server-side)."},
                "limit": {"type": "integer", "description": "Max alerts (default 50). An explicit limit also caps raw=true output."},
            },
            "required": ["camera"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "title": "List BI alerts"},
    )

    register_tool(
        "bi_get_clip_info",
        _tool_get_clip_info,
        description=(
            "Forensic detail for one clip/alert: resolution, duration, AI/profile/"
            "schedule/zones active at trigger time. For an alert, pass its 'path' from "
            "bi_list_alerts, not its 'clip' (the shared parent recording: no memo or zones). "
            "An alert's length is 'alertmsec'; 'msec' and 'filesize' are the "
            "parent recording's." + OUTSIDE_TEXT
        ),
        schema={
            "type": "object",
            "properties": {
                **COMMON_SCHEMA,
                "path": {
                    "type": "string",
                    "description": "An alert's 'path' from bi_list_alerts, or a clip's 'path' from bi_list_clips.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "title": "Get BI clip info"},
    )
