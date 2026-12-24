"""Write tools must not lie about, lose, or duplicate a write.

Each test reproduces a bug found reviewing the login-race fix (2026-12-23).
Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import threading
import time

import pytest

from bi_mcp import client as client_mod
from bi_mcp import rename_lock as rl
from bi_mcp.client import BiClient
from bi_mcp.errors import BiAuthFailed, BiBadRequest, BiError, BiUnreachable, BiVerifyUnreachable
from bi_mcp.tools import tools_mutations as tm

_real_sleep = time.sleep


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")
    monkeypatch.setattr("time.sleep", lambda _s: _real_sleep(0.001))
    monkeypatch.setattr(rl, "LOCK_PATH", tmp_path / "rename.lock")


class _Bi:
    """Camera names shared by several clients. With ``overlap``, the first
    pre-write read waits for a second one, so unguarded renames both pass."""

    def __init__(self, overlap=False):
        self.names = {"A": "Cam A", "B": "Cam B"}
        self.writes: list[tuple[str, str]] = []
        self.write_exc: Exception | None = None
        self._both = threading.Barrier(2) if overlap else None

    def rows(self):
        return [{"optionValue": k, "optionDisplay": v} for k, v in self.names.items()]

    def pre_read(self, rows):
        if self._both is not None:
            with contextlib.suppress(threading.BrokenBarrierError):
                self._both.wait(0.3)
        return rows


class _Client:
    """One bi-mcp process. Its shared session never sees its own renames,
    as on BI 5.9.9.71; a fresh session does."""

    def __init__(self, bi):
        self.bi = bi
        self.stale_rows = bi.rows()

    def resolve_admin(self):
        return object()

    def admin_call(self, cmd, **kw):
        return self.bi.pre_read(self.stale_rows)

    def admin_call_raw(self, cmd, camera, rename):
        self.bi.writes.append((camera, rename))
        self.bi.names[camera] = rename
        if self.bi.write_exc is not None:
            raise self.bi.write_exc
        return {"result": "success"}

    @contextlib.contextmanager
    def fresh_admin_session(self):
        yield self

    def call(self, cmd, **kw):
        rows = self.bi.rows()
        return self.bi.pre_read(rows)

    def verify_call(self, _fresh, cmd, **kw):
        return self.bi.rows()


def _rename(client, camera, name):
    return tm._tool_set_camera(client, {"camera": camera, "rename": name})


# --- concurrent renames -----------------------------------------------------

def test_two_overlapping_renames_to_one_name_write_once() -> None:
    bi = _Bi(overlap=True)
    results: list[object] = []

    def run(camera):
        try:
            results.append(_rename(_Client(bi), camera, "Same"))
        except BiError as e:
            results.append(e)

    threads = [threading.Thread(target=run, args=(c,), daemon=True) for c in "AB"]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(results) == 2
    assert len(bi.writes) == 1
    refused = [r for r in results if isinstance(r, BiError)]
    assert len(refused) == 1 and "collides" in str(refused[0])


def test_second_rename_on_the_same_session_sees_the_first() -> None:
    bi = _Bi()
    client = _Client(bi)
    _rename(client, "A", "Same")
    with pytest.raises(BiBadRequest, match="collides"):
        _rename(client, "B", "Same")
    assert bi.writes == [("A", "Same")]


def test_rename_refused_while_another_process_holds_the_lock(monkeypatch) -> None:
    monkeypatch.setattr(rl, "WAIT_S", 0.1)
    code = (
        "import sys, pathlib\n"
        "from bi_mcp import rename_lock as rl\n"
        "rl.LOCK_PATH = pathlib.Path(sys.argv[1])\n"
        "with rl.rename_lock():\n"
        "    print('held', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    bi = _Bi()
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(rl.LOCK_PATH)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "held"
        with pytest.raises(BiError, match="Nothing was sent"):
            _rename(_Client(bi), "A", "New")
        assert bi.writes == []
    finally:
        proc.kill()  # a crashed holder must not leave the lock stuck
        proc.communicate()
    assert _rename(_Client(bi), "A", "New")["ok"] is True


def test_rename_refused_when_the_lock_file_cannot_be_opened(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(rl, "LOCK_PATH", tmp_path)  # a directory
    bi = _Bi()
    with pytest.raises(BiError, match="Nothing was sent"):
        _rename(_Client(bi), "A", "New")
    assert bi.writes == []


def test_lock_is_held_until_a_timed_out_rename_would_be_visible(monkeypatch) -> None:
    """BI may have applied a write whose reply timed out."""
    slept: list[float] = []
    monkeypatch.setattr(rl, "WAIT_S", 0.0)

    def sleep(seconds):
        slept.append(seconds)
        with pytest.raises(BiError, match="another rename"):
            with rl.rename_lock():
                pass

    monkeypatch.setattr("time.sleep", sleep)
    bi = _Bi()
    bi.write_exc = BiUnreachable("timed out")
    with pytest.raises(BiUnreachable):
        _rename(_Client(bi), "A", "New")
    assert slept and sum(slept) == pytest.approx(rl.SETTLE_S, abs=1)
    with rl.rename_lock():
        pass


# --- reset / reboot ---------------------------------------------------------

class _Cam:
    """`pre` serves the pre-read, `posts` the verify reads in order (the last
    one repeats), `reply` the write."""

    login_data = {"profiles": []}

    def __init__(self, pre, posts, reply=None):
        self.pre, self.posts = pre, list(posts)
        self.reply = {"result": "success"} if reply is None else reply
        self.writes: list[dict] = []

    def resolve_admin(self):
        return object()

    def call(self, cmd, **kw):
        return self.pre

    admin_call = call

    def admin_call_raw(self, cmd, **kw):
        self.writes.append(kw)
        return self.reply

    @contextlib.contextmanager
    def fresh_admin_session(self):
        yield self

    def verify_call(self, _fresh, cmd, **kw):
        post = self.posts.pop(0) if len(self.posts) > 1 else self.posts[0]
        if isinstance(post, Exception):
            raise post
        return post


def _row(online):
    return [{"optionValue": "X", "optionDisplay": "X", "isOnline": online}]


@pytest.mark.parametrize(
    "pre", [_row(False), [{"optionValue": "X"}], None, {"bad": 1}],
    ids=["offline", "no-isOnline", "none", "dict"],
)
def test_refused_reset_sends_nothing(pre) -> None:
    st = _Cam(pre, [_row(True)])
    with pytest.raises(BiBadRequest, match="refused"):
        tm._tool_set_camera(st, {"camera": "X", "reset": True})
    assert st.writes == []


@pytest.mark.parametrize("op", ["reset", "reboot"])
def test_seen_dip_survives_a_later_failed_read(op) -> None:
    st = _Cam(_row(True), [_row(False), BiVerifyUnreachable("timeout")])
    out = tm._tool_set_camera(st, {"camera": "X", op: True})
    assert out["verified"] is True
    assert "verify_error" not in out
    assert out["samples"]


def test_failed_read_before_any_dip_is_still_unverified() -> None:
    st = _Cam(_row(True), [_row(True), BiVerifyUnreachable("timeout")])
    out = tm._tool_set_camera(st, {"camera": "X", "reset": True})
    assert out["verified"] is False
    assert out["verify_error_kind"] == "verify_unreachable"


# --- empty reply to a write -------------------------------------------------

@pytest.mark.parametrize("landed", [True, False])
def test_empty_reply_is_not_ok_for_set_camera(landed) -> None:
    st = _Cam({"audio": False}, [{"audio": landed}], reply={})
    out = tm._tool_set_camera(st, {"camera": "X", "audio": True})
    assert out["ok"] is False
    assert "before retrying" in out["reason"]
    assert out["verified"] is landed
    assert out["previous"] is False


def test_empty_reply_to_pause_is_never_called_verified() -> None:
    st = _Cam({"pause": 0}, [{"pause": 0}], reply={})
    out = tm._tool_set_camera(st, {"camera": "X", "pause": 1})
    assert out["ok"] is False
    assert out["verified"] is False


def test_empty_reply_is_not_ok_for_set_profile() -> None:
    st = _Cam({"profile": 1, "lock": 0}, [{"profile": 2, "lock": 0}], reply={})
    out = tm._tool_set_profile(st, {"profile": 2})
    assert out["ok"] is False
    assert "before retrying" in out["reason"]
    assert out["verified"] is True
    assert out["previous_profile"] == 1


# --- bi_update_record -------------------------------------------------------

class _Record:
    def __init__(self, post, reply=None):
        self.reads = [{"memo": "old", "flags": 2}, post]
        self.reply = {"result": "success"} if reply is None else reply
        self.writes: list[dict] = []

    def call_raw(self, cmd, **kw):
        if cmd == "update":
            self.writes.append(kw)
            return self.reply
        return self._read()

    def call(self, cmd, **kw):
        return self._read()

    def _read(self):
        reply = self.reads.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.mark.parametrize(
    ("post", "kind"),
    [
        (BiUnreachable("timeout"), "verify_unreachable"),
        (BiAuthFailed("rejected"), "verify_auth_blip"),
        (BiError("HTTP 503"), "verify_error"),
        ([], "verify_error"),
        ({"memo": "new"}, "verify_error"),
        ({"memo": "old", "flags": 2}, "verify_mismatch"),
        ({"memo": "new", "flags": 0}, "verify_mismatch"),
    ],
    ids=["unreachable", "auth", "http", "malformed", "no-flags", "memo", "flag"],
)
def test_update_record_keeps_previous_when_verify_fails(post, kind) -> None:
    st = _Record(post)
    out = tm._tool_update_record(st, {"path": "@1", "memo": "new"})
    assert len(st.writes) == 1
    assert out["ok"] is True
    assert out["verified"] is False
    assert out["verify_error_kind"] == kind
    assert out["previous_memo"] == "old"
    assert out["previous_flags"] == 2


def test_update_record_reports_side_effect_flags_with_previous() -> None:
    st = _Record({"memo": "new", "flags": 6})
    out = tm._tool_update_record(st, {"path": "@1", "memo": "new", "preserve_flagged": False})
    assert out["verified"] is False
    assert out["verify_error_kind"] == "verify_mismatch"
    assert "protected False->True" in out["verify_error"]
    assert out["previous_flags"] == 2


def test_update_record_clean_verify() -> None:
    out = tm._tool_update_record(
        _Record({"memo": "new", "flags": 2}), {"path": "@1", "memo": "new"}
    )
    assert out["ok"] is True and out["verified"] is True
    assert "verify_error" not in out


def test_empty_reply_is_not_ok_for_update_record() -> None:
    out = tm._tool_update_record(
        _Record({"memo": "new", "flags": 2}, reply={}), {"path": "@1", "memo": "new"}
    )
    assert out["ok"] is False
    assert "before retrying" in out["reason"]
    assert out["verified"] is True
    assert out["previous_memo"] == "old"


# --- wrong password ---------------------------------------------------------

@pytest.fixture
def rejecting(monkeypatch):
    """A client whose password BI rejects; ``state["sent"]`` counts attempts."""
    state = {"sent": 0, "accept": False}

    def post(self, body):
        if "response" not in body:
            _real_sleep(0.05)
            return {"result": "fail", "session": "tok"}
        state["sent"] += 1
        if state["accept"]:
            return {"result": "success", "data": {}}
        return {"result": "fail", "data": {"reason": "bad password"}}

    monkeypatch.setattr(BiClient, "_post", post)
    return BiClient(host="t", port=81, user="u", password="p"), state


def test_parallel_first_calls_send_a_wrong_password_once(rejecting) -> None:
    client, state = rejecting
    errors: list[Exception] = []

    def run():
        try:
            client.call("status")
        except BiAuthFailed as e:
            errors.append(e)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert len(errors) == 4
    assert all("bad password" in str(e) for e in errors)
    assert state["sent"] == 1


def test_login_is_tried_again_after_the_cooldown(rejecting, monkeypatch) -> None:
    client, state = rejecting
    with pytest.raises(BiAuthFailed):
        client.ensure_login()
    state["accept"] = True
    with pytest.raises(BiAuthFailed, match="not re-sent"):
        client.ensure_login()
    monkeypatch.setattr(client_mod, "_REJECTED_LOGIN_COOLDOWN", 0.0)
    client.ensure_login()
    assert client.session == "tok"
    assert state["sent"] == 2
