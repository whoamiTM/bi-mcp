"""The advisory test hook must be visible to Claude on failure, and AGENTS.md must fit Codex.

Claude Code hides a PostToolUse hook's stderr unless it exits 2. Codex stops reading
AGENTS.md at 32 KiB by default, without saying so.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from bi_mcp.tools import tools_mutations, tools_reg

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".claude" / "hooks" / "run_tests_advisory.sh"


def _run(tmp_path, pytest_body, edited="src/bi_mcp/x.py", mode=0o755):
    """Run a copy of the hook in a fake repo whose pytest is `pytest_body` (None = missing)."""
    if not HOOK.exists():
        pytest.skip("hook not shipped in the sdist")
    hook = tmp_path / ".claude" / "hooks" / HOOK.name
    hook.parent.mkdir(parents=True)
    shutil.copy(HOOK, hook)
    if pytest_body is not None:
        fake = tmp_path / ".venv" / "bin" / "pytest"
        fake.parent.mkdir(parents=True)
        fake.write_text(f"#!/bin/sh\n{pytest_body}\n")
        fake.chmod(mode)
    payload = json.dumps({"tool_input": {"file_path": str(tmp_path / edited)}})
    return subprocess.run(["bash", str(hook)], input=payload, capture_output=True, text=True)


@pytest.mark.parametrize("edited", ["src/bi_mcp/x.py", "tests/unit/test_a.py"])
@pytest.mark.parametrize("status", [1, 2, 5])
def test_hook_failure_reaches_claude(tmp_path, edited, status):
    r = _run(tmp_path, f"echo 'FAILED tests/unit/test_a.py::test_b'; exit {status}", edited)
    assert r.returncode == 2
    assert f"tests FAILED after edit to {edited}" in r.stderr
    assert "FAILED tests/unit/test_a.py::test_b" in r.stderr


def test_hook_missing_pytest_reaches_claude(tmp_path):
    r = _run(tmp_path, None)
    assert r.returncode == 2
    assert "tests skipped" in r.stderr


def test_hook_unrunnable_pytest_reaches_claude(tmp_path):
    r = _run(tmp_path, "exit 0", mode=0o644)
    assert r.returncode == 2
    assert "tests skipped" in r.stderr


def test_hook_is_silent_on_pass(tmp_path):
    r = _run(tmp_path, "echo passed; exit 0")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_hook_ignores_files_outside_src_and_tests(tmp_path):
    r = _run(tmp_path, "exit 1", edited="README.md")
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


def test_agents_md_fits_codex_default_limit():
    assert (ROOT / "AGENTS.md").stat().st_size <= 32 * 1024


def test_agents_reference_is_linked_and_shipped():
    assert "](AGENTS-reference.md)" in (ROOT / "AGENTS.md").read_text()
    assert (ROOT / "AGENTS-reference.md").stat().st_size > 0
    assert '"AGENTS-reference.md"' in (ROOT / "pyproject.toml").read_text()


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
