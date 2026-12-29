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

from bi_mcp import cli, reg
from bi_mcp.errors import BiAdminRequired, BiBadRequest, BiMutationsDisabled, BiNotFound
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
    client = MagicMock()
    client.call.return_value = []
    with pytest.raises(BiBadRequest, match="after enddate"):
        tool(client, {"camera": "a", "startdate": "-1h", "enddate": "-2h"})
    with pytest.raises(BiBadRequest, match="in the future"):
        tool(client, {"camera": "a", "startdate": int(time.time()) + 86400})
    client.call.assert_not_called()
    tool(client, {"camera": "a", "startdate": int(time.time()) + 5})  # clocks differ


def test_log_since_in_the_future_is_refused():
    with pytest.raises(BiBadRequest, match="in the future"):
        tools_log._tool_list_log(MagicMock(), {"since": int(time.time()) + 86400})


@pytest.mark.parametrize("value", ["1926-12-28T12:00:00Z", "-99999d"])
def test_every_kind_of_time_is_range_checked(value):
    with pytest.raises(ValueError, match="epoch"):
        parse_since(value)


@pytest.mark.parametrize("arg", ["camera", "obj", "match", "regex"])
def test_empty_log_filter_is_refused(arg):
    with pytest.raises(BiBadRequest, match=f"'{arg}' is empty"):
        tools_log._tool_list_log(MagicMock(), {arg: ""})


@pytest.mark.parametrize("tool", _LISTS)
def test_empty_search_is_refused(tool):
    with pytest.raises(BiBadRequest, match="'search' is empty"):
        tool(MagicMock(), {"camera": "a", "search": ""})


def test_raw_log_is_filtered():
    client = MagicMock()
    mine = {"obj": "a", "level": 2, "msg": "Signal lost", "date": 1}
    client.admin_call.return_value = [mine, {**mine, "obj": "b"}, {**mine, "level": 0}, {**mine, "msg": "x"}]
    args = {"camera": "a", "levels": [2], "match": "signal", "raw": True}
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


def test_reg_credentials_are_redacted():
    """Broadcast and plate-reader keys sit in subkeys that a full read returns."""
    secrets = {"ippw": "Zm9v", "pushpw": "a", "flashpw": "b", "flashkey": "c", "alpr_token": "d"}
    plain = {"token": "000", "flashuser": "", "pushpw2": 3, "accel_key": 0}
    got = reg._walk(_Key("WebCam", {**secrets, **plain}))["WebCam"]
    assert {k: got[k] for k in secrets} == dict.fromkeys(secrets, reg.REDACTED)
    assert {k: got[k] for k in plain} == plain
    assert "raw=true" in reg.REDACTED
    # Empty stays empty: "not set" is worth knowing and gives nothing away.
    assert reg._walk(_Key("WebCam", {"flashkey": ""})) == {"WebCam": {"flashkey": ""}}


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("api.telegram.org/bot123456:AAE-x_9/sendMessage?chat_id=5", "api.telegram.org/bot***/sendMessage?chat_id=5"),
        ("http://bob:hunter2@10.0.0.9/x", "http://***@10.0.0.9/x"),
        ("ntfy/x?auth=abc&q=1", "ntfy/x?auth=***&q=1"),
        ("api/x?access_token=abc&apikey=d&q=1", "api/x?access_token=***&apikey=***&q=1"),
        ('{"token": "abc", "user":"u", "message":"&NAME"}', '{"token": "***", "user":"u", "message":"&NAME"}'),
        ("token=abc", "token=***"),
        ("hooks.slack.com/services/T0/B0/xyz", "hooks.slack.com/services/***"),
        ("discord.com/api/webhooks/12/tok", "discord.com/api/webhooks/***"),
        ("ha:8123/api/webhook/motion-abc?x=1", "ha:8123/api/webhook/***?x=1"),
        ("ai/SecCam_3/motion", "ai/SecCam_3/motion"),
        ("person,car:80", "person,car:80"),
        ('{"trigger":"&TYPE","memo":"&MEMO"}', '{"trigger":"&TYPE","memo":"&MEMO"}'),
        ("rtsp://10.0.0.9:554/live?channel=1", "rtsp://10.0.0.9:554/live?channel=1"),
    ],
)
def test_secrets_inside_text_are_masked(value, shown):
    assert reg._walk(_Key("K", {"web_path": value})) == {"K": {"web_path": shown}}


def test_web_headers_are_hidden():
    assert reg._walk(_Key("K", {"web_headers": "Authorization: Bearer S"})) == {"K": {"web_headers": reg.REDACTED}}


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


def test_audit_of_an_empty_list_is_an_error():
    with pytest.raises(BiBadRequest, match="'cameras' is empty"):
        tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": []})


# --- bi_explain_alert_chain ---------------------------------------------------


def _explain(monkeypatch, *, header, log, **args):
    ts = int(time.time()) - 1800
    client = MagicMock()
    client.call.return_value = {
        "camera": "a", "path": "@1.bvr", "date": ts, "memo": "person:80%", "alertmsec": 5,
    }  # fmt: skip
    client.admin_call.return_value = [{**e, "date": ts + e["date"]} for e in log]
    parsed = {"Alerts\\OnTrigger\\0": {"type": 5, "enabled": 1}}
    if header is not None:
        parsed["Alerts\\OnTrigger"] = header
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
