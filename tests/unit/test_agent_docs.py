"""What agents read must fit, ship, and match the code.

Codex stops reading AGENTS.md at 32 KiB by default, without saying so.
"""

from pathlib import Path

import pytest

from bi_mcp import shapers
from bi_mcp.tools import tools_alerts, tools_explain_alert, tools_mutations, tools_reg

ROOT = Path(__file__).resolve().parents[2]


def test_agents_md_fits_codex_default_limit():
    assert (ROOT / "AGENTS.md").stat().st_size <= 32 * 1024


def test_agents_reference_is_linked_and_shipped():
    # tomllib is 3.11+; requires-python is >=3.10 (same fallback as test_server_sdk_compat.py).
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - 3.10 only
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ModuleNotFoundError:
            pytest.skip("needs tomllib (py3.11+) or tomli to parse pyproject.toml")

    assert "](AGENTS-reference.md)" in (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert (ROOT / "AGENTS-reference.md").stat().st_size > 0
    sdist = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"]["sdist"]
    assert "AGENTS-reference.md" in sdist["include"]
    assert "AGENTS-reference.md" not in sdist["exclude"]


def _registered(module, name, monkeypatch):
    seen = {}
    monkeypatch.setattr(module, "register_tool", lambda n, _f, **kw: seen.update({n: kw}))
    module.register()
    return seen[name]


def test_get_reg_describes_motion_zones_with_the_shifted_key(monkeypatch):
    text = _registered(tools_reg, "bi_get_reg", monkeypatch)["description"]
    assert "Motion for profile 1, Motion\\<profile-1> for 2+; pass include_masks=true" in text


def test_camera_reset_does_not_point_at_an_ignored_argument(monkeypatch):
    schema = _registered(tools_mutations, "bi_set_camera", monkeypatch)["schema"]
    assert "bi_list_alerts" not in schema["properties"]["reset"]["description"]


def test_decoder_note_names_the_file_that_holds_the_table():
    assert "See bi-mcp/AGENTS-reference.md for the full table." in Path(shapers.__file__).read_text(encoding="utf-8").replace(
        '"\n                "', ""
    )
    assert "| `diobits`" in (ROOT / "AGENTS-reference.md").read_text(encoding="utf-8")


def test_decoder_table_profile_range_matches_the_code():
    assert shapers._PROFILE_LABELS == [str(n) for n in range(8)]
    assert "bits 0-7 → profiles 0-7" in (ROOT / "AGENTS-reference.md").read_text(encoding="utf-8")


def test_agents_md_says_to_run_the_tests():
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "Nothing runs the tests for you" in text
    assert "`.venv/bin/pytest tests -q`" in text


def test_unknown_mask_bits_are_dropped_but_kept_in_raw():
    """AGENTS.md tells the reader to check `raw`; this is the behavior behind it."""
    wait = shapers._shape_action_entry(0, {"type": 13, "mode": 8})
    assert (wait["continue_when"], wait["raw"]["mode"]) == ([], 8)
    row = shapers._shape_action_entry(0, {"type": 0, "trig_zones": 256})
    assert (row["filters"]["zones"], row["raw"]["trig_zones"]) == ([], 256)
    assert "Unknown bits in a mask are left out" in (ROOT / "AGENTS.md").read_text(encoding="utf-8")


def test_explain_alert_chain_shows_no_raw_so_the_manual_points_at_actionset():
    row = shapers._shape_action_entry(0, {"type": 1, "enabled": 1, "trig_zones": 256})
    facts = {"memo_objects": [], "memo": "", "profile": 1, "zones": []}
    got = tools_explain_alert._build_row_explanation(row, facts, [], None, False)
    assert got["filters"]["zones"] == []
    assert "raw" not in got
    assert "without `raw`: check them against\n`bi_get_actionset`" in (ROOT / "AGENTS.md").read_text(encoding="utf-8")


def test_agents_md_routes_trigger_and_action_questions_separately():
    """bi_explain_alert_chain explains what ran after the trigger, not the trigger."""
    rows = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
    why_fired = next(r for r in rows if r.startswith('| "Why did this specific alert fire?"'))
    assert "`bi_get_clip_info(path=<alert's path>)`" in why_fired
    assert "bi_explain_alert_chain" not in why_fired
    why_sent = next(r for r in rows if r.startswith('| "Why did / didn\'t the email'))
    assert "`bi_explain_alert_chain`" in why_sent
    assert "admin" in why_sent and "`.reg`" in why_sent
    assert 'hook="on_reset"' in why_sent


def test_clip_info_guidance_uses_the_alert_path_not_the_parent_clip(monkeypatch):
    """The parent clip's record has no memo and zones=0, so it cannot explain an alert."""
    text = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "bi_get_clip_info(path=<alerts[i].path>)" in text
    assert "alerts[i].clip" not in text
    text = _registered(tools_alerts, "bi_get_clip_info", monkeypatch)["description"]
    assert "pass its 'path' from bi_list_alerts, not its 'clip'" in text
