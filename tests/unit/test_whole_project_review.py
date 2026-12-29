"""Bugs found by the whole-project review of 2026-12-29: each looked fine to the
caller while something was missing, ignored or wrong."""

from __future__ import annotations

import importlib
import importlib.util
import re
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bi_mcp import cli, reg, shapers
from bi_mcp.errors import BiAdminRequired, BiBadRequest, BiError, BiMutationsDisabled, BiNotFound
from bi_mcp.tools import (
    tools_actionset,
    tools_alert_image,
    tools_alerts,
    tools_audit_actions,
    tools_cameras,
    tools_clips,
    tools_explain_alert,
    tools_log,
    tools_mutations,
    tools_ptz,
    tools_reg,
    tools_snapshot,
    tools_status,
    tools_timeline,
)
from bi_mcp.tools import registry
from bi_mcp.utils.time import parse_since

ROOT = Path(__file__).resolve().parents[2]
_MODULES = (
    tools_actionset, tools_alert_image, tools_alerts, tools_audit_actions, tools_cameras,
    tools_clips, tools_explain_alert, tools_log, tools_mutations, tools_ptz, tools_reg,
    tools_snapshot, tools_status, tools_timeline,
)  # fmt: skip


@pytest.fixture
def every_tool(monkeypatch):
    """All 24 tools, whatever other tests or the environment registered."""
    for name in ("TOOLS", "TOOL_DESCRIPTIONS", "TOOL_ANNOTATIONS", "TOOL_SCHEMAS"):
        monkeypatch.setattr(registry, name, {})
    for m in _MODULES:
        m.register()
    assert len(registry.TOOLS) == 24
    return registry


# --- unknown arguments ------------------------------------------------------


def test_every_tool_refuses_unknown_arguments(every_tool):
    """`since` on bi_list_alerts was dropped, and 50 unfiltered alerts came back."""
    loose = [n for n, s in every_tool.TOOL_SCHEMAS.items() if s.get("additionalProperties") is not False]
    assert loose == []


@pytest.mark.parametrize(
    ("argv", "says"),
    [
        (["--camera=a", "--since=-1h"], "'since' was unexpected"),
        (["--camera=a", "--search"], "True is not of type 'string'"),
        (["--camera=a", "--raw=no"], "'no' is not of type 'boolean'"),
    ],
)
def test_cli_checks_arguments_like_the_server(every_tool, monkeypatch, capsys, argv, says):
    client = MagicMock()
    pkg = importlib.import_module("bi_mcp.tools")
    monkeypatch.setitem(pkg.TOOLS, "bi_list_alerts", every_tool.TOOLS["bi_list_alerts"])
    monkeypatch.setitem(pkg.TOOL_SCHEMAS, "bi_list_alerts", every_tool.TOOL_SCHEMAS["bi_list_alerts"])
    monkeypatch.setattr(cli, "from_env", lambda: client)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)  # the real one has credentials
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    assert cli.cli_main(["bi_list_alerts", *argv]) == 1
    assert says in capsys.readouterr().err
    client.call.assert_not_called()


_LEVELS = {"properties": {"levels": {"type": "array", "items": {"type": "integer"}}}}


def test_cli_still_takes_a_list():
    assert cli._parse_kv_args(["--levels=[1,2]"], _LEVELS) == {"levels": [1, 2]}




# --- filters that can't match, or that were dropped ---------------------------


_LISTS = [tools_alerts._tool_list_alerts, tools_clips._tool_list_clips]


@pytest.mark.parametrize("tool", _LISTS)
def test_misspelled_view_is_refused(tool):
    """Blue Iris answers an unknown view with nothing, which reads as "no alerts"."""
    client = MagicMock()
    client.call.return_value = []
    with pytest.raises(BiBadRequest, match="'persn'.*people"):
        tool(client, {"camera": "a", "view": "persn"})
    client.call.assert_not_called()
    for ok in ("people", "Cancelled", "zoneh", "aux7"):
        tool(client, {"camera": "a", "view": ok})
        assert client.call.call_args.kwargs["view"] == ok


@pytest.mark.parametrize("tool", [*_LISTS, tools_timeline._tool_get_timeline])
def test_window_that_matches_nothing_is_refused(tool):
    client = _client(dict.fromkeys(("alertlist", "cliplist", "timeline"), []))
    with pytest.raises(BiBadRequest, match="enddate 0"):
        tool(client, {"camera": "Front", "startdate": 0, "enddate": 0})
    with pytest.raises(BiBadRequest, match="after enddate"):
        tool(client, {"camera": "a", "startdate": "-1h", "enddate": "-2h"})
    with pytest.raises(BiBadRequest, match="in the future"):
        tool(client, {"camera": "a", "startdate": int(time.time()) + 86400})
    client.call.assert_not_called()
    tool(client, {"camera": "Front", "startdate": int(time.time()) + 100})  # clocks differ
    sent = client.call.call_args.kwargs
    assert sent["startdate"] <= sent.get("enddate", sent["startdate"])


