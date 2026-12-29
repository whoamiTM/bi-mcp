"""Regressions for the bugs Codex found reading the whole project (2026-12-29)."""

from __future__ import annotations

import importlib
import json
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

from bi_mcp import cli
from bi_mcp.errors import BiBadRequest
from bi_mcp.tools import tools_audit_actions, tools_explain_alert
from bi_mcp.tools.tools_status import _tool_get_session

# --- bi_get_session: the login reply carries the Blue Iris license key ---


@pytest.mark.parametrize("raw", [False, True], ids=["shaped", "raw"])
@pytest.mark.parametrize("key", ["license", "License"])
def test_session_never_shows_the_license_key(raw, key):
    login = {"version": "5.9.9.71", key: "FAKE-KEY", "admin": False}
    out = _tool_get_session(MagicMock(login_data=login), {"raw": raw})
    assert "FAKE-KEY" not in json.dumps(out)
    assert out["version"] == "5.9.9.71"
    assert out["admin"] is False
    if raw:
        assert out[key] == "(hidden)"
    assert login[key] == "FAKE-KEY"  # the client's own copy is left alone


# --- CLI: a change that failed must not exit 0 ---


@pytest.mark.parametrize(
    ("result", "code"),
    [
        ({"ok": True, "verified": False}, 1),
        ({"ok": False, "reason": "x"}, 1),
        ({"ok": True, "verified": True}, 0),
        ({"ok": True, "verified": None}, 0),
        ({"ok": None}, 0),
        ({"cpu": 5}, 0),
        ([{"ok": False}], 0),
    ],
)
def test_cli_exit_code_follows_the_result(monkeypatch, capsys, result, code):
    pkg = importlib.import_module("bi_mcp.tools")
    monkeypatch.setitem(pkg.TOOLS, "fake", lambda _c, _a: result)
    monkeypatch.setitem(pkg.TOOL_SCHEMAS, "fake", {})
    monkeypatch.setattr(cli, "from_env", MagicMock())
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)  # the real one has credentials
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    assert cli.cli_main(["fake"]) == code
    assert json.loads(capsys.readouterr().out) == result


# --- bi_explain_alert_chain: memos on recordings, and the plate field ---


def _explain(monkeypatch, clip: dict[str, Any], *, listed: bool = True, **row: Any):
    clip = {"camera": "Yard", "date": int(time.time()) - 60, "path": "@71.bvr", **clip}
    client = MagicMock()
    client.call.side_effect = lambda cmd, **_kw: {
        "clipstats": clip,
        "alertlist": [{"path": clip["path"]}] if listed else [],
    }[cmd]
    client.admin_call.return_value = []
    parsed = {
        "Alerts\\OnTrigger": {"enabled": 1, "count": 1},
        "Alerts\\OnTrigger\\0": {"type": 4, "enabled": 1, **row},
    }
    monkeypatch.setattr(tools_explain_alert.reg_mod, "parse_reg", lambda *_a, **_k: (parsed, 0.0))
    return tools_explain_alert._tool_explain_alert_chain(client, {"camera": "Yard", "path": clip["path"]})


def test_recording_with_a_memo_is_not_an_alert(monkeypatch):
    with pytest.raises(BiBadRequest, match="clip-level record") as e:
        _explain(monkeypatch, {"alertmsec": 0, "memo": "Reviewed"}, listed=False)
    assert "no memo" not in str(e.value)


def test_still_alert_with_a_memo_is_still_explained(monkeypatch):
    out = _explain(monkeypatch, {"path": "@72.jpg", "alertmsec": 0, "memo": "person:80%"})
    assert out["alert"]["path"] == "@72.jpg"


def _term(out: dict[str, Any]) -> dict[str, Any]:
    return out["rows"][0]["complex_predicate_evaluations"][0]["complex_terms"][0]


@pytest.mark.parametrize("box", ["trig_object", "trig_skip"])
def test_plate_field_matches_a_term(monkeypatch, box):
    clip = {"alertmsec": 6000, "memo": "car:91%", "plate": "ABC123"}
    out = _explain(monkeypatch, clip, **{box: "car+abc123"})
    assert out["alert"]["plate"] == "ABC123"
    term = _term(out)
    assert term["matched"] is True
    plate = term["components"][1]
    assert (plate["matched_plate"], plate["present_in_memo"], plate["memo_confidence_pct"]) == (True, False, None)


@pytest.mark.parametrize(
    ("term", "matched"),
    [
        ("car+ABC123:80", True),
        ("car+ABC123:95", False),  # the car's 91 fails it, not the plate
        ("ABC123:80", None),  # nothing to compare with 80
        ("car+XYZ999", False),
    ],
)
def test_plate_has_no_confidence(monkeypatch, term, matched):
    clip = {"alertmsec": 6000, "memo": "car:91%", "plate": "ABC123"}
    assert _term(_explain(monkeypatch, clip, trig_object=term))["matched"] is matched


@pytest.mark.parametrize("box", ["trig_object", "trig_skip"])
@pytest.mark.parametrize(
    ("plate", "matched"),
    [("P12345", True), ("p12345", True), ("ABC123", False)],  # not the plate: a preset, as before
)
def test_plate_that_looks_like_a_preset(monkeypatch, box, plate, matched):
    clip = {"alertmsec": 6000, "memo": "car:91%", "plate": plate, "campreset": 2}
    term = _term(_explain(monkeypatch, clip, **{box: "car+P12345:80"}))
    assert term["matched"] is matched
    assert term["components"][1]["kind"] == ("ai_object" if matched else "ptz_preset")


def test_no_plate_is_not_reported(monkeypatch):
    out = _explain(monkeypatch, {"alertmsec": 6000, "memo": "car:91%", "plate": ""}, trig_object="car+ABC123")
    assert "plate" not in out["alert"]
    assert _term(out)["matched"] is False


# --- bi_audit_actions: each PTZ preset is its own cohort ---


def _audit(monkeypatch, rows_by_camera: dict[str, list[dict[str, Any]]]):
    def parse(short, key_path):
        rows = rows_by_camera[short]
        return {f"Alerts\\OnTrigger\\{i}": {"type": 12, "enabled": 1, **r} for i, r in enumerate(rows)}, 0.0

    monkeypatch.setattr(tools_audit_actions.reg_mod, "parse_reg", parse)
    return tools_audit_actions._tool_audit_actions(MagicMock(), {"cameras": list(rows_by_camera)})


@pytest.mark.parametrize("first", [2201, 33203], ids=["ptz_preset", "action_set"])
def test_each_slot_is_its_own_cohort(monkeypatch, first):
    rows = [{"command": first}, {"command": first + 1, "enabled": 0}]
    cohorts = _audit(monkeypatch, dict.fromkeys("ABC", rows))["cohorts"]
    assert [c["size"] for c in cohorts] == [3, 3]
    for c in cohorts:
        assert (c["outliers"], c["disabled_outliers"], "intra_camera_inconsistency" in c) == ([], [], False)


@pytest.mark.parametrize(("command", "slot"), [(2201, 1), (2202, None)])
def test_unnamed_row_is_only_matched_to_the_same_preset(monkeypatch, command, slot):
    named = [{"command": 2201, "descript": "go"}]
    out = _audit(monkeypatch, {**dict.fromkeys("ABC", named), "D": [{"command": command}]})
    matches = out["unbucketed"][0].get("possible_cohort_matches", [])
    assert [m["matched_on"] for m in matches] == ([{"command": "ptz_preset", "preset": slot}] if slot else [])
