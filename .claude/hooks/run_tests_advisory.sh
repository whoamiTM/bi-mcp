#!/usr/bin/env bash
# Advisory test runner — fires on PostToolUse for Edit/Write under bi-mcp.
#
# Claude only sees stderr from a PostToolUse hook that exits 2. The edit has
# already happened, so exit 2 blocks nothing; Claude decides whether to fix
# immediately or defer. So this wrapper has one rule: exit 0 only when
# run_tests_advisory.py says so, and turn everything else, a crash or a
# missing python3 included, into exit 2 with a reason.
#
# Not covered, because the hook does not fire: files changed through a shell
# command, and sessions started outside this folder. Run the tests yourself.

HOOKS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
python3 "$HOOKS/run_tests_advisory.py" "${HOOKS%/.claude/hooks}"
rc=$?
case $rc in
  0 | 2) exit $rc ;;
esac
echo "⚠️  bi-mcp tests NOT RUN: the test hook itself failed (exit $rc)." >&2
exit 2
