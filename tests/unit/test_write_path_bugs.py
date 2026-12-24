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

import httpx
import pytest

from bi_mcp import client as client_mod
from bi_mcp import rename_lock as rl
from bi_mcp.client import BiClient, BiClients
from bi_mcp.errors import (
    BiAdminAuthFailed,
    BiAuthFailed,
    BiBadRequest,
    BiError,
    BiUnreachable,
    BiVerifyUnreachable,
)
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


def _send_unlisted(bi, camera, name, exc=BiUnreachable("timed out")):
    """BI receives the rename but does not list it; the caller gets ``exc``."""
    client = _Client(bi)

    def write(cmd, camera, rename):
        bi.writes.append((camera, rename))
        raise exc

    client.admin_call_raw = write
    with pytest.raises(type(exc)):
        _rename(client, camera, name)


@pytest.mark.parametrize("exc", [BiUnreachable("timed out"), KeyboardInterrupt()])
@pytest.mark.parametrize("offset", [0, 121, 300, -300, 30 * 86400])
def test_name_stays_taken_until_bi_lists_it(monkeypatch, exc, offset) -> None:
    """Neither time nor a clock step shows that a sent rename won't land."""
    bi = _Bi()
    _send_unlisted(bi, "A", "Same", exc)
    then = time.time() + offset
    monkeypatch.setattr("time.time", lambda: then)
    with pytest.raises(BiError, match="Nothing was sent"):
        _rename(_Client(bi), "B", " same")
    assert bi.writes == [("A", "Same")]

    bi.names["A"] = "Same"  # it lands
    with pytest.raises(BiBadRequest, match="collides"):
        _rename(_Client(bi), "B", "Same")
    _rename(_Client(bi), "A", "Else")
    assert _rename(_Client(bi), "B", "Same")["ok"] is True


def test_rename_that_never_landed_is_cleared_by_sending_it_again() -> None:
    bi = _Bi()
    _send_unlisted(bi, "A", "Same")
    _rename(_Client(bi), "B", "Unrelated")
    with pytest.raises(BiError, match="send that same rename again"):
        _rename(_Client(bi), "A", "Other")  # "Same" could still land after it
    _rename(_Client(bi), "A", "Same")
    _rename(_Client(bi), "A", "Other")
    assert _rename(_Client(bi), "B", "Same")["ok"] is True


def test_landed_rename_leaves_nothing_behind_for_a_later_ui_rename() -> None:
    bi = _Bi()
    _rename(_Client(bi), "A", "New")
    bi.names["A"] = "Set in the BI UI"
    assert _rename(_Client(bi), "A", "Newer")["ok"] is True
    assert _rename(_Client(bi), "B", "New")["ok"] is True


def test_damaged_record_refuses_until_deleted(monkeypatch) -> None:
    record = rl.LOCK_PATH.with_suffix(".json")
    record.write_text('[{"camera": "A", "na')
    bi = _Bi()
    later = time.time() + 30 * 86400
    monkeypatch.setattr("time.time", lambda: later)
    with pytest.raises(BiError, match="delete that file"):
        _rename(_Client(bi), "B", "New")
    assert bi.writes == []
    record.unlink()
    assert _rename(_Client(bi), "B", "New")["ok"] is True


@pytest.mark.parametrize("step", ["os.replace", "os.fsync"])
def test_failed_record_refuses_and_keeps_earlier_ones(monkeypatch, step) -> None:
    """A full disk must not forget a name BI has not listed yet."""
    bi = _Bi()
    _send_unlisted(bi, "A", "Same")

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(step, full)
        with pytest.raises(BiError, match="Nothing was sent"):
            _rename(_Client(bi), "B", "Other")
    with pytest.raises(BiError, match="Nothing was sent"):
        _rename(_Client(bi), "B", "Same")
    assert bi.writes == [("A", "Same")]


@pytest.mark.parametrize("name", ["Cam B\x00", "Cam B\\Motion", "Cam\nB"])
def test_rename_refuses_names_that_could_reach_another_key(name) -> None:
    bi = _Bi()
    with pytest.raises(BiBadRequest):
        _rename(_Client(bi), "A", name)
    assert bi.writes == []


def test_default_lock_is_one_absolute_path_and_outlasts_a_rename() -> None:
    code = (
        "from platformdirs import user_cache_path\n"
        "from bi_mcp import rename_lock as rl\n"
        "assert user_cache_path('bi-mcp') not in rl.LOCK_PATH.parents\n"
        "print(rl.LOCK_PATH)"
    )
    paths = {
        subprocess.run(
            [sys.executable, "-c", code], cwd=cwd, capture_output=True, text=True, check=True
        ).stdout.strip()
        for cwd in ("/", None)
    }
    assert len(paths) == 1 and paths.pop().endswith("rename.lock")
    assert rl.WAIT_S > 12  # two renames of ~6s each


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