def test_log_since_in_the_future_is_refused():
    with pytest.raises(BiBadRequest, match="in the future"):
        tools_log._tool_list_log(MagicMock(), {"since": int(time.time()) + 86400})


@pytest.mark.parametrize("value", ["1926-12-28T12:00:00Z", "-99999d"])
def test_every_kind_of_time_is_range_checked(value):
    with pytest.raises(ValueError, match="epoch"):
        parse_since(value)


@pytest.mark.parametrize(
    ("arg", "value"),
    [("camera", ""), ("obj", ""), ("match", ""), ("regex", ""), ("match", "  "), ("levels", []), ("levels", "[]")],
)
def test_empty_log_filter_is_refused(arg, value):
    with pytest.raises(BiBadRequest, match=f"'{arg}' is empty"):
        tools_log._tool_list_log(MagicMock(), {arg: value})


_CAMLIST = [
    {"optionValue": "Index", "group": ["Front"]},
    {"optionValue": "Front", "optionDisplay": "Front door"},
]


def _client(cmds):
    """Answers each command from `cmds`, and camlist with one camera."""
    replies = {"camlist": _CAMLIST, **cmds}
    client = MagicMock()
    client.call.side_effect = client.admin_call.side_effect = lambda cmd, **k: replies[cmd]
    return client


def test_timeline_of_an_unknown_camera_is_refused():
    """Blue Iris answers it with every camera's activity."""
    client = _client({"timeline": {"alerts": [], "clips": []}})
    with pytest.raises(BiBadRequest) as e:
        tools_timeline._tool_get_timeline(client, {"camera": "Frnt"})
    assert str(e.value) == "There is no camera or group 'Frnt'. Blue Iris has: Index, Front."
    for ok in ("Front", "front", "index"):
        tools_timeline._tool_get_timeline(client, {"camera": ok})


def test_log_camera_must_be_one_camera():
    """The log matches names exactly, so a near miss read as "nothing logged"."""
    line = {"obj": "Front", "msg": "x", "date": 1}
    client = _client({"log": [line, {**line, "obj": "App"}]})
    assert tools_log._tool_list_log(client, {"camera": "front"})["matched"] == 1
    for bad in ("Index", "Frnt"):
        with pytest.raises(BiBadRequest) as e:
            tools_log._tool_list_log(client, {"camera": bad})
        assert str(e.value) == (
            f"There is no camera {bad!r}. Blue Iris has: Front. "
            "Leave 'camera' out for every camera's entries, or use 'obj' for other names."
        )


@pytest.mark.parametrize("reply", [{"busy": 1}, "x", None])
def test_unusable_replies_are_errors(monkeypatch, reply):
    with pytest.raises(BiError, match="log returned an unexpected payload"):
        tools_log._tool_list_log(_client({"log": reply}), {})
    with pytest.raises(BiError, match="log returned an unexpected payload"):
        _explain(monkeypatch, header={"enabled": 1}, log=reply)
    with pytest.raises(BiError, match="camlist returned an unexpected payload"):
        tools_timeline._tool_get_timeline(_client({"camlist": reply, "timeline": {}}), {"camera": "a"})


def test_nothing_logged_is_an_empty_list(monkeypatch):
    """With nothing newer, Blue Iris answers log with no data at all."""
    bare = {"result": "success"}
    assert tools_log._tool_list_log(_client({"log": bare}), {}) == {"entries": [], "scanned": 0, "matched": 0}
    assert _explain(monkeypatch, header={}, log=bare)["log_cross_reference"]["observed_actions"] == []


def test_actionset_without_a_header_value_is_unknown(monkeypatch):
    parsed = {"Alerts\\OnTrigger\\0": {"type": 5, "enabled": 1}}
    monkeypatch.setattr(tools_actionset.reg_mod, "parse_reg", lambda *a, **k: (parsed, 0.0))
    out = tools_actionset._tool_get_actionset(None, {"camera": "a"})
    assert out["on_trigger"]["enabled"] is None


@pytest.mark.parametrize("tool", _LISTS)
def test_empty_search_is_refused(tool):
    for blank in ("", " "):
        with pytest.raises(BiBadRequest, match="'search' is empty"):
            tool(MagicMock(), {"camera": "a", "search": blank})


def test_raw_log_is_filtered():
    mine = {"obj": "Front", "level": 2, "msg": "Signal lost", "date": 1}
    client = _client({"log": [mine, {**mine, "obj": "b"}, {**mine, "level": 0}, {**mine, "msg": "x"}]})
    args = {"camera": "Front", "levels": [2], "match": "signal", "raw": True}
    assert tools_log._tool_list_log(client, args) == [mine]


