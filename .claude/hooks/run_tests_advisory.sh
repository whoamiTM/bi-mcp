#!/usr/bin/env bash
# Advisory test runner — fires on PostToolUse for Edit/Write under bi-mcp.
#
# Behavior:
#   • Silent (exit 0) when the tests pass, or the edited file affects no test.
#   • Exit 2 with the reason on stderr for everything else: tests failed, ran
#     too long, or could not run. Claude only sees stderr from a PostToolUse
#     hook that exits 2. The edit has already happened, so nothing is blocked;
#     Claude decides whether to fix immediately or defer.
#   • Not covered: files changed through a shell command, and sessions started
#     outside this folder. The hook does not fire there; run the tests yourself.
#
# Hook payload (PostToolUse) arrives on stdin as JSON.

set -u

tell_claude() { echo "$1" >&2; exit 2; }

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
PYTEST="$REPO_ROOT/.venv/bin/pytest"

# The edited file relative to the repo, symlinks resolved.
edited="$(python3 -c '
import json, os, sys
d = json.load(sys.stdin)
path = os.path.join(d.get("cwd") or sys.argv[1], d["tool_input"]["file_path"])
print(os.path.relpath(os.path.realpath(path), sys.argv[1]))
' "$REPO_ROOT" 2>/dev/null)" || edited=""
[[ -n "$edited" ]] || tell_claude "⚠️  bi-mcp tests NOT RUN: the hook could not tell which file was edited."

# Tests read these files; nothing else in the repo affects a test.
case "$edited" in
  src/bi_mcp/*|tests/*|pyproject.toml) target="tests/unit/" ;;
  AGENTS.md|AGENTS-reference.md|.claude/hooks/*) target="tests/unit/test_agent_docs_and_hook.py" ;;
  *) exit 0 ;;
esac

[[ -x "$PYTEST" ]] || tell_claude "⚠️  bi-mcp tests NOT RUN: $PYTEST is missing or not executable. Run 'uv sync' in $REPO_ROOT."

# Stop before Claude Code's own 10-minute hook limit, which would end the run unreported.
limit=()
command -v timeout >/dev/null && limit=(timeout 540)

output="$("${limit[@]}" "$PYTEST" "$REPO_ROOT/$target" -q --no-header --tb=line 2>&1)"
rc=$?
[[ $rc -eq 0 ]] || tell_claude "❌ bi-mcp tests FAILED (pytest exit $rc) after edit to $edited
$output"
exit 0
