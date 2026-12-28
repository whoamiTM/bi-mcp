"""The advisory test hook must be visible to Claude on failure, and AGENTS.md must fit Codex.

Claude Code hides a PostToolUse hook's stderr unless it exits 2. Codex stops reading
AGENTS.md at 32 KiB by default, without saying so.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".claude" / "hooks" / "run_tests_advisory.sh"


def _run(tmp_path, pytest_body, edited="src/bi_mcp/x.py"):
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
        fake.chmod(0o755)
    payload = json.dumps({"tool_input": {"file_path": str(tmp_path / edited)}})
    return subprocess.run(["bash", str(hook)], input=payload, capture_output=True, text=True)


def test_hook_failure_reaches_claude(tmp_path):
    r = _run(tmp_path, "echo 'FAILED tests/unit/test_a.py::test_b'; exit 1")
    assert r.returncode == 2
    assert "tests FAILED after edit to src/bi_mcp/x.py" in r.stderr
    assert "FAILED tests/unit/test_a.py::test_b" in r.stderr


def test_hook_missing_pytest_reaches_claude(tmp_path):
    r = _run(tmp_path, None)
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