def test_raw_action_set_keeps_to_the_hook(monkeypatch):
    parsed = {"Alerts\\OnTrigger": {}, "Alerts\\OnTrigger\\0": {}, "Alerts\\OnReset": {}, "Alerts\\1": {}}
    monkeypatch.setattr(tools_actionset.reg_mod, "parse_reg", lambda *a, **k: (parsed, 0.0))
    out = tools_actionset._tool_get_actionset(None, {"camera": "a", "hook": "on_reset", "raw": True})
    assert set(out["data"]) == {"Alerts\\OnReset", "Alerts\\1"}


# --- truncated lists --------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "noun"),
    [(tools_alerts._tool_list_alerts, "alerts"), (tools_clips._tool_list_clips, "clips")],
)
def test_cut_list_says_so(tool, noun):
    client = MagicMock()
    client.call.return_value = [{"path": f"@{i}", "date": 1_800_000_000 - i} for i in range(120)]
    out = tool(client, {"camera": "a"})
    assert len(out) == 51
    assert out[-1] == {
        "truncated": f"Showing the first 50 of 120 {noun} Blue Iris returned. "
        "Raise 'limit' or narrow the dates to see the rest."
    }
    assert len(tool(client, {"camera": "a", "limit": 120})) == 120
    assert len(tool(client, {"camera": "a", "limit": 5, "raw": True})) == 5


def test_cut_camera_list_says_so():
    client = MagicMock()
    client.call.return_value = [{"optionValue": f"c{i}"} for i in range(12)]
    out = tools_cameras._tool_list_cameras(client, {"limit": 5})
    assert out[5:] == [
        {
            "truncated": "Showing the first 5 of 12 cameras Blue Iris returned. "
            "Raise 'limit' to see the rest."
        }
    ]
    assert len(tools_cameras._tool_list_cameras(client, {})) == 12


def test_no_clips_is_an_empty_list():
    """With nothing to list, Blue Iris answers cliplist with no data at all."""
    client = MagicMock()
    client.call.return_value = {"result": "success"}
    assert tools_clips._tool_list_clips(client, {"camera": "a"}) == []
    client.call.return_value = {"result": "success", "odd": 1}
    assert tools_clips._tool_list_clips(client, {"camera": "a"}) == [{"raw": {"result": "success", "odd": 1}}]


# --- times ------------------------------------------------------------------


@pytest.mark.parametrize("value", ["2026-12-28T07:15:00", "2026-12-28", "2026-12-28 07:15"])
def test_time_without_a_zone_is_refused(value):
    """It was read as UTC without a word, so a local time found the wrong alert."""
    with pytest.raises(ValueError, match="no time zone"):
        parse_since(value)


@pytest.mark.parametrize(
    "value", ["20261228", 20261228, "-15", -15, "1798000000000", 1798000000000, True, float("nan")]
)
def test_number_that_is_not_epoch_seconds_is_refused(value):
    with pytest.raises(ValueError, match="epoch"):
        parse_since(value)


def test_good_times_still_work():
    assert parse_since("2026-12-28T07:15:00-05:00") == 1798460100
    assert parse_since("2026-12-28T12:15:00Z") == 1798460100
    assert parse_since(1798460100) == parse_since("1798460100") == parse_since(1798460100.9) == 1798460100
    assert parse_since(0) == 0  # "from the beginning"
    assert abs(parse_since("-15m") - (time.time() - 900)) < 2


# --- credentials in .reg exports ---------------------------------------------


class _Val:
    def __init__(self, name, value):
        self._n, self._v = name, value

    def name(self):
        return self._n

    def value(self):
        return self._v


class _Key:
    def __init__(self, name, values, subkeys=()):
        self._n, self._v, self._s = name, values, subkeys

    def name(self):
        return self._n

    def values(self):
        return [_Val(*v) for v in self._v.items()]

    def subkeys(self):
        return list(self._s)


_TAG = re.compile(r"\(hidden #[0-9a-f]{12}\)")


def _shown(short="", **vals):
    return reg._walk(_Key("K", vals), short=short)["K"]


def test_reg_credentials_are_hidden():
    """Broadcast and plate-reader keys sit in subkeys that a full read returns."""
    secrets = {"ippw": "Zm9v", "pushpw": "a", "FlashKey": "c", "alpr_token": "d", "web_headers": "X: S", "apikey": ["l"], "camera_password": b"hunter2", "args": "-u bob:hunter2"}
    plain = {"token": "000", "flashuser": "", "pushpw2": 3, "accel_key": 0}
    got = _shown(**secrets, **plain)
    assert [k for k in secrets if not _TAG.fullmatch(got[k])] == []
    assert {k: got[k] for k in plain} == plain
    # Empty stays empty: "not set" is worth knowing and gives nothing away.
    assert _shown(flashkey="", web_headers="") == {"flashkey": "", "web_headers": ""}


