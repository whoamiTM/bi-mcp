"""Write tools must not lie about, lose, or duplicate a write.

Each test reproduces a bug found reviewing the login-race fix (2026-12-23).
Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import contextlib
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from bi_mcp import client as client_mod
from bi_mcp.client import BiClient, BiClients
from bi_mcp.errors import (
    BiAuthFailed,
    BiBadRequest,
    BiError,
    BiUnreachable,
    BiVerifyUnreachable,
)
from bi_mcp.tools import tools_mutations as tm

_real_sleep = time.sleep


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")
    monkeypatch.setattr("time.sleep", lambda _s: _real_sleep(0.001))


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

    def admin_call(self, cmd, **kw):
        if cmd == "camlist" and isinstance(self.pre, dict) and "bad" not in self.pre:
            return _row(True)
        return self.pre

    def admin_call_raw(self, cmd, **kw):
        self.writes.append(kw)
        return self.reply

    @contextlib.contextmanager
    def fresh_admin_session(self):
        yield SimpleNamespace(call=self.admin_call)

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

    def fresh_read_session(self):
        return contextlib.nullcontext(self)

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


def test_update_record_unchecked_flags_are_not_verified() -> None:
    st = _Record({"memo": "new", "flags": None})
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


def test_verify_logins_share_the_cooldown(rejecting) -> None:
    """Each verify read logs in through a throwaway client."""
    admin, state = rejecting
    clients = BiClients(read=BiClient(host="t", port=81, user="r", password="p"), admin=admin)
    for _ in range(3):
        with clients.fresh_admin_session() as fresh, pytest.raises(BiAuthFailed):
            fresh.call("camlist")
    assert state["sent"] == 1


@pytest.mark.parametrize("content", [b"[]", b'{"memo": "caf\xe9"}'], ids=["list", "cp1252"])
def test_malformed_replies_are_bi_errors(monkeypatch, content) -> None:
    """Anything else escapes the verify handlers and loses the revert data."""
    client = BiClient(host="t", port=81, user="u", password="p")
    monkeypatch.setattr(client._http, "request", lambda *a, **k: httpx.Response(200, content=content))
    with pytest.raises(BiError):
        client._post({"cmd": "clipstats"})
