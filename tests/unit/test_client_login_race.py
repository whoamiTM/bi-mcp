"""Overlapping logins must not end up sharing one Blue Iris session.

Seen once live (BI 5.9.9.71, 2026-11-01): the admin and read clients logged
in 26 ms apart, and every admin cmd then failed with "Access denied" until the
server was restarted. BI's log fits both handshakes having been handed the
same session token, so the second login re-owned the admin's session.

``_FakeBi`` models that inferred behavior: a step-1 request that arrives while
another handshake is still open gets the same token.
"""

from __future__ import annotations

import threading

import pytest

from bi_mcp.client import BiClient
from bi_mcp.errors import BiUnreachable

# How long the fake holds step 1 open for a second login to arrive. Once
# logins are serialised none can, so each passing run waits this out once.
_OVERLAP_WAIT = 0.5


class _FakeBi:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._overlap = threading.Event()
        self._open_token: str | None = None
        self._minted = 0
        self.owner: dict[str, str] = {}

    def post(self, client: BiClient, body: dict) -> dict:
        if body["cmd"] != "login":
            if self.owner.get(body["session"]) == "admin":
                return {"result": "success", "data": {"ok": True}}
            return {"result": "fail", "data": {"reason": "Access denied"}}

        if "response" not in body:
            with self._lock:
                first = self._minted == 0
                if self._open_token is None:
                    self._minted += 1
                    self._open_token = f"token{self._minted}"
                else:
                    self._overlap.set()
                token = self._open_token
            if first:
                self._overlap.wait(_OVERLAP_WAIT)
            return {"result": "fail", "session": token}

        with self._lock:
            self.owner[body["session"]] = client.user
            self._open_token = None
        return {"result": "success", "data": {"admin": client.user == "admin"}}


def test_overlapping_logins_get_separate_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    bi = _FakeBi()
    monkeypatch.setattr(BiClient, "_post", lambda self, body: bi.post(self, body))
    admin = BiClient(host="test", port=81, user="admin", password="p")
    read = BiClient(host="test", port=81, user="read", password="p")

    threads = [threading.Thread(target=c.login, daemon=True) for c in (admin, read)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert not any(t.is_alive() for t in threads), "login deadlocked"

    assert admin.session != read.session
    assert bi.owner == {admin.session: "admin", read.session: "read"}
    assert admin.call("camconfig", camera="SecCam_1") == {"ok": True}


def test_login_queued_behind_a_stalled_one_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """BI accepting connections but never answering must not make each queued
    login wait out every login ahead of it."""
    bi = _FakeBi()
    stalled, release = threading.Event(), threading.Event()

    def post(self: BiClient, body: dict) -> dict:
        if self.user == "admin" and "response" not in body:
            stalled.set()
            release.wait(5)
        return bi.post(self, body)

    monkeypatch.setattr(BiClient, "_post", post)
    admin = BiClient(host="test", port=81, user="admin", password="p")
    read = BiClient(host="test", port=81, user="read", password="p", timeout=0.1)

    t = threading.Thread(target=admin.login, daemon=True)
    t.start()
    try:
        assert stalled.wait(5)
        with pytest.raises(BiUnreachable):
            read.login()
        assert t.is_alive(), "read should have given up while admin was still stalled"
    finally:
        release.set()
        t.join(timeout=5)

    # Giving up must leave the lock usable for both sides.
    assert bi.owner[admin.session] == "admin"
    read.login()
    assert bi.owner[read.session] == "read"