@pytest.mark.parametrize("proto", [{"web_proto1": 0}, {"web_proto1": 1}, {}, {"web_proto1": 9}])
@pytest.mark.parametrize(
    ("path", "host"),
    [
        ("host/admin", "host "),
        ("host:81/with/key/hunter2", "host:81 "),
        ("http://host/hunter2", "http://host "),
        ("[fe80::1]:81/hunter2", "[fe80::1]:81 "),
        ("bob:pa@hunter2@host/x", ""),
        ("bob:12/hunter2@host/x", ""),
        ("hunter2 &TYPE/x", ""),
        (["hunter2"], ""),
    ],
)
def test_web_address_shows_only_the_host(proto, path, host):
    got = _shown(web_path=path, web_params='{"key":"hunter2"}', **proto)
    assert re.fullmatch(re.escape(host) + _TAG.pattern, got["web_path"])
    assert _TAG.fullmatch(got["web_params"])


def test_web_query_has_its_own_tag():
    """So the audit can group by address and still see a different key."""
    a, b, c = (_shown(web_path=p)["web_path"].split(" (") for p in ("h/x?pw=1", "h/x?pw=2", "h/y?pw=1"))
    assert a[0] == b[0] == c[0] == "h"
    assert a[1] == b[1] != c[1]
    assert a[2] == c[2] != b[2]


@pytest.mark.parametrize("text", ["Basic lights on", "Bearer of news", "key lights", "Front token"])
def test_ordinary_text_is_left_alone(text):
    assert _shown(descript=text) == {"descript": text}


def test_mqtt_and_a_bare_host_stay_readable():
    mqtt = {"web_proto1": 2, "web_path": "ai/SecCam_3/motion", "web_params": '{"t":"&TYPE","memo":"&MEMO"}'}
    assert _shown(**mqtt) == mqtt
    assert _shown(web_proto1=0, web_path="host:81") == {"web_proto1": 0, "web_path": "host:81"}
    assert _shown(objects="person,car:80", uri="rtsp://10.0.0.9:554/live?channel=1") == {
        "objects": "person,car:80", "uri": "rtsp://10.0.0.9:554/live?channel=1",
    }  # fmt: skip


@pytest.mark.parametrize(
    "text",
    [
        "rtsp://bob:pa@hunter2@10.0.0.9/x", "x?pass=hunter2", "x key=hunter2", '{"key": "hunter2"}',
        '{"token":hunter2}', "Authorization: Bearer hunter2", "bot123:hunter2", "api/webhook/hunter2",
        "hooks.slack.com/services/T0/hunter2", '{"x-api-key": "hunter2"}', 'key="hunter2"',
        "token: hunter2", "X-Api-Key: hunter2", "Authorization: hunter2", "password=hun;hunter2",
        '{\\"key\\":\\"hunter2\\"}', "rtsp://u:a/hunter2@h",
    ],
)  # fmt: skip
def test_known_secrets_in_shown_text_are_masked(text):
    got = _shown(web_proto1=2, web_params=text)["web_params"]
    assert "hunter2" not in got and _TAG.search(got)


def test_hidden_tag_tells_equal_from_different(monkeypatch):
    def tag(value, short=""):
        return _shown(short, web_headers=value)["web_headers"]

    assert tag("a") == tag("a") != tag("b")
    assert tag("cam=Front", "Front") == tag("cam=Back", "Back")
    before = tag("a")
    monkeypatch.setattr(reg, "_TAG_KEY", b"another process")
    assert tag("a") != before


@pytest.mark.parametrize(
    ("field", "row"),
    [
        ("headers", lambda cam, s: {"web_path": "ha:8123/x", "web_headers": f"Bearer {s}"}),
        ("path", lambda cam, s: {"web_path": f"ha:8123/admin?camera={cam}&pw={s}"}),
        ("payload", lambda cam, s: {"web_path": "ha:8123/x", "web_params": f"cam={cam} token={s}"}),
    ],
)
def test_audit_sees_a_different_secret(monkeypatch, field, row):
    secrets = {"A": "NEW", "B": "NEW", "C": "NEW", "D": "OLD"}

    def parse(cam, key_path=None):
        vals = {"type": 3, "enabled": 1, "web_proto1": 0, **row(cam, secrets[cam])}
        return reg._walk(_Key("0", vals), prefix="Alerts\\OnTrigger\\0", short=cam), 0.0

    monkeypatch.setattr(tools_audit_actions.reg_mod, "parse_reg", parse)
    out = tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": list(secrets)})
    assert "OLD" not in str(out) and "NEW" not in str(out)
    (cohort,) = out["cohorts"]
    assert [o["field"] for o in cohort["outliers"]] == [field]
    secrets["D"] = "NEW"
    (cohort,) = tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": list(secrets)})["cohorts"]
    assert cohort["outliers"] == []


