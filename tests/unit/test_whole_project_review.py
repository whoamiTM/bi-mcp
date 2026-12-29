"""Bugs found by the whole-project review of 2026-12-29: each looked fine to the
caller while something was missing, ignored or wrong."""

from __future__ import annotations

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


def test_cli_refuses_unknown_arguments():
    schema = {"properties": {"camera": {"type": "string"}}, "additionalProperties": False}
    assert cli._parse_kv_args(["camera=a"], schema) == {"camera": "a"}
    with pytest.raises(BiBadRequest, match="'since'"):
        cli._parse_kv_args(["camera=a", "since=-1h"], schema)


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
    # Empty stays empty: "not set" is worth knowing and gives nothing away.
    assert reg._walk(_Key("WebCam", {"flashkey": ""})) == {"WebCam": {"flashkey": ""}}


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


# --- bi_explain_alert_chain ---------------------------------------------------


def _explain(monkeypatch, *, header, log):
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
    return tools_explain_alert._tool_explain_alert_chain(client, {"camera": "a", "path": "@1.bvr"})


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
    later = out["repeated_actions_dated_later"]
    assert [(e["epoch_offset_from_alert_sec"], e["count"], e["msg"]) for e in later] == [(900, 7, _MQTT)]


def test_action_inside_the_window_is_still_observed(monkeypatch):
    out = _explain(
        monkeypatch,
        header={"enabled": 1},
        log=[{"date": 2, "count": "7", "obj": "a", "level": 0, "msg": _MQTT}],
    )["log_cross_reference"]
    assert [e["msg"] for e in out["observed_actions"]] == [_MQTT]
    assert out["repeated_actions_dated_later"] == []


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
    [({"ok": True, "verified": True}, 0), ({"ok": True, "verified": False}, 1), ({"ok": False}, 1)],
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