@pytest.mark.parametrize("exc", [BiVerifyUnreachable("timeout"), BiError("HTTP 503")])
@pytest.mark.parametrize("op", ["reset", "reboot"])
def test_seen_dip_survives_a_later_failed_read(op, exc) -> None:
    st = _Cam(_row(True), [_row(False), exc])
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

UNCONFIRMED = pytest.mark.parametrize(
    "reply", [{}, {"data": {"x": 1}}, {"result": "queued"}], ids=["empty", "data-only", "odd"]
)


@UNCONFIRMED
@pytest.mark.parametrize("landed", [True, False])
def test_unconfirmed_reply_is_not_ok_for_set_camera(landed, reply) -> None:
    st = _Cam({"audio": False}, [{"audio": landed}], reply=reply)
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


@UNCONFIRMED
def test_unconfirmed_reply_is_not_ok_for_set_profile(reply) -> None:
    st = _Cam({"profile": 1, "lock": 0}, [{"profile": 2, "lock": 0}], reply=reply)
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


def test_update_record_reports_a_flag_that_did_not_clear() -> None:
    out = tm._tool_update_record(
        _Record({"memo": "old", "flags": 2}), {"path": "@1", "flagged": False}
    )
    assert out["verify_error_kind"] == "verify_mismatch"
    assert out["previous_flags"] == 2


def test_update_record_unreadable_post_read_without_flag_intent() -> None:
    out = tm._tool_update_record(
        _Record([]), {"path": "@1", "memo": "new", "preserve_flagged": False}
    )
    assert out["verify_error_kind"] == "verify_error"


@pytest.mark.parametrize("before, after", [(2, None), (None, 2)])
def test_update_record_unchecked_flags_are_not_verified(before, after) -> None:
    st = _Record({"memo": "new", "flags": after})
    st.reads[0] = {"memo": "old", "flags": before}
    out = tm._tool_update_record(st, {"path": "@1", "memo": "new", "preserve_flagged": False})
    assert out["verified"] is False
    assert out["verify_error_kind"] == "verify_error"
    assert out["previous_memo"] == "old"


def test_update_record_reports_every_mismatch() -> None:
    out = tm._tool_update_record(
        _Record({"memo": "other", "flags": 0}), {"path": "@1", "memo": "new"}
    )
    assert "memo='other'" in out["verify_error"]
    assert "flag bit 2 ON" in out["verify_error"]


def test_update_record_raw_does_not_hide_a_failed_verify() -> None:
    with pytest.raises(BiError, match="Previous values: memo='old', flags=2"):
        tm._tool_update_record(
            _Record({"memo": "old", "flags": 2}), {"path": "@1", "memo": "new", "raw": True}
        )
    ok = _Record({"memo": "new", "flags": 2})
    assert tm._tool_update_record(ok, {"path": "@1", "memo": "new", "raw": True}) == ok.reply


@UNCONFIRMED
def test_unconfirmed_reply_is_not_ok_for_update_record(reply) -> None:
    out = tm._tool_update_record(
        _Record({"memo": "new", "flags": 2}, reply=reply), {"path": "@1", "memo": "new"}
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
    later = time.monotonic() + client_mod._REJECTED_LOGIN_COOLDOWN
    monkeypatch.setattr("time.monotonic", lambda: later - 1)
    with pytest.raises(BiAuthFailed, match="not re-sent"):
        client.ensure_login()
    monkeypatch.setattr("time.monotonic", lambda: later + 1)
    client.ensure_login()
    assert client.session == "tok"
    assert state["sent"] == 2


def test_cooldown_covers_relogin_but_not_other_users(rejecting) -> None:
    client, state = rejecting
    client.session = "expired"
    for _ in range(2):
        with pytest.raises(BiAuthFailed):
            client._relogin("expired")
    assert state["sent"] == 1
    with pytest.raises(BiAuthFailed):
        BiClient(host="t", port=81, user="other", password="p").ensure_login()
    assert state["sent"] == 2


def test_repeated_renames_send_a_rejected_admin_password_once(rejecting) -> None:
    """The rename pre-read logs in through a throwaway client each time."""
    admin, state = rejecting
    clients = BiClients(read=BiClient(host="t", port=81, user="r", password="p"), admin=admin)
    for _ in range(3):
        with pytest.raises(BiAdminAuthFailed):
            _rename(clients, "A", "New")
    assert state["sent"] == 1


@pytest.mark.parametrize("content", [b"[]", b'{"memo": "caf\xe9"}'], ids=["list", "cp1252"])
def test_malformed_replies_are_bi_errors(monkeypatch, content) -> None:
    """Anything else escapes the verify handlers and loses the revert data."""
    client = BiClient(host="t", port=81, user="u", password="p")
    monkeypatch.setattr(client._http, "post", lambda *a, **k: httpx.Response(200, content=content))
    with pytest.raises(BiError):
        client._post({"cmd": "clipstats"})