# --- bi_audit_actions with nothing to audit ----------------------------------


@pytest.mark.parametrize("make", [True, False])
def test_audit_with_no_exports_is_an_error(tmp_path, monkeypatch, make):
    """A wrong folder came back as a clean audit: no cohorts, no findings."""
    d = tmp_path / "cam settings"
    if make:
        d.mkdir()
    monkeypatch.setenv("BI_MCP_REG_DIR", str(d))
    with pytest.raises(BiNotFound) as e:
        tools_audit_actions._tool_audit_actions(MagicMock(), {})
    assert str(e.value) == (
        f"No .reg exports found in {d}, so nothing was audited. Export the cameras "
        "there, or set BI_MCP_REG_DIR to the folder that holds them."
    )


def test_audit_keeps_different_web_actions_apart(monkeypatch):
    def parse(cam, key_path=None):
        out = {}
        for i, path in enumerate(("siren", "lights")):
            timeout = 60 if (cam, path) == ("C", "lights") else 5
            vals = {"type": 3, "enabled": 1, "web_proto1": 0, "web_path": f"ha:8123/api/{path}", "web_timeout": timeout}
            out.update(reg._walk(_Key("0", vals), prefix=f"Alerts\\OnTrigger\\{i}", short=cam))
        return out, 0.0

    monkeypatch.setattr(tools_audit_actions.reg_mod, "parse_reg", parse)
    cohorts = tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": ["A", "B", "C"]})["cohorts"]
    assert sorted([o["field"] for o in c["outliers"]] for c in cohorts) == [[], ["timeout_s"]]


@pytest.mark.parametrize("raw", [True, False])
def test_audit_that_could_read_nothing_is_an_error(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("BI_MCP_REG_DIR", str(tmp_path))
    with pytest.raises(BiNotFound, match="None of the exports could be read.*typo: BiNotFound"):
        tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": ["typo"], "raw": raw})


def test_empty_key_path_is_refused():
    with pytest.raises(BiBadRequest, match="'key_path' is empty"):
        tools_reg._tool_get_reg(None, {"camera": "a", "key_path": ""})


def test_log_filter_that_matched_nothing_shows_what_is_there():
    client = _client({"log": [{"obj": "App", "level": 0, "msg": "x", "date": 1}, {"obj": "DB", "level": 2, "date": 1}]})
    for args in ({"obj": "app"}, {"levels": [7]}):
        out = tools_log._tool_list_log(client, args)
        assert out["matched"] == 0
        assert out["present"] == {"obj": ["App", "DB"], "levels": [0, 2]}
    assert "present" not in tools_log._tool_list_log(client, {"obj": "App"})


def test_audit_of_an_empty_list_is_an_error():
    with pytest.raises(BiBadRequest, match="'cameras' is empty"):
        tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": []})


# --- bi_explain_alert_chain ---------------------------------------------------


def _explain(monkeypatch, *, header, log, page=None, row=None, **args):
    ts = int(time.time()) - 1800
    client = MagicMock()
    client.call.return_value = {
        "camera": "a", "path": "@1.bvr", "date": ts, "memo": "person:80%", "alertmsec": 5,
    }  # fmt: skip
    client.admin_call.return_value = (
        [{**e, "date": ts + e["date"]} for e in log] if isinstance(log, list) else log
    )
    parsed = {"Alerts\\OnTrigger\\0": row or {"type": 5, "enabled": 1}}
    if header is not None:
        parsed["Alerts\\OnTrigger"] = header
    if page is not None:
        parsed["Alerts\\1"] = page
    monkeypatch.setattr(tools_explain_alert.reg_mod, "parse_reg", lambda *a, **k: (parsed, 0.0))
    return tools_explain_alert._tool_explain_alert_chain(client, {"camera": "a", "path": "@1.bvr", **args})


_MQTT = "MQTT: Publish OK to x"


def test_action_summed_into_a_later_log_line_is_reported(monkeypatch):
    """Blue Iris folds repeats into one line dated by the last one, so an action
    that ran at the alert can carry a later date. It was dropped."""
    out = _explain(
        monkeypatch,
        header={"enabled": 1},
        log=[
            {"date": 900, "count": "7", "obj": "a", "level": 0, "msg": _MQTT},
            {"date": 901, "count": "1", "obj": "a", "level": 0, "msg": _MQTT},
            {"date": 902, "obj": "a", "level": 0, "msg": _MQTT},
            {"date": 903, "count": "4", "obj": "b", "level": 0, "msg": _MQTT},
        ],
    )["log_cross_reference"]
    assert out["observed_actions"] == []
    later = out["repeated_lines_dated_later"]
    assert [(e["epoch_offset_from_alert_sec"], e["count"], e["msg"]) for e in later] == [(900, 7, _MQTT)]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ({"date": 60}, True),
        ({"date": 901, "count": "9"}, None),
        ({"date": 901, "count": "1"}, False),
        ({"date": 901, "count": "9", "obj": "b"}, False),
    ],
)
def test_retrigger_summed_into_a_later_line_is_unknown(monkeypatch, line, expected):
    log = [{"obj": "a", "level": 3, "msg": "Retriggered: Motion_A", **line}]
    out = _explain(monkeypatch, header={"enabled": 1}, log=log)["log_cross_reference"]
    assert out["retrigger_in_window"] is expected


