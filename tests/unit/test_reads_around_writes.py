"""Old values and verify reads never come from a session that wrote.

Blue Iris 5.9.9.71 serves such a session old camconfig/camlist values for 2-3 s.
Whether clipstats and status lag too is not known, so they are treated alike.
Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import copy
import itertools
import json

import httpx
import pytest

from bi_mcp.client import BiClient, BiClients, _is_mutating_body
from bi_mcp.tools import tools_mutations as tm

ROW = {"optionValue": "X", "hidden": False, "isManRec": False, "isOnline": True}
CONFIG = {"enabled": True, "audio": False, "output": False, "pause": 0, "profile": 1, "lock": 0}

# Two calls each: the second one's reads must not see the first one's session.
CALLS = {
    "bi_trigger_camera": [{"camera": "X"}] * 2,
    "bi_set_ptz_preset": [{"camera": "X", "preset": 1}] * 2,
    "bi_set_profile": [{"profile": 2}, {"profile": 3}],
    "bi_export_clip": [{"path": "@1", "startms": 0}, {"mode": "status", "path": "@1"}],
    "bi_update_record": [{"path": "@1", "flagged": True}, {"path": "@1", "memo": "x"}],
    "bi_set_camera": [{"camera": "X", "audio": True}, {"camera": "X", "audio": False}],
}
# These read nothing that a write tool can change: camera names, a queued job.
HARMLESS = {
    "bi_trigger_camera": {"camlist"}, "bi_set_ptz_preset": {"camlist"}, "bi_export_clip": {"export"},
}  # fmt: skip
NON_ADMIN_TOOLS = {"bi_set_ptz_preset", "bi_update_record", "bi_export_clip"}


class _LaggingServer:
    """A session that wrote keeps reading what was there before its first write."""

    def __init__(self, admins):
        self.admins = admins
        self.ids = itertools.count(1)
        self.old: dict[str, dict] = {}
        self.stale_reads: list[str] = []
        self.writes: list[dict] = []
        self.state = {
            "camlist": [ROW], "camconfig": dict(CONFIG), "export": {"path": "@1"},
            "status": {"profile": 1, "lock": 0}, "clipstats": {"memo": "old", "flags": 0},
        }  # fmt: skip

    def __call__(self, request):
        body = json.loads(request.content)
        cmd, sid = body["cmd"], body.get("session")
        if cmd == "login" and "response" not in body:
            return self._ok({}, f"s{next(self.ids)}", "fail")
        if cmd == "login":
            return self._ok({"admin": self.admins, "clipcreate": True, "profiles": ["a", "b"]}, sid)
        if _is_mutating_body(cmd, body):
            self.old.setdefault(sid, copy.deepcopy(self.state))
            self.writes.append(body)
            self._apply(cmd, body)
            return self._ok({}, sid)
        if sid in self.old:
            self.stale_reads.append(cmd)
        return self._ok(self.old.get(sid, self.state)[cmd], sid)

    def _ok(self, data, sid, result="success"):
        return httpx.Response(200, json={"result": result, "session": sid, "data": data})

    def _apply(self, cmd, body):
        if cmd == "update":
            rec, mask = self.state["clipstats"], body.get("mask", 0)
            rec["memo"] = body.get("memo", rec["memo"])
            rec["flags"] = (rec["flags"] & ~mask) | (body.get("flags", 0) & mask)
        elif cmd in ("status", "camconfig"):
            self.state[cmd].update({k: v for k, v in body.items() if k in self.state[cmd]})


@pytest.fixture
def tools(monkeypatch):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")
    monkeypatch.setattr("time.sleep", lambda _s: None)
    found = {}
    monkeypatch.setattr(tm, "register_tool", lambda name, fn, **_k: found.__setitem__(name, fn))
    tm.register()
    return found


@pytest.mark.parametrize("account", ["admin-is-read-user", "separate-admin", "no-admin"])
def test_no_value_is_read_from_a_session_that_wrote(monkeypatch, tools, account) -> None:
    assert set(tools) == set(CALLS), "add the new write tool here"
    real = httpx.Client
    for name in CALLS if account != "no-admin" else NON_ADMIN_TOOLS:
        server = _LaggingServer(admins=account != "no-admin")
        monkeypatch.setattr(
            httpx, "Client", lambda _s=server, **k: real(transport=httpx.MockTransport(_s), **k)
        )
        admin = BiClient("h", 81, "a", "p") if account == "separate-admin" else None
        clients = BiClients(BiClient("h", 81, "r", "p"), admin)
        outs = [tools[name](clients, args) for args in CALLS[name]]
        assert server.writes, name
        assert set(server.stale_reads) <= HARMLESS.get(name, set()), name
        assert all(out.get("verified") is not False for out in outs), (name, outs)
        if name == "bi_update_record":
            assert server.state["clipstats"] == {"memo": "x", "flags": 2}
