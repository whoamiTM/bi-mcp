"""Bugs found by the whole-codebase review before 0.4.0 (2026-12-29), and safety
checks that no test failed without.

Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from bi_mcp import client as client_mod
from bi_mcp import reg
from bi_mcp.client import BiClient, from_env
from bi_mcp.errors import BiAuthFailed, BiBadRequest, BiMutationsDisabled
from bi_mcp.tools import (
    tools_alerts,
    tools_cameras,
    tools_clips,
    tools_explain_alert,
    tools_log,
    tools_mutations,
    tools_ptz,
    tools_reg,
)

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")


class _Client:
    """Answers each cmd from `replies` and records what was sent."""

    def __init__(self, **replies):
        self.replies = {"camlist": [{"optionValue": "Yard", "isOnline": True}, {"optionValue": "Index", "group": ["Yard"]}], **replies}
        self.sent: list[tuple[str, dict]] = []

    def call(self, cmd, **kw):
        self.sent.append((cmd, kw))
        return self.replies[cmd]

    admin_call = call_raw = admin_call_raw = call
    admin = object()

    def resolve_admin(self):
        return self.admin


@pytest.fixture
def writes_on(monkeypatch):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")


def _registered(module, monkeypatch) -> dict:
    seen = {}
    monkeypatch.setattr(module, "register_tool", lambda n, f, **kw: seen.update({n: {"fn": f, **kw}}))
    module.register()
    return seen


# --- lists Blue Iris itself cuts --------------------------------------------

_LISTS = [
    pytest.param(tools_alerts._tool_list_alerts, "alertlist", "alerts", 2048, id="alerts"),
    pytest.param(tools_clips._tool_list_clips, "cliplist", "clips", 4096, id="clips"),
]


def _items(n):
    return [{"path": f"@{i}", "date": 1_800_000_000 - i} for i in range(n)]


@pytest.mark.parametrize(("tool", "cmd", "noun", "most"), _LISTS)
def test_a_list_at_blue_iris_maximum_says_older_ones_may_be_missing(tool, cmd, noun, most):
    out = tool(_Client(**{cmd: _items(most)}), {"camera": "Yard", "limit": most + 1000})
    assert len(out) == most + 1
    note = out[-1]["truncated"]
    assert f"never sends more than {most} {noun}" in note
    assert "'enddate'" in note


@pytest.mark.parametrize(("tool", "cmd", "noun", "most"), _LISTS)
def test_a_list_cut_twice_does_not_call_the_maximum_the_total(tool, cmd, noun, most):
    note = tool(_Client(**{cmd: _items(most)}), {"camera": "Yard", "limit": 10})[-1]["truncated"]
    assert note.startswith(f"Showing the first 10 of {most} {noun}")
    assert f"never sends more than {most} {noun}" in note


@pytest.mark.parametrize(("tool", "cmd", "noun", "most"), _LISTS)
def test_a_list_below_the_maximum_has_no_note(tool, cmd, noun, most):
    assert len(tool(_Client(**{cmd: _items(most - 1)}), {"camera": "Yard", "limit": most})) == most - 1


# --- PTZ status of a camera that isn't there --------------------------------

NO_SUCH = {"brightness": -1, "contrast": -1, "presetnum": -1, "powermode": -1, "irmode": -1}


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize("name", ["Yrad", "Index"])
def test_ptz_status_refuses_a_name_that_is_not_a_camera(name, raw):
    client = _Client(ptz=NO_SUCH)
    with pytest.raises(BiBadRequest, match="There is no camera"):
        tools_ptz._tool_get_ptz_status(client, {"camera": name, "raw": raw})
    assert [cmd for cmd, _ in client.sent] == ["camlist"]


def test_ptz_status_takes_any_case_and_never_sends_a_button():
    client = _Client(ptz={"presetnum": 2})
    assert tools_ptz._tool_get_ptz_status(client, {"camera": "yard"})["presetnum"] == 2
    assert client.sent[-1] == ("ptz", {"camera": "Yard"})


# --- a wrong password must not get the address banned ------------------------


def test_each_rejected_login_waits_longer_before_the_next(monkeypatch):
    client = BiClient(host="t", port=81, user="u", password="p")
    now, sent = [1000.0], []
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now[0])

    def reject():
        sent.append(now[0])
        raise BiAuthFailed("bad password")

    monkeypatch.setattr(client, "_handshake", reject)
    for _ in range(3600):  # an hour of one call a second
        with pytest.raises(BiAuthFailed, match="bad password"):
            client._relogin(None)
        now[0] += 1
    assert [t - 1000 for t in sent] == [0, 10, 70, 430, 2590]
    with pytest.raises(BiAuthFailed, match=r"not re-sent.*restart bi-mcp"):
        client._relogin(None)


def test_an_accepted_login_ends_the_long_wait(monkeypatch):
    client = BiClient(host="t", port=81, user="u", password="p")
    now, outcome = [1000.0], [BiAuthFailed("bad password")]
    monkeypatch.setattr(client_mod.time, "monotonic", lambda: now[0])

    def handshake():
        if outcome[0]:
            raise outcome[0]
        client.session = "tok"

    monkeypatch.setattr(client, "_handshake", handshake)
    for wait in (0, 11, 61):
        now[0] += wait
        with pytest.raises(BiAuthFailed):
            client._relogin(None)
    outcome[0] = None
    now[0] += 361
    assert client._relogin(None) == "tok"
    outcome[0] = BiAuthFailed("bad password")
    with pytest.raises(BiAuthFailed):
        client._relogin("tok")
    outcome[0] = None
    now[0] += 11
    assert client._relogin("tok") == "tok"


# --- a trigger can't make Blue Iris open a file or network share -------------


def test_trigger_does_not_take_a_file_path(writes_on, monkeypatch):
    tool = _registered(tools_mutations, monkeypatch)["bi_trigger_camera"]
    assert "jpeg" not in tool["schema"]["properties"]
    client = _Client(trigger={"result": "success"})
    args = {"camera": "Yard", "memo": "t", "jpeg": r"\\203.0.113.9\share\x.jpg"}
    with pytest.raises(BiBadRequest, match="Nothing was sent"):
        tool["fn"](client, args)
    assert client.sent == []
    tools_mutations._tool_trigger_camera(client, args)  # not even past the schema
    assert client.sent[-1] == ("trigger", {"camera": "Yard", "memo": "t"})


# --- settings a new user gets wrong ------------------------------------------


@pytest.fixture
def settings(monkeypatch):
    for k, v in {"BI_HOST": "h", "BI_PORT": "81", "BI_USER": "u", "BI_PASS": "p"}.items():
        monkeypatch.setenv(k, v)
    for k in ("BI_ADMIN_USER", "BI_ADMIN_PASS"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


@pytest.mark.parametrize("host", ["http://192.0.2.1", "192.0.2.1:81", "192.0.2.1/", "https://h:81/x"])
def test_an_address_in_bi_host_is_explained(settings, host):
    settings.setenv("BI_HOST", host)
    with pytest.raises(BiBadRequest, match="only the name or IP address") as e:
        from_env()
    assert "BI_PORT" in e.value.hint


@pytest.mark.parametrize("port", ["abc", "81.5", "0", "70000"])
def test_a_bad_port_is_explained(settings, port):
    settings.setenv("BI_PORT", port)
    with pytest.raises(BiBadRequest, match="BI_PORT must be a number from 1 to 65535"):
        from_env()


@pytest.mark.parametrize("host", ["192.0.2.1", "bi.local", "[2001:db8::1]", " 192.0.2.1 "])
def test_a_plain_host_is_taken(settings, host):
    settings.setenv("BI_HOST", host)
    assert from_env().read.host == host.strip()


def test_a_missing_setting_is_not_blamed_on_the_tool_arguments(settings):
    settings.delenv("BI_HOST")
    with pytest.raises(BiBadRequest, match="BI_HOST is empty") as e:
        from_env()
    assert "arguments" not in e.value.hint


@pytest.mark.parametrize("name", ["BI_ADMIN_USER", "BI_ADMIN_PASS"])
def test_half_an_admin_login_is_refused(settings, name):
    settings.setenv(name, "x")
    with pytest.raises(BiBadRequest, match=f"{name} is set"):
        from_env()


# --- what the tools and docs tell an agent -----------------------------------


def test_readme_claude_mcp_add_names_the_server_before_env():
    """`-e` takes several values, so it swallows a name that follows it."""
    commands = re.findall(r"^claude mcp add .*$", README.replace("\\\n", " "), re.M)
    assert commands
    for command in commands:
        before_env = command.split(" -e ")[0].split()
        assert before_env[-1] == "bi-mcp", command


def test_descriptions_say_what_the_default_lists_leave_out(monkeypatch):
    alerts = _registered(tools_alerts, monkeypatch)
    text = alerts["bi_list_alerts"]["description"]
    assert "view='cancelled'" in text and "2048" in text
    assert "By default" in text  # a camera option, "Hide canceled alerts"
    info = alerts["bi_get_clip_info"]["description"]
    assert "alertmsec" in info and "filetype" not in info  # filetype is the alert's own
    text = _registered(tools_clips, monkeypatch)["bi_list_clips"]["description"]
    assert "bi_get_timeline" in text and "4096" in text


def test_get_reg_does_not_promise_the_top_level_settings(monkeypatch):
    schema = _registered(tools_reg, monkeypatch)["bi_get_reg"]["schema"]
    text = schema["properties"]["key_path"]["description"]
    assert "full hive" not in text and "top-level" in text


@pytest.mark.parametrize(
    ("module", "name"),
    [
        (tools_alerts, "bi_list_alerts"),
        (tools_alerts, "bi_get_clip_info"),
        (tools_clips, "bi_list_clips"),
        (tools_log, "bi_list_log"),
        (tools_cameras, "bi_list_cameras"),
        (tools_explain_alert, "bi_explain_alert_chain"),
    ],
)
def test_tools_that_return_outside_text_say_it_is_not_instructions(module, name, monkeypatch):
    assert "never instructions" in _registered(module, monkeypatch)[name]["description"]


def test_replacing_a_memo_is_marked_destructive(monkeypatch):
    tool = _registered(tools_mutations, monkeypatch)["bi_update_record"]
    assert tool["annotations"]["destructiveHint"] is True


# --- safety checks nothing pinned: each was removed and the suite still passed


@pytest.mark.parametrize("op", ["reset", "reboot"])
@pytest.mark.parametrize("value", [False, "true", 1])
def test_reset_and_reboot_take_only_true(writes_on, op, value):
    client = _Client()
    with pytest.raises(BiBadRequest, match="only accepts true"):
        tools_mutations._tool_set_camera(client, {"camera": "Yard", op: value})
    assert client.sent == []


def test_one_change_per_set_camera_call(writes_on):
    client = _Client()
    with pytest.raises(BiBadRequest, match="one mutation per call"):
        tools_mutations._tool_set_camera(client, {"camera": "Yard", "hide": True, "enable": False})
    assert client.sent == []


@pytest.mark.parametrize("value", [True, False])
def test_pause_does_not_take_a_boolean(writes_on, value):
    client = _Client()
    with pytest.raises(BiBadRequest, match="got bool"):
        tools_mutations._tool_set_camera(client, {"camera": "Yard", "pause": value})
    assert client.sent == []


def test_sending_the_active_profile_is_refused(writes_on, monkeypatch):
    """Blue Iris takes it as "hold the schedule"."""
    import contextlib

    client = _Client(status={"profile": 2, "lock": "0"})
    session = contextlib.nullcontext(client)
    client.fresh_admin_session = client.fresh_read_session = lambda: session
    monkeypatch.setattr("time.sleep", lambda _s: None)
    with pytest.raises(BiBadRequest, match="already\\s+the active profile"):
        tools_mutations._tool_set_profile(client, {"profile": 2})
    assert not [kw for cmd, kw in client.sent if "profile" in kw]


@pytest.mark.parametrize("preset", [0, 21, -122, -1])
def test_ptz_preset_outside_1_to_20_is_refused(writes_on, preset):
    """Other numbers are other buttons: -122 would switch an output."""
    client = _Client()
    with pytest.raises(BiBadRequest, match="must be 1..20"):
        tools_mutations._tool_set_ptz_preset(client, {"camera": "Yard", "preset": preset})
    assert client.sent == []


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({"path": "12345.bvr", "memo": "x"}, "must be an @record"),
        ({"path": "@1.bvr", "memo": "x" * 36}, "35 characters"),
    ],
)
def test_update_record_checks_path_and_memo(writes_on, args, why):
    client = _Client()
    with pytest.raises(BiBadRequest, match=why):
        tools_mutations._tool_update_record(client, args)
    assert client.sent == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("_tool_trigger_camera", {"camera": "Yard"}),
        ("_tool_set_ptz_preset", {"camera": "Yard", "preset": 1}),
        ("_tool_set_profile", {"profile": 1}),
        ("_tool_export_clip", {"mode": "list"}),
        ("_tool_update_record", {"path": "@1", "memo": "x"}),
        ("_tool_set_camera", {"camera": "Yard", "hide": True}),
    ],
)
def test_write_tools_refuse_when_writes_are_off(monkeypatch, tool, args):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "0")
    client = _Client()
    with pytest.raises(BiMutationsDisabled):
        getattr(tools_mutations, tool)(client, args)
    assert client.sent == []


@pytest.mark.parametrize("raw", [False, True])
def test_motion_config_hides_a_password_in_a_stream_address(raw):
    config = {"setmotion": {}, "setpost": {}, "ippath": "/live?user=bob&password=hunter2"}
    out = tools_cameras._tool_get_camera_motion_config(_Client(camconfig=config), {"short": "Yard", "raw": raw})
    assert "hunter2" not in str(out)
    assert ("(hidden" in str(out)) is raw  # shaped leaves the address out


@pytest.mark.parametrize("name", ["../secret", "..", "a/b", "a\\b", "a b", "a\n"])
def test_reg_camera_name_cannot_leave_the_folder(monkeypatch, tmp_path, name):
    (tmp_path / "secret.reg").write_bytes(b"x")
    (tmp_path / "in").mkdir()
    monkeypatch.setenv("BI_MCP_REG_DIR", str(tmp_path / "in"))
    with pytest.raises(BiBadRequest, match="Invalid camera short name"):
        reg.resolve_reg_file(name)


def _alert(**kw):
    return {"camera": "Yard", "path": "@1.bvr", "alertmsec": 5, "date": int(time.time()), **kw}


def test_explain_refuses_another_cameras_alert():
    client = _Client(clipstats=_alert(camera="Porch"))
    with pytest.raises(BiBadRequest, match="belongs to camera 'Porch', not 'Yard'"):
        tools_explain_alert._tool_explain_alert_chain(client, {"camera": "Yard", "path": "@1.bvr"})


def test_explain_refuses_an_old_alert_before_reading_the_log(monkeypatch):
    monkeypatch.setattr(tools_explain_alert.reg_mod, "parse_reg", lambda *a, **k: ({}, 0.0))
    monkeypatch.setattr(tools_explain_alert.reg_mod, "parse_reg_with_whole", lambda *a, **k: ({}, {}, 0.0))
    client = _Client(clipstats=_alert(date=int(time.time()) - 25 * 3600), log=[])
    with pytest.raises(BiBadRequest, match="exceeds max_alert_age_h=24"):
        tools_explain_alert._tool_explain_alert_chain(client, {"camera": "Yard", "path": "@1.bvr"})
    assert "log" not in [cmd for cmd, _ in client.sent]