def test_raw_explanation_keeps_the_later_lines(monkeypatch):
    log = [
        {"date": 2, "obj": "a", "msg": "now"},
        {"date": 900, "count": "7", "obj": "a", "msg": _MQTT},
        {"date": 900, "count": "7", "obj": "b", "msg": _MQTT},
    ]
    out = _explain(monkeypatch, header={"enabled": 1}, log=log, raw=True)
    assert [e["msg"] for e in out["log_raw_window"]] == ["now"]
    assert [(e["obj"], e["msg"]) for e in out["log_raw_repeated_later"]] == [("a", _MQTT)]


def test_action_inside_the_window_is_still_observed(monkeypatch):
    out = _explain(
        monkeypatch,
        header={"enabled": 1},
        log=[{"date": 2, "count": "7", "obj": "a", "level": 0, "msg": _MQTT}],
    )["log_cross_reference"]
    assert [e["msg"] for e in out["observed_actions"]] == [_MQTT]
    assert out["repeated_lines_dated_later"] == []


@pytest.mark.parametrize(
    ("header", "enabled"), [({"enabled": 0}, False), ({"enabled": 1}, True), ({}, None), (None, None)]
)
def test_action_set_switched_off_is_shown(monkeypatch, header, enabled):
    meta = _explain(monkeypatch, header=header, log=[])["actionset_meta"]
    assert meta["enabled"] is enabled


# --- permission granted after login ------------------------------------------


def test_permission_errors_say_to_restart():
    """The login is cached, so granting the permission changes nothing until then."""
    assert BiAdminRequired("x").hint.endswith(
        "Then restart the MCP server: it reads permissions only when it logs in."
    )
    client = MagicMock()
    client._explicit_admin = None
    client.read.login_data = {"clipcreate": False, "user": "u"}
    with pytest.raises(BiBadRequest) as e:
        tools_mutations._pick_clipcreate_client(client)
    assert str(e.value).endswith(
        "check 'Create clips' → OK. Then restart the MCP server: it reads "
        "permissions only when it logs in."
    )


# --- docs ---------------------------------------------------------------------


def test_every_control_tool_is_named_where_the_flag_is_explained(every_tool):
    tools = {n for n, a in every_tool.TOOL_ANNOTATIONS.items() if not a.get("readOnlyHint")}
    assert len(tools) == 6
    for text in ((ROOT / ".env.example").read_text(encoding="utf-8"), BiMutationsDisabled("x").hint):
        assert {t for t in tools if t not in text} == set()


def test_env_example_names_only_settings_the_code_reads():
    src = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.py"))
    names = set(re.findall(r"\bBI_[A-Z_]+\b", (ROOT / ".env.example").read_text(encoding="utf-8")))
    assert {n for n in names if n not in src} == set()


def test_uvx_commands_name_the_package():
    """`uvx X` installs the PyPI package X. Ours is bi-mcp, not bi-mcp-server."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert [c for c in re.findall(r"\buvx .*", readme) if not c.startswith("uvx --from ")] == []


# --- smoke script ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ({"ok": True, "op": "audio"}, 0),  # a clean write carries no `verified`
        ({"ok": True, "verified": False}, 1),
        ({"ok": False, "verified": True}, 1),
        ({}, 1),
    ],
)
def test_concurrent_smoke_script_checks_the_verdict(monkeypatch, reply, code):
    path = ROOT / "scripts" / "smoke_concurrent_set_camera.py"
    if not path.exists():
        pytest.skip("scripts/ is not in the sdist")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr("bi_mcp.logging_setup.setup_logging", lambda *a, **k: None)
    spec = importlib.util.spec_from_file_location("smoke_concurrent", path)
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    client = MagicMock()
    client.admin_call.return_value = {"audio": True, "output": False}
    monkeypatch.setattr(smoke, "from_env", lambda: client)
    monkeypatch.setitem(smoke.TOOLS, "bi_set_camera", lambda c, a: dict(reply))
    assert smoke.main() == code


@pytest.mark.parametrize(
    ("asked", "replied", "expected"),
    [
        ("@13.bvr", "@12.bvr", ("@13.bvr", "@12.bvr")),
        ("@14", "@14.jpg", ("@14.jpg", None)),
        ("@12.bvr", "@12.bvr", ("@12.bvr", None)),
    ],
)
def test_clip_info_carries_the_alerts_own_path(asked, replied, expected):
    """Blue Iris answers a recorded alert's path with the parent recording's; it was
    shown as the alert's, so a later bi_update_record would have changed the recording."""
    client = MagicMock()
    client.call.return_value = {"camera": "a", "path": replied}
    out = tools_alerts._tool_get_clip_info(client, {"path": asked})
    assert (out["path"], out.get("clip")) == expected


