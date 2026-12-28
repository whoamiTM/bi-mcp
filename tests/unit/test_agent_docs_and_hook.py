"""The advisory test hook must be visible to Claude on failure, and AGENTS.md must fit Codex.

Claude Code hides a PostToolUse hook's stderr unless it exits 2. Codex stops reading
AGENTS.md at 32 KiB by default, without saying so.
"""

import json
import os
import shutil
import subprocess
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
    return r.returncode, r.stderr


def _failed(status, edited):
    return 2, f"❌ bi-mcp tests FAILED (pytest exit {status}) after edit to {edited}\nOUT\n"


UNKNOWN = (2, "⚠️  bi-mcp tests NOT RUN: the hook could not tell which file was edited.\n")


@pytest.mark.parametrize(
    "edited",
    ["src/bi_mcp/x.py", "tests/unit/test_a.py", "pyproject.toml", "AGENTS.md",
     "AGENTS-reference.md", ".claude/hooks/run_tests_advisory.sh"],
)  # fmt: skip
@pytest.mark.parametrize("status", [1, 5])
def test_hook_reports_a_failing_run(tmp_path, edited, status):
    root = _repo(tmp_path, f"echo OUT; exit {status}")
    assert _hook(root, _payload(root / edited)) == _failed(status, edited)


def test_hook_runs_the_whole_suite_for_code_and_the_doc_tests_for_docs(tmp_path):
    root = _repo(tmp_path, 'echo "$1"; exit 1')
    assert _hook(root, _payload(root / "src/bi_mcp/x.py"))[1].endswith(f"\n{root}/tests/unit/\n")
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
    assert _hook(_repo(tmp_path), payload) == UNKNOWN


def test_hook_says_when_python_is_missing(tmp_path):
    root = _repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dirname").symlink_to(shutil.which("dirname"))
    got = _hook(root, _payload(root / "src/bi_mcp/x.py"), env={"PATH": str(bin_dir)})
    assert got == UNKNOWN


@pytest.mark.parametrize(("body", "mode"), [(None, 0), ("exit 0", 0o644)])
def test_hook_says_when_pytest_cannot_run(tmp_path, body, mode):
    root = _repo(tmp_path, body, mode)
    assert _hook(root, _payload(root / "src/bi_mcp/x.py")) == (
        2,
        f"⚠️  bi-mcp tests NOT RUN: {root}/.venv/bin/pytest is missing or not executable. "
        f"Run 'uv sync' in {root}.\n",
    )


def test_hook_reports_a_run_that_hit_the_time_limit(tmp_path):
    root = _repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "timeout"
    fake.write_text('#!/bin/sh\n[ "$1" = 540 ] && echo OUT && exit 124\n')
    fake.chmod(0o755)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    got = _hook(root, _payload(root / "src/bi_mcp/x.py"), env=env)
    assert got == _failed(124, "src/bi_mcp/x.py")


@pytest.mark.parametrize("edited", ["src/bi_mcp/x.py", "AGENTS.md"])
def test_hook_is_silent_on_pass(tmp_path, edited):
    root = _repo(tmp_path, "echo passed; exit 0")
    assert _hook(root, _payload(root / edited)) == (0, "")


@pytest.mark.parametrize("edited", ["README.md", "../elsewhere/src/bi_mcp/x.py"])
def test_hook_ignores_files_no_test_reads(tmp_path, edited):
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
