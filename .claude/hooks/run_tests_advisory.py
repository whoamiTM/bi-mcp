"""Run the tests after an edit; see run_tests_advisory.sh, which starts this.

Exit 0, silent: the tests passed, or the edit cannot affect them. Exit 2 with a
reason on stderr: they failed, were stopped, or could not run. Any other exit
is a crash, which the wrapper reports.
"""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

# Everything in the repo runs the whole suite unless listed here.
DOCS = {"AGENTS.md", "AGENTS-reference.md"}  # only the doc tests read these
UNTESTED = {"README.md", "LICENSE", ".gitignore", ".gitleaks.toml"}
UNTESTED_DIRS = (".github/", "scripts/", ".claude/skills/")

# Claude Code ends a hook after 10 minutes and tells Claude nothing.
LIMIT_S = float(os.environ.get("BI_MCP_HOOK_LIMIT_S", 540))


def tell_claude(message: str) -> None:
    print(message, file=sys.stderr)
    sys.exit(2)


def checkout_of(path: Path, root: Path) -> Path | None:
    """The git checkout holding `path`; a worktree inside `root` is its own."""
    for folder in path.parents:
        if folder == root or (folder / ".git").exists():
            return folder
    return None


def main() -> None:
    root = Path(sys.argv[1])
    payload = json.load(sys.stdin)
    path = Path(payload.get("cwd") or root, payload["tool_input"]["file_path"]).resolve()

    checkout = checkout_of(path, root)
    if checkout != root:
        if checkout and (checkout / ".claude/hooks" / Path(__file__).name).exists():
            tell_claude(f"⚠️  bi-mcp tests NOT RUN: {path} is in another checkout. Run its tests there.")
        return

    edited = path.relative_to(root).as_posix()
    if edited in UNTESTED or edited.startswith(UNTESTED_DIRS):
        return
    target = "tests/unit/test_agent_docs_and_hook.py" if edited in DOCS else "tests"

    pytest = root / ".venv/bin/pytest"
    if not os.access(pytest, os.X_OK):
        tell_claude(
            f"⚠️  bi-mcp tests NOT RUN: {pytest} is missing or not executable. Run 'uv sync' in {root}."
        )
    run = subprocess.Popen(
        [pytest, root / target, "-q", "--no-header", "--tb=line"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        output, _ = run.communicate(timeout=LIMIT_S)
    except subprocess.TimeoutExpired:
        os.killpg(run.pid, signal.SIGKILL)
        tell_claude(f"❌ bi-mcp tests STOPPED after {LIMIT_S:g}s, unfinished, after edit to {edited}.")
    if run.returncode:
        text = output.decode(errors="replace").rstrip()
        tell_claude(f"❌ bi-mcp tests FAILED (pytest exit {run.returncode}) after edit to {edited}\n{text}")


main()