def test_explain_alert_chain_reports_the_path_it_was_given(monkeypatch):
    out = _explain(monkeypatch, header={"enabled": 1}, log=[], path="@2.bvr")
    assert (out["alert"]["path"], out["alert"]["clip"]) == ("@2.bvr", "@1.bvr")


def test_explain_says_the_alert_has_no_trigger_source(monkeypatch):
    """Callers were told to compare rows with an alert field that isn't there."""
    out = _explain(monkeypatch, header={"enabled": 1}, log=[])
    says = "The alert does not record its trigger source"
    assert "trigger_source" not in out["alert"]
    assert says in out["guidance"] and says in out["rows"][0]["verdict_note"]


@pytest.mark.parametrize(
    ("mode", "ms", "log"),
    [
        (1, 60000, []),
        (4, 2000, [{"date": 100, "obj": "a", "level": 3, "msg": "Retriggered: Motion_A"}]),
        (2, 2000, [{"date": 100, "obj": "a", "level": 3, "msg": "Triggered: Motion_A"}]),
    ],
)
def test_wait_row_shows_its_settings_and_no_outcome(monkeypatch, mode, ms, log):
    """An empty log gave "queues_empty met", and a retrigger 100 s after the alert
    "released" a 2 s wait. Nothing Blue Iris records shows what a wait did."""
    wait = {"type": 13, "enabled": 1, "mode": mode, "breaktime": ms, "crossing": "A-B", "reqtrigger": 1, "cancelq": 1}
    row = _explain(monkeypatch, header={"enabled": 1}, log=log, row=wait)["rows"][0]
    assert row["verdict"] is None
    assert "whether the rows after it ran is unknown" in row["verdict_note"]
    assert row["wait"] == {
        "wait_conditions": [{1: "queues_empty", 2: "no_longer_triggered", 4: "retriggered"}[mode]],
        "mode_raw": mode,
        "max_wait_ms": ms,
        "cancel_previous_actions": True,
        "cancel_rest_if_no_longer_triggered": True,
        "continue_only_if_zone_crossing": "A-B",
    }


_COPIES_B = "its Alerts page copies b's: b's action set may be used instead, so check both"
_OFF = "its on_trigger set is switched off"


@pytest.mark.parametrize(
    ("page", "enabled", "says"),
    [
        ({"sync": 1, "camsync": "b"}, 1, [_COPIES_B]),
        ({"sync": 0, "camsync": "b"}, 0, [_OFF]),
        ({"sync": 1, "camsync": "b"}, 0, [_COPIES_B, _OFF]),
        ({"sync": 0, "camsync": "b"}, 1, None),
    ],
)
def test_every_action_tool_says_when_the_rows_may_not_run(monkeypatch, page, enabled, says):
    """Rows of a copied Alerts page or a switched-off set were listed like any other."""
    parsed = {
        "Alerts\\1": page,
        "Alerts\\OnTrigger": {"enabled": enabled},
        "Alerts\\OnTrigger\\0": {"type": 5, "enabled": 1},
    }
    for t in (tools_actionset, tools_audit_actions):
        monkeypatch.setattr(t.reg_mod, "parse_reg", lambda *a, **k: (parsed, 0.0))
    got = tools_actionset._tool_get_actionset(MagicMock(), {"camera": "a"})
    assert got["meta"].get("rows_may_not_run") == says
    audit = tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": ["a"]})
    assert audit["meta"]["rows_may_not_run"] == ({"a": says} if says else {})
    explained = _explain(monkeypatch, header={"enabled": enabled}, log=[], page=page)
    assert explained["actionset_meta"].get("rows_may_not_run") == says


@pytest.mark.parametrize("data", [{"session": "NEW"}, {"code": 5, "session": "NEW"}, "bad TOK", {"reason": "bad TOK"}])
def test_failure_reason_has_no_session_token(data):
    from bi_mcp.client import _fail_reason

    said = _fail_reason({"data": data}, "TOK")
    assert "TOK" not in said and "NEW" not in said and said


