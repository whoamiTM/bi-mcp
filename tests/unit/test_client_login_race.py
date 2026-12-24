"""Overlapping logins must not end up sharing one Blue Iris session.

Seen once live (BI 5.9.9.71, 2026-11-01): the admin and read clients logged
in 26 ms apart, and every admin cmd then failed with "Access denied" until the
server was restarted. BI's log fits both handshakes having been handed the
same session token, so the second login re-owned the admin's session.

``_FakeBi`` models that inferred behavior: a step-1 request that arrives while
another handshake is still open gets the same token.
"""

from __future__ import annotations

import ast
import threading
import time
from pathlib import Path

import pytest

import bi_mcp
from bi_mcp import client as client_mod
from bi_mcp.cli import cli_main
from bi_mcp.client import BiClient, BiClients
from bi_mcp.errors import BiBadRequest, BiUnreachable
from bi_mcp.tools.tools_mutations import _pick_clipcreate_client, _tool_set_profile
from bi_mcp.tools.tools_status import _tool_get_session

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

    threads = [threading.Thread(target=c.ensure_login, daemon=True) for c in (admin, read)]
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

    t = threading.Thread(target=admin.ensure_login, daemon=True)
    t.start()
    try:
        assert stalled.wait(5)
        with pytest.raises(BiUnreachable):
            read.ensure_login()
        assert t.is_alive(), "read should have given up while admin was still stalled"
    finally:
        release.set()
        t.join(timeout=5)

    # Giving up must leave the lock usable for both sides.
    assert bi.owner[admin.session] == "admin"
    read.ensure_login()
    assert bi.owner[read.session] == "read"


@pytest.mark.parametrize("held", [None, "stale"])
def test_same_client_queued_behind_a_stalled_login_gives_up(
    monkeypatch: pytest.MonkeyPatch, held: str | None
) -> None:
    """Same bound for calls sharing one client, on a first login or after its
    session expired."""
    stalled, release = threading.Event(), threading.Event()

    def login(self: BiClient) -> dict:
        stalled.set()
        release.wait(5)
        self.session = "fresh"
        return {}

    monkeypatch.setattr(BiClient, "_handshake", login)
    c = BiClient(host="test", port=81, user="read", password="p", timeout=0.1)
    c.session = held

    t = threading.Thread(target=c._relogin, args=(held,), daemon=True)
    t.start()
    try:
        assert stalled.wait(5)
        with pytest.raises(BiUnreachable):
            c._relogin(held)
        assert t.is_alive(), "should have given up while the first was still stalled"
    finally:
        release.set()
        t.join(timeout=5)

    assert c._relogin(held) == "fresh"


