"""The advisory test hook must be visible to Claude on failure, and AGENTS.md must fit Codex.

Claude Code hides a PostToolUse hook's stderr unless it exits 2. Codex stops reading
AGENTS.md at 32 KiB by default, without saying so.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from bi_mcp import shapers
from bi_mcp.tools import tools_mutations, tools_reg

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".claude" / "hooks" / "run_tests_advisory.sh"


def _repo(tmp_path, pytest_body="echo OUT; exit 1", mode=0o755):
    """A fake repo holding a copy of the hook, whose pytest is `pytest_body` (None = missing)."""
    if not HOOK.exists():
        pytest.skip("hook not shipped in the sdist")
    root = tmp_path / "repo"
    hook = root / ".claude" / "hooks" / HOOK.name
    hook.parent.mkdir(parents=True)
    shutil.copy(HOOK, hook)
    shutil.copy(HOOK.with_suffix(".py"), hook.with_suffix(".py"))
    if pytest_body is not None:
        fake = root / ".venv" / "bin" / "pytest"
        fake.parent.mkdir(parents=True)
        fake.write_text(f"#!/bin/sh\n{pytest_body}\n")
        fake.chmod(mode)
    return root


def _payload(path, **extra):
    return json.dumps({"tool_input": {"file_path": str(path)}, **extra})


def _hook(root, payload, env=None):
    hook = root / ".claude" / "hooks" / HOOK.name
    r = subprocess.run(
        [shutil.which("bash"), str(hook)], input=payload, capture_output=True, text=True, env=env
    )
    assert r.stdout == ""
    # A crash prints python's own error first; the last line is the hook's.
    return r.returncode, r.stderr


CRASHED = "⚠️  bi-mcp tests NOT RUN: the test hook itself failed (exit {}).\n"


def _failed(status, edited):
    return 2, f"❌ bi-mcp tests FAILED (pytest exit {status}) after edit to {edited}\nOUT\n"


@pytest.mark.parametrize(
    "edited",
    ["src/bi_mcp/x.py", "tests/unit/test_a.py", "pyproject.toml", "AGENTS.md",
     "AGENTS-reference.md", ".claude/hooks/run_tests_advisory.py", ".claude/settings.json",
     "tests/test_new.py", "conftest.py", "brand/new/file.txt"],
)  # fmt: skip
@pytest.mark.parametrize("status", [1, 5])
def test_hook_reports_a_failing_run(tmp_path, edited, status):
    root = _repo(tmp_path, f"echo OUT; exit {status}")
    assert _hook(root, _payload(root / edited)) == _failed(status, edited)


def test_hook_runs_the_whole_suite_for_code_and_the_doc_tests_for_docs(tmp_path):
    root = _repo(tmp_path, 'echo "$1"; exit 1')
    assert _hook(root, _payload(root / "src/bi_mcp/x.py"))[1].endswith(f"\n{root}/tests\n")
    doc = _hook(root, _payload(root / "AGENTS.md"))[1]
    assert doc.endswith(f"\n{root}/tests/unit/{Path(__file__).name}\n")


def test_hook_resolves_relative_and_symlinked_paths(tmp_path):
    root = _repo(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(root)
    want = _failed(1, "src/bi_mcp/x.py")
    assert _hook(root, _payload("src/bi_mcp/x.py")) == want
    assert _hook(root, _payload("bi_mcp/x.py", cwd=str(root / "src"))) == want
    assert _hook(root, _payload(link / "src/bi_mcp/x.py")) == want
    assert _hook(link, _payload(root / "src/bi_mcp/x.py")) == want


@pytest.mark.parametrize("payload", ["", "not json", "{}", '{"tool_input": {}}'])
def test_hook_says_when_it_cannot_read_the_payload(tmp_path, payload):
    rc, err = _hook(_repo(tmp_path), payload)
    assert (rc, err.splitlines(True)[-1]) == (2, CRASHED.format(1))


def test_hook_says_when_python_is_missing(tmp_path):
    root = _repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dirname").symlink_to(shutil.which("dirname"))
    rc, err = _hook(root, _payload(root / "src/bi_mcp/x.py"), env={"PATH": str(bin_dir)})
    assert (rc, err.splitlines(True)[-1]) == (2, CRASHED.format(127))


@pytest.mark.parametrize(("body", "mode"), [(None, 0), ("exit 0", 0o644)])
def test_hook_says_when_pytest_cannot_run(tmp_path, body, mode):
    root = _repo(tmp_path, body, mode)
    assert _hook(root, _payload(root / "src/bi_mcp/x.py")) == (
        2,
        f"⚠️  bi-mcp tests NOT RUN: {root}/.venv/bin/pytest is missing or not executable. "
        f"Run 'uv sync' in {root}.\n",
    )


def test_hook_stops_and_reports_a_run_that_ignores_the_time_limit(tmp_path):
    root = _repo(tmp_path, "trap '' TERM; sleep 30")
    env = {**os.environ, "BI_MCP_HOOK_LIMIT_S": "0.5"}
    start = time.monotonic()
    got = _hook(root, _payload(root / "src/bi_mcp/x.py"), env=env)
    assert got == (
        2,
        "❌ bi-mcp tests STOPPED after 0.5s, unfinished, after edit to src/bi_mcp/x.py.\n",
    )
    assert time.monotonic() - start < 10


@pytest.mark.parametrize("where", ["repo/.claude/worktrees/w", "elsewhere"])
def test_hook_says_when_the_edit_is_in_another_checkout(tmp_path, where):
    root = _repo(tmp_path, "exit 0")
    other = tmp_path / where
    shutil.copytree(root / ".claude" / "hooks", other / ".claude" / "hooks")
    (other / ".git").write_text("gitdir: x\n")
    path = other / "src/bi_mcp/x.py"
    assert _hook(root, _payload(path)) == (
        2,
        f"⚠️  bi-mcp tests NOT RUN: {path} is in another checkout. Run its tests there.\n",
    )


@pytest.mark.parametrize("edited", ["src/bi_mcp/x.py", "AGENTS.md"])
def test_hook_is_silent_on_pass(tmp_path, edited):
    root = _repo(tmp_path, "echo passed; exit 0")
    assert _hook(root, _payload(root / edited)) == (0, "")


@pytest.mark.parametrize("edited", ["README.md", "scripts/x.py", ".claude/skills/a/SKILL.md", "../another-project/x.py"])
def test_hook_ignores_files_that_cannot_affect_a_test(tmp_path, edited):
    root = _repo(tmp_path)
    assert _hook(root, _payload(root / edited)) == (0, "")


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


def test_decoder_note_names_the_file_that_holds_the_table():
    assert "See bi-mcp/AGENTS-reference.md for the full table." in Path(shapers.__file__).read_text().replace(
        '"\n                "', ""
    )
    assert "| `diobits`" in (ROOT / "AGENTS-reference.md").read_text()


def test_decoder_table_matches_the_code():
    assert shapers._PROFILE_LABELS == [str(n) for n in range(8)]
    assert "bits 0-7 → profiles 0-7" in (ROOT / "AGENTS-reference.md").read_text()