def test_login_refusal_has_no_session_token(monkeypatch):
    from bi_mcp.client import BiClient
    from bi_mcp.errors import BiAuthFailed

    replies = iter([
        {"result": "fail", "session": "TOK"},
        {"result": "fail", "data": {"reason": "bad session TOK"}},
    ])  # fmt: skip
    c = BiClient(host="h", port=1, user="u", password="p")
    monkeypatch.setattr(c, "_post", lambda body: next(replies))
    with pytest.raises(BiAuthFailed) as e:
        c.ensure_login()
    assert str(e.value) == "Blue Iris rejected login: bad session (hidden)"


def test_raw_explanation_marks_a_copied_alerts_page(monkeypatch):
    out = _explain(monkeypatch, header={"enabled": 1}, log=[], page={"sync": 1, "camsync": "b"}, raw=True)
    assert out["synced_with"]["Alerts\\OnTrigger\\0"].startswith("b ")


def test_alert_image_of_a_group_is_refused():
    """A group's newest alert came back labelled with the group's name."""
    client = MagicMock()
    client.call.return_value = [{"camera": "CamB", "path": "@1.bvr", "date": 5}]
    with pytest.raises(BiBadRequest) as e:
        tools_alert_image._tool_get_alert_image(client, {"camera": "Outdoor"})
    assert str(e.value) == (
        "'Outdoor' is a group: its latest alert is from 'CamB'. Pass one camera's short name."
    )
    client.get_bytes.assert_not_called()


@pytest.mark.parametrize(
    ("trigger", "expected"),
    [
        (None, True),
        ({"date": 20}, None),
        ({"date": 60}, True),
        ({"date": 60, "count": "3"}, None),
        ({"date": 900, "count": "3"}, None),
        ({"date": 900}, True),
        ({"date": 900, "count": "3", "obj": "b"}, True),
    ],
)
def test_retrigger_of_a_later_trigger_is_not_this_alerts(monkeypatch, trigger, expected):
    """A trigger before the retrigger, also one summed into a later line, may own it."""
    log = [{"date": 40, "obj": "a", "level": 3, "msg": "Retriggered: Motion_A"}]
    if trigger:
        log.append({"obj": "a", "level": 3, "msg": "Triggered: Motion_A", **trigger})
    out = _explain(monkeypatch, header={"enabled": 1}, log=log)["log_cross_reference"]
    assert out["retrigger_in_window"] is expected


def test_failed_call_hides_the_session_it_sent(monkeypatch):
    from bi_mcp.client import BiClient

    c = BiClient(host="h", port=1, user="u", password="p")
    c.session = "TOK"
    monkeypatch.setattr(c, "_post", lambda body: {"result": "fail", "data": {"reason": "bad camera TOK"}})
    with pytest.raises(BiError) as e:
        c.call("x")
    assert str(e.value) == "Blue Iris cmd=x failed: bad camera (hidden)"


def test_failed_retry_hides_the_new_session(monkeypatch):
    from bi_mcp.client import BiClient
    from bi_mcp.errors import BiAuthFailed

    c = BiClient(host="h", port=1, user="u", password="p")
    c.session = "OLD"
    monkeypatch.setattr(c, "_relogin", lambda stale: "TOK")
    monkeypatch.setattr(
        c, "_post", lambda body: {"result": "fail", "data": {"reason": f"unauthorized {body['session']}"}}
    )
    with pytest.raises(BiAuthFailed) as e:
        c.call("status")
    assert str(e.value) == "Blue Iris cmd=status failed after re-login: unauthorized (hidden)"


@pytest.mark.parametrize("session", [123, "123"])
def test_rejected_login_with_a_numeric_session_still_starts_the_cooldown(monkeypatch, session):
    """Hiding the token crashed on a number, so the next call sent the login again."""
    from bi_mcp.client import BiClient
    from bi_mcp.errors import BiAuthFailed

    sent = []

    def post(body):
        sent.append(body)
        if "response" not in body:
            return {"result": "fail", "session": session}
        return {"result": "fail", "data": {"reason": "rejected 123"}}

    c = BiClient(host="h", port=1, user="u", password="p")
    monkeypatch.setattr(c, "_post", post)
    for _ in range(2):
        with pytest.raises(BiAuthFailed, match=r"rejected \(hidden\)"):
            c.ensure_login()
    assert sum("response" in b for b in sent) == 1


def test_failure_reason_hides_a_numeric_session():
    from bi_mcp.client import _fail_reason

    assert _fail_reason({"data": {"reason": "bad 123"}}, 123) == "bad (hidden)"