@pytest.mark.parametrize("method", ["call", "call_raw", "get_bytes"])
def test_concurrent_first_calls_share_one_login(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Logins run one at a time, so a redundant login per caller would make
    callers time out waiting on each other when BI is slow but working."""
    n = 4
    logins: list[int] = []
    all_in = threading.Barrier(n)

    def login(self: BiClient) -> dict:
        logins.append(1)
        time.sleep(0.2)  # long enough for the other callers to queue
        self.session = "s1"
        return {}

    monkeypatch.setattr(BiClient, "_handshake", login)
    monkeypatch.setattr(BiClient, "_post", lambda self, body: {"result": "success", "data": {}})
    monkeypatch.setattr(BiClient, "_get_raw", lambda self, path, params: (b"x", "image/jpeg", 200))
    c = BiClient(host="test", port=81, user="read", password="p")
    errors: list[Exception] = []

    def run() -> None:
        try:
            all_in.wait(5)
            getattr(c, method)("status")
        except Exception as e:  # noqa: BLE001 - reported by the assert below
            errors.append(e)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert len(logins) == 1


def test_failed_login_releases_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    bi = _FakeBi()

    def post(self: BiClient, body: dict) -> dict:
        if self.user == "admin":
            raise BiUnreachable("down")
        return bi.post(self, body)

    monkeypatch.setattr(BiClient, "_post", post)
    admin = BiClient(host="test", port=81, user="admin", password="p")
    read = BiClient(host="test", port=81, user="read", password="p", timeout=0.1)
    with pytest.raises(BiUnreachable):
        admin.ensure_login()
    read.ensure_login()
    assert bi.owner[read.session] == "read"


@pytest.mark.parametrize(
    ("path", "separate_admin"),
    [
        ("bi_get_session", False),
        ("resolve_admin", False),
        ("admin_login", False),
        ("admin_login", True),
        ("export_client", False),
        ("export_client", True),
    ],
)
def test_concurrent_first_use_through_the_pair_shares_one_login(
    monkeypatch: pytest.MonkeyPatch, path: str, separate_admin: bool
) -> None:
    n = 4
    logins: list[str] = []
    all_in = threading.Barrier(n)

    def handshake(self: BiClient) -> dict:
        logins.append(self.user)
        time.sleep(0.2)  # long enough for the other callers to queue
        self.login_data = {"admin": True, "clipcreate": True}
        self.session = "s1"
        return self.login_data

    monkeypatch.setattr(BiClient, "_handshake", handshake)
    read = BiClient(host="test", port=81, user="read", password="p")
    admin = BiClient(host="test", port=81, user="admin", password="p")
    clients = BiClients(read, admin if separate_admin else None)
    use = {
        "bi_get_session": lambda: _tool_get_session(clients, {}),
        "resolve_admin": clients.resolve_admin,
        "admin_login": clients.admin_login,
        "export_client": lambda: _pick_clipcreate_client(clients),
    }[path]
    results: list[object] = []

    def run() -> None:
        all_in.wait(5)
        results.append(use())

    threads = [threading.Thread(target=run, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(results) == n and all(results)
    assert logins == ["admin" if separate_admin else "read"]


def test_session_is_published_only_with_its_login_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """``ensure_login`` skips the lock once ``session`` is set, so
    ``login_data`` has to be in place by then."""
    published: list[object] = []

    class Watched(BiClient):
        def __setattr__(self, name: str, value: object) -> None:
            if name == "session" and value:
                published.append(self.login_data)
            super().__setattr__(name, value)

    bi = _FakeBi()
    monkeypatch.setattr(BiClient, "_post", lambda self, body: bi.post(self, body))
    Watched(host="test", port=81, user="read", password="p").ensure_login()
    monkeypatch.setattr(
        BiClient, "_post",
        lambda self, body: {"result": "success", "session": "open", "data": {"admin": False}},
    )
    Watched(host="test", port=81, user="read", password="p").ensure_login()
    assert published == [{"admin": False}, {"admin": False}]


def test_nothing_runs_the_handshake_directly() -> None:
    """Every caller goes through ``ensure_login``; a direct
    ``_handshake()`` could overlap another one."""
    src = Path(bi_mcp.__file__).parent
    calls = []
    for f in sorted(src.rglob("*.py")):
        for fn in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                calls += [
                    (f.name, fn.name)
                    for c in ast.walk(fn)
                    if isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "_handshake"
                ]
    assert calls == [("client.py", "_relogin")]


class _BusyLock:
    """Never free; ``meanwhile`` runs while the caller waits for it."""

    def __init__(self, meanwhile=lambda: None) -> None:
        self.waits: list[float] = []
        self._meanwhile = meanwhile

    def acquire(self, timeout: float) -> bool:
        self.waits.append(timeout)
        self._meanwhile()
        return False


def test_login_waits_once_for_the_clients_own_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = _BusyLock()
    monkeypatch.setattr(client_mod, "_LOGIN_LOCK", lock)
    c = BiClient(host="test", port=81, user="read", password="p", timeout=3.5)
    with pytest.raises(BiUnreachable):
        c.ensure_login()
    assert lock.waits == [3.5]


@pytest.mark.parametrize("held", [None, "stale"])
def test_giving_up_on_the_lock_still_uses_a_peers_login(
    monkeypatch: pytest.MonkeyPatch, held: str | None
) -> None:
    """Another caller on this client logged in, then a different client took
    the lock next and stalled: there is a good session, so no error."""
    c = BiClient(host="test", port=81, user="read", password="p")
    c.session = held
    monkeypatch.setattr(
        client_mod, "_LOGIN_LOCK", _BusyLock(lambda: setattr(c, "session", "peer"))
    )
    assert c._relogin(held) == "peer"


def test_relogin_also_takes_the_process_wide_lock() -> None:
    c = BiClient(host="test", port=81, user="read", password="p", timeout=0.05)
    c.session = "stale"
    with client_mod._LOGIN_LOCK:
        with pytest.raises(BiUnreachable):
            c._relogin("stale")


@pytest.mark.parametrize("empty", [None, ""])
def test_ensure_login_recovers_after_a_failure_then_stays_off_the_lock(
    monkeypatch: pytest.MonkeyPatch, empty: str | None
) -> None:
    bi = _FakeBi()
    down = True

    def post(self: BiClient, body: dict) -> dict:
        if down:
            raise BiUnreachable("down")
        return bi.post(self, body)

    monkeypatch.setattr(BiClient, "_post", post)
    c = BiClient(host="test", port=81, user="admin", password="p", timeout=0.05)
    c.session = empty
    with pytest.raises(BiUnreachable):
        c.ensure_login()
    down = False
    assert c.ensure_login() == {"admin": True}
    with client_mod._LOGIN_LOCK:  # already logged in: must not wait for it
        assert c.ensure_login() == {"admin": True}


def _fresh_pair(monkeypatch: pytest.MonkeyPatch) -> BiClients:
    """Not logged in yet; the first login supplies version and profile names."""

    def handshake(self: BiClient) -> dict:
        self.login_data = {"version": "5.9.9.71", "profiles": ["Inactive", "Day"]}
        self.session = "s1"
        return self.login_data

    monkeypatch.setattr(BiClient, "_handshake", handshake)
    monkeypatch.setattr(BiClient, "_post", lambda self, body: {"result": "success", "data": []})
    return BiClients(BiClient(host="test", port=81, user="read", password="p"), None)


def test_set_profile_by_name_logs_in_for_the_profile_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")
    read = _fresh_pair(monkeypatch).read
    pair = BiClients(read, BiClient(host="test", port=81, user="admin", password="p"))
    with pytest.raises(BiBadRequest, match="Day"):
        _tool_set_profile(pair, {"profile": "NoSuchProfile"})


def test_cli_check_logs_in_and_reports_the_version(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pair = _fresh_pair(monkeypatch)
    monkeypatch.setattr("bi_mcp.cli.from_env", lambda: pair)
    assert cli_main(["check"]) == 0
    assert "5.9.9.71" in capsys.readouterr().out
