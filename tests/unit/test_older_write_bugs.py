"""Write bugs found by the 2026-12-23 review that predate it, and the session
token in replies. Each test fails on 7373dfb.

Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import time

import httpx
import pytest

from bi_mcp import cli, shapers
from bi_mcp.cli import _parse_kv_args
from bi_mcp.client import BiClient, BiClients, from_env
from bi_mcp.errors import BiAdminAuthFailed, BiAuthFailed, BiBadRequest, BiError, BiUnreachable
from bi_mcp.tools import tools_explain_alert as ex
from bi_mcp.tools import tools_mutations as tm
from bi_mcp.tools.tools_alert_image import _tool_get_alert_image

TOKEN = "f00dfacef00dfacef00dfacef00dface"
_real_sleep = time.sleep


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")
    monkeypatch.setattr("time.sleep", lambda _s: _real_sleep(0.001))


class _Server:
    """Answers through the real client, so what the client does to a reply or
    an error counts too. `state` answers reads by cmd; `on_write` answers a
    write and may change `state`."""

    READS = {"camconfig": {"camera"}, "status": set(), "clipstats": {"path"}, "camlist": set()}

    def __init__(self, state: dict, on_write=None) -> None:
        self.state = state
        self.on_write = on_write or (lambda _body: {"result": "success"})
        self.writes: list[dict] = []
        self.profiles: object = []  # what a new login reports

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        fields = set(body) - {"cmd", "session"}
        if body["cmd"] in self.READS and fields <= self.READS[body["cmd"]]:
            reply = {"result": "success", "data": self.state[body["cmd"]]}
        else:
            self.writes.append(body)
            reply = self.on_write(body)
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json={"session": TOKEN, **reply})


def _clients(server, monkeypatch) -> BiClients:
    def client() -> BiClient:
        c = BiClient("h", 81, "u", "p")
        c._http = httpx.Client(base_url="http://h:81", transport=httpx.MockTransport(server))
        c.session, c.login_data = TOKEN, {"admin": True, "profiles": []}
        return c

    pair = BiClients(read=client(), admin=None)

    @contextlib.contextmanager
    def fresh():
        c = client()
        c.login_data["profiles"] = getattr(server, "profiles", [])
        yield c

    monkeypatch.setattr(pair, "fresh_admin_session", fresh)
    monkeypatch.setattr(pair, "fresh_read_session", fresh)
    return pair


CAMCONFIG = {
    "enabled": True, "audio": False, "output": False, "pause": 0, "profile": -1, "lock": 0,
}  # fmt: skip


def _camlist(online=True):
    return [{"optionValue": "X", "hidden": False, "isManRec": False, "isOnline": online}]


# --- session token ----------------------------------------------------------

WRITES = [
    pytest.param(tm._tool_set_camera, {"camera": "X", "audio": True}, id="set_camera"),
    pytest.param(tm._tool_set_profile, {"profile": 2}, id="set_profile"),
    pytest.param(tm._tool_update_record, {"path": "@1", "memo": "new"}, id="update_record"),
]


def _state() -> dict:
    return {
        "camconfig": dict(CAMCONFIG),
        "camlist": _camlist(),
        "status": {"profile": 1, "lock": "0"},
        "clipstats": {"memo": "old", "flags": 2},
    }


def _land(server: _Server, body: dict) -> None:
    """Apply a write, as Blue Iris would."""
    fields = {k: v for k, v in body.items() if k not in ("cmd", "session", "camera", "path", "mask")}
    server.state[{"update": "clipstats"}.get(body["cmd"], body["cmd"])].update(fields)


@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_raw_reply_has_no_session_token(monkeypatch, tool, args) -> None:
    server = _Server(_state())
    server.on_write = lambda body: _land(server, body) or {"result": "success"}
    out = tool(_clients(server, monkeypatch), {**args, "raw": True})
    assert out == {"result": "success"}


def test_replies_lose_the_token_in_call_and_call_raw(monkeypatch) -> None:
    c = _clients(_Server({}, lambda _b: {"result": "success"}), monkeypatch).read
    assert c.call("alertlist") == {"result": "success"}
    assert c.call_raw("trigger", camera="X") == {"result": "success"}
    assert c.session == TOKEN


def test_only_the_token_is_dropped_and_also_after_a_relogin(monkeypatch) -> None:
    replies = [
        {"result": "fail", "data": {"reason": "Invalid session"}},
        {"result": "success", "path": "@9"},
    ]
    c = _clients(_Server({}, lambda _b: replies.pop(0)), monkeypatch).read
    monkeypatch.setattr(c, "_relogin", lambda _stale: TOKEN)
    assert c.call_raw("alertlist") == {"result": "success", "path": "@9"}
    assert replies == []


def test_alert_image_error_does_not_print_the_reply(monkeypatch) -> None:
    clients = _clients(_Server({}, lambda _b: {"result": "success", "x": "reply text"}), monkeypatch)
    with pytest.raises(BiError) as e:
        _tool_get_alert_image(clients, {"camera": "X"})
    assert str(e.value) == "alertlist for X returned an unexpected payload: dict, not a list"


def test_explain_alert_error_does_not_print_the_reply(monkeypatch) -> None:
    state = {"clipstats": {"camera": "X", "date": 1766000000, "path": "@1"}, "camlist": _camlist()}
    clients = _clients(_Server(state, lambda _b: {"result": "success", "x": "reply text"}), monkeypatch)
    with pytest.raises(BiError) as e:
        ex._tool_explain_alert_chain(clients, {"path": "@1", "camera": "X"})
    assert str(e.value) == "alertlist for X returned an unexpected payload: dict, not a list"


# --- (1) no write without a readable target ----------------------------------

@pytest.mark.parametrize("op", [{"hide": True}, {"manrec": True}, {"reset": True}, {"reboot": True}])
@pytest.mark.parametrize(
    "camlist", [None, {"bad": 1}, [], [{"optionValue": "other"}]],
    ids=["none", "dict", "empty", "other-camera"],
)
def test_camera_not_in_a_readable_list_is_refused(monkeypatch, op, camlist) -> None:
    server = _Server({"camlist": camlist})
    with pytest.raises(BiBadRequest, match="Nothing was sent"):
        tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", **op})
    assert server.writes == []


@pytest.mark.parametrize(
    "op",
    [{"enable": False}, {"audio": True}, {"output": True}, {"pause": 1}, {"profile": 2}],
    ids=lambda o: next(iter(o)),
)
@pytest.mark.parametrize("camconfig", [None, [], {}], ids=["none", "list", "no-fields"])
def test_unreadable_camera_config_is_refused(monkeypatch, op, camconfig) -> None:
    server = _Server({"camlist": _camlist(), "camconfig": camconfig})
    with pytest.raises(BiError, match="Nothing was sent"):
        tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", **op})
    assert server.writes == []


@pytest.mark.parametrize("before", ["30", True, None])
def test_pause_that_is_not_a_number_is_refused(monkeypatch, before) -> None:
    server = _Server({"camlist": _camlist(), "camconfig": {**CAMCONFIG, "pause": before}})
    with pytest.raises(BiError, match="Nothing was sent"):
        tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", "pause": 1})
    assert server.writes == []


@pytest.mark.parametrize("op", [{"hide": True}, {"manrec": True}])
def test_row_without_the_old_value_is_refused(monkeypatch, op) -> None:
    server = _Server({"camlist": [{"optionValue": "X"}]})
    with pytest.raises(BiError, match="Nothing was sent"):
        tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", **op})
    assert server.writes == []


# --- (2) raw=true does not hide a change that didn't land ---------------------

PREVIOUS = {
    "set_camera": "previous=False",
    "set_profile": "profile=1, lock=0",
    "update_record": "memo='old', flags=2",
}


@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_raw_raises_when_the_change_did_not_land(monkeypatch, request, tool, args) -> None:
    server = _Server(_state())
    with pytest.raises(BiError) as e:
        tool(_clients(server, monkeypatch), {**args, "raw": True})
    assert PREVIOUS[request.node.callspec.id] in str(e.value)
    assert len(server.writes) == 1


@pytest.fixture
def short_dip_window(monkeypatch):
    clock = iter(range(0, 1000, 4))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))


@pytest.mark.usefixtures("short_dip_window")
def test_raw_reboot_is_not_an_error_when_the_dip_is_missed(monkeypatch) -> None:
    """The normal case: it goes offline after the check has ended. An error
    would invite a second power cycle."""
    server = _Server({"camlist": _camlist()})
    out = tm._tool_set_camera(
        _clients(server, monkeypatch), {"camera": "X", "reboot": True, "raw": True}
    )
    assert out == {"result": "success"}


@pytest.mark.usefixtures("short_dip_window")
def test_raw_reset_raises_when_the_dip_is_missed(monkeypatch) -> None:
    server = _Server({"camlist": _camlist()})
    with pytest.raises(BiError, match="no isOnline"):
        tm._tool_set_camera(
            _clients(server, monkeypatch), {"camera": "X", "reset": True, "raw": True}
        )


@pytest.mark.usefixtures("short_dip_window")
def test_raw_reboot_with_a_lost_reply_is_not_called_confirmed(monkeypatch) -> None:
    server = _Server({"camlist": _camlist()}, lambda _b: httpx.Response(503))
    with pytest.raises(BiError, match="unknown whether the reboot ran"):
        tm._tool_set_camera(
            _clients(server, monkeypatch), {"camera": "X", "reboot": True, "raw": True}
        )


# --- (3) bi_update_record needs the old values --------------------------------

@pytest.mark.parametrize(
    ("clipstats", "args"),
    [
        ([], {"memo": "new"}),
        ({"flags": 2}, {"memo": "new"}),
        ({"memo": "old"}, {"memo": "new"}),
        ({"memo": "old"}, {"flagged": True}),
        ({"flags": 2}, {"memo": "new", "preserve_flagged": False}),
        ({"memo": "old"}, {"flagged": True, "preserve_flagged": False}),
        ({"memo": "old"}, {"memo": "new", "preserve_flagged": False}),
        ({"flags": 2}, {"flagged": True}),
        ({"memo": 5, "flags": 2}, {"memo": "new"}),
        ({"memo": "old", "flags": "2"}, {"flagged": True}),
        ({"memo": "old", "flags": True}, {"flagged": True}),
    ],
    ids=[
        "unreadable", "no-memo", "no-flags-to-preserve", "no-flags", "no-memo-opt-out",
        "no-flags-opt-out", "no-flags-raw-semantics", "no-memo-flag-change", "memo-not-text", "flags-not-a-number", "flags-true",
    ],
)
def test_update_without_the_old_value_is_refused(monkeypatch, clipstats, args) -> None:
    server = _Server({"clipstats": clipstats})
    with pytest.raises(BiError, match="Nothing was sent"):
        tm._tool_update_record(_clients(server, monkeypatch), {"path": "@1", **args})
    assert server.writes == []


def test_a_blank_memo_is_a_readable_old_value(monkeypatch) -> None:
    server = _Server({"clipstats": {"memo": "", "flags": 0}})
    server.on_write = lambda body: _land(server, body) or {"result": "success"}
    out = tm._tool_update_record(_clients(server, monkeypatch), {"path": "@1", "memo": "new"})
    assert out["verified"] is True
    assert out["previous_memo"] == ""


# --- (4) a lost reply keeps the old values ------------------------------------

def _timeout(_body):
    raise httpx.ReadTimeout("timed out")


def _reset(_body):
    raise httpx.ReadError("reset")


LOST = {
    "garbled": lambda _b: httpx.Response(200, content=b"\xff{"),
    "not-an-object": lambda _b: httpx.Response(200, content=b"[]"),
    "503": lambda _b: httpx.Response(503),
    "timeout": _timeout,
    "connection-lost": _reset,
}


WHY = dict(
    zip(LOST.values(), ["non-JSON", "JSON list", "HTTP 503", "timed out", "ReadError"], strict=True)
)


@pytest.mark.parametrize("raw", [False, True], ids=["shaped", "raw"])
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not-landed"])
@pytest.mark.parametrize("lost", LOST.values(), ids=LOST.keys())
@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_lost_reply_keeps_the_old_values(monkeypatch, request, tool, args, lost, landed, raw) -> None:
    server = _Server(_state())

    def on_write(body):
        if landed:
            _land(server, body)
        return lost(body)

    server.on_write = on_write
    clients = _clients(server, monkeypatch)
    previous = PREVIOUS[request.node.callspec.id.split("-")[0]]
    if raw:  # there is no reply to return
        with pytest.raises(BiError) as e:
            tool(clients, {**args, "raw": True})
        assert previous in str(e.value)
        assert WHY[lost] in str(e.value)
        assert ("shows the change" in str(e.value)) is landed
    else:
        out = tool(clients, args)
        assert out["ok"] is False
        assert out["verified"] is landed
        assert "before retrying" in out["reason"]
        assert WHY[lost] in out["reason"]
        if tool is tm._tool_set_camera:
            assert out["previous"] is False
        elif tool is tm._tool_set_profile:
            assert (out["previous_profile"], out["previous_lock"]) == (1, 0)
        else:
            assert (out["previous_memo"], out["previous_flags"]) == ("old", 2)
    assert len(server.writes) == 1, "a write whose reply was lost must not be re-sent"


@pytest.mark.parametrize("write_lost", [True, False], ids=["reply-lost", "accepted"])
@pytest.mark.parametrize("raw", [False, True], ids=["shaped", "raw"])
@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_old_values_survive_a_failed_verify_read(
    monkeypatch, request, tool, args, raw, write_lost
) -> None:
    server = _Server(_state())
    answer = server.__call__

    def handler(req):
        if server.writes:  # everything after the write fails
            return httpx.Response(503)
        reply = answer(req)
        return httpx.Response(503) if server.writes and write_lost else reply

    clients = _clients(handler, monkeypatch)
    if raw:
        with pytest.raises(BiError) as e:
            tool(clients, {**args, "raw": True})
        assert PREVIOUS[request.node.callspec.id.split("-")[0]] in str(e.value)
    else:
        out = tool(clients, args)
        assert out["ok"] is not write_lost
        assert out["verified"] is False
        assert out["verify_error_kind"] == "verify_error"
        assert out.get("previous", out.get("previous_profile", out.get("previous_memo"))) in (
            False, 1, "old",
        )  # fmt: skip
    assert len(server.writes) == 1


def test_admin_retry_of_update_keeps_the_old_values_when_its_reply_is_lost(monkeypatch) -> None:
    replies = [{"result": "fail", "data": {"reason": "Access denied"}}, httpx.Response(503)]
    server = _Server(_state(), lambda _b: replies.pop(0))
    out = tm._tool_update_record(_clients(server, monkeypatch), {"path": "@1", "memo": "new"})
    assert replies == []
    assert (out["ok"], out["verified"]) == (False, False)
    assert (out["previous_memo"], out["previous_flags"]) == ("old", 2)


@pytest.mark.parametrize("status", [400, 404])
@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_write_refused_over_http_still_raises(monkeypatch, tool, args, status) -> None:
    server = _Server(_state(), lambda _b: httpx.Response(status))
    with pytest.raises(BiError, match=f"HTTP {status}"):
        tool(_clients(server, monkeypatch), args)


def test_failed_first_login_is_not_a_lost_write(monkeypatch) -> None:
    c = _clients(_Server({}, _timeout), monkeypatch).read
    c.session = None
    with pytest.raises(BiUnreachable) as e:
        tm._send_write(c.call_raw, "update", path="@1")
    assert e.value.reply_lost is False


@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_rejected_write_still_raises(monkeypatch, tool, args) -> None:
    server = _Server(_state(), lambda _b: {"result": "fail", "data": {"reason": "Bad value"}})
    with pytest.raises(BiError, match="Bad value"):
        tool(_clients(server, monkeypatch), args)


@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_write_that_never_left_still_raises(monkeypatch, tool, args) -> None:
    def refuse(_body):
        raise httpx.ConnectError("refused")

    with pytest.raises(BiUnreachable, match="Cannot connect"):
        tool(_clients(_Server(_state(), refuse), monkeypatch), args)


def test_failed_relogin_is_not_a_lost_write(monkeypatch) -> None:
    """Blue Iris refused the write for its session, so it didn't run."""

    def on_write(body):
        if body["cmd"] == "login":
            raise httpx.ReadTimeout("timed out")
        return {"result": "fail", "data": {"reason": "Invalid session"}}

    with pytest.raises(BiUnreachable, match="timed out"):
        tm._tool_set_camera(
            _clients(_Server(_state(), on_write), monkeypatch), {"camera": "X", "audio": True}
        )


# --- (5) pause says when it did not land --------------------------------------

@pytest.mark.parametrize(
    ("code", "before", "after", "lands"),
    [
        (1, 0, 30, True),
        (1, 0, 0, False),
        (1, 600, 627, True),
        (1, 600, 597, False),
        (0, 600, 0, True),
        (0, 600, 597, False),
        (-1, 0, -1, True),
        (-1, 0, 0, False),
        (-1, 600, 597, False),
        (-1, 600, -1, True),
        (-1, -1, -1, True),
        (2, -1, -1, False),
        (-1, 600, 99999, False),
        (-1, 0, 30, False),
        (1, 0, -1, False),
        (2, -1, 299, True),
        (1, 0, None, None),
        (1, 0, True, None),
    ],
)
def test_pause_is_checked(monkeypatch, code, before, after, lands) -> None:
    server = _Server({"camlist": _camlist(), "camconfig": {**CAMCONFIG, "pause": before}})

    def on_write(_body):
        server.state["camconfig"]["pause"] = after
        return {"result": "success"}

    server.on_write = on_write
    out = tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", "pause": code})
    assert out["ok"] is True
    assert out["previous"] == before
    if lands:
        assert "verified" not in out
    else:  # None: the read-back is unusable
        assert out["verified"] is False
        assert out["verify_error_kind"] == ("verify_error" if lands is None else "verify_mismatch")


def test_pause_that_landed_without_a_success_is_verified(monkeypatch) -> None:
    server = _Server({"camlist": _camlist(), "camconfig": dict(CAMCONFIG)})
    server.on_write = lambda _b: server.state["camconfig"].update(pause=30) or {}
    out = tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", "pause": 1})
    assert (out["ok"], out["verified"]) == (False, True)


# --- (6) export needs a success -----------------------------------------------

@pytest.mark.parametrize(
    "reply",
    [{"data": {"path": "@1"}}, {"data": [{"path": "@1"}]}, {"path": "@1"}],
    ids=["item", "list", "inline"],
)
@pytest.mark.parametrize("extra", [{}, {"result": "queued"}], ids=["no-result", "odd-result"])
def test_export_without_success_is_not_ok(reply, extra) -> None:
    out = shapers.shape_export_result({**extra, **reply})
    assert out["ok"] is False
    assert out["reason"] == (
        "Blue Iris did not confirm this (no 'success' in its reply). Check mode='list' "
        "before exporting again."
    )
    # Kept: a queued job's path is needed to look it up.
    assert out.get("item") == {"path": "@1"} or out.get("items") == [{"path": "@1"}]


# --- (7) one account, one wrong password --------------------------------------

def _from_env(monkeypatch, admin_user, admin_pass) -> tuple[BiClients, list]:
    for k, v in {
        "BI_HOST": "h", "BI_PORT": "81", "BI_USER": "Same", "BI_PASS": "p",
        "BI_ADMIN_USER": admin_user, "BI_ADMIN_PASS": admin_pass,
    }.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    sent = []

    def post(_self, body):
        if "response" in body:
            sent.append(body["response"])
            return {"result": "fail", "data": {"reason": "bad password"}}
        return {"result": "fail", "session": "tok"}

    monkeypatch.setattr(BiClient, "_post", post)
    return from_env(), sent


@pytest.mark.parametrize(
    ("admin_user", "admin_pass", "attempts"),
    # The login hash covers the name as typed, so another case is another login.
    [("Same", "p", 1), ("same", "p", 2), ("Same", "other", 2), ("admin", "p", 2)],
    ids=["same-account", "same-but-case", "other-password", "other-user"],
)
@pytest.mark.parametrize("first", ["admin", "read"])
def test_wrong_password_is_sent_once_per_account(
    monkeypatch, admin_user, admin_pass, attempts, first
) -> None:
    clients, sent = _from_env(monkeypatch, admin_user, admin_pass)
    order = (clients.admin, clients.read)
    for client in order if first == "admin" else order[::-1]:
        with pytest.raises(BiAuthFailed):
            client.ensure_login()
    assert len(sent) == attempts


# --- review round 1: one name, one camera ------------------------------------

ALL_OPS = [
    {"hide": True}, {"manrec": True}, {"reset": True}, {"reboot": True}, {"enable": False},
    {"audio": True}, {"output": True}, {"pause": 1}, {"profile": 2},
]  # fmt: skip


@pytest.mark.parametrize("op", ALL_OPS, ids=lambda o: next(iter(o)))
@pytest.mark.parametrize(
    "rows",
    [
        _camlist() + _camlist(),
        _camlist() + [{**_camlist()[0], "optionValue": "x"}],
        [{**_camlist()[0], "group": ["A", "B"]}],
        [{"optionValue": "other"}],
        None,
    ],
    ids=["shared-name", "same-but-case", "group", "missing", "unreadable"],
)
def test_target_must_be_exactly_one_camera(monkeypatch, op, rows) -> None:
    server = _Server({**_state(), "camlist": rows})
    with pytest.raises(BiBadRequest, match="Nothing was sent"):
        tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", **op})
    assert server.writes == []


# --- review round 1: a value of the wrong type is not a value ------------------

BAD_CAMERA = [
    ({"enable": False}, {"enabled": "yes"}),
    ({"audio": True}, {"audio": "??"}),
    ({"output": True}, {"output": 1}),
    ({"pause": 1}, {"pause": "30"}),
    ({"profile": 2}, {"profile": "x"}),
    ({"profile": 2, "lock": True}, {"lock": "zz"}),
    ({"profile": 2, "lock": True}, {"lock": None}),
]


@pytest.mark.parametrize(("op", "bad"), BAD_CAMERA)
def test_wrong_type_before_the_write_is_refused(monkeypatch, op, bad) -> None:
    server = _Server({**_state(), "camconfig": {**CAMCONFIG, **bad}})
    with pytest.raises(BiError, match="Nothing was sent"):
        tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", **op})
    assert server.writes == []


@pytest.mark.parametrize("bad", [{"profile": None}, {"profile": "1"}, {"lock": None}, {"lock": "zz"}])
@pytest.mark.parametrize("profile", [2, -1])
def test_profile_needs_a_usable_profile_and_lock(monkeypatch, profile, bad) -> None:
    server = _Server({"status": {"profile": 1, "lock": "0", **bad}})
    with pytest.raises(BiError, match="Nothing was sent"):
        tm._tool_set_profile(_clients(server, monkeypatch), {"profile": profile})
    assert server.writes == []


def _then(server, **changes):
    """After the write, reads show `changes`."""

    def on_write(_body):
        for cmd, value in changes.items():
            server.state[cmd] = value
        return {"result": "success"}

    server.on_write = on_write


@pytest.mark.parametrize("raw", [False, True], ids=["shaped", "raw"])
@pytest.mark.parametrize(
    ("tool", "args", "after"),
    [
        *[
            (tm._tool_set_camera, {"camera": "X", **op}, {"camconfig": {**CAMCONFIG, **bad}})
            for op, bad in BAD_CAMERA
        ],
        (tm._tool_set_camera, {"camera": "X", "audio": True}, {"camconfig": {}}),
        (tm._tool_set_camera, {"camera": "X", "hide": True}, {"camlist": [{"optionValue": "X"}]}),
        (tm._tool_set_camera, {"camera": "X", "manrec": True}, {"camlist": []}),
        (tm._tool_set_profile, {"profile": 2}, {"status": {"lock": "0"}}),
        (tm._tool_set_profile, {"profile": 2}, {"status": {"profile": 2}}),
        (tm._tool_set_profile, {"profile": -1}, {"status": {"profile": 1}}),
        (tm._tool_update_record, {"path": "@1", "memo": "new"}, {"clipstats": {"flags": 2}}),
        (tm._tool_update_record, {"path": "@1", "memo": "new"}, {"clipstats": {"memo": 5, "flags": 2}}),
        (tm._tool_update_record, {"path": "@1", "flagged": False}, {"clipstats": {"flags": True}}),
    ],
)
def test_unusable_read_back_gives_no_verdict(monkeypatch, tool, args, after, raw) -> None:
    server = _Server(_state())
    _then(server, **after)
    clients = _clients(server, monkeypatch)
    if raw:
        with pytest.raises(BiError, match="Previous values"):
            tool(clients, {**args, "raw": True})
        return
    out = tool(clients, args)
    assert (out["ok"], out["verified"]) == (True, False)
    assert out["verify_error_kind"] == "verify_error"
    for claim in ("did not land", "refused", "rejected", "matches previous"):
        assert claim not in out["verify_error"]


@pytest.mark.usefixtures("short_dip_window")
@pytest.mark.parametrize("op", ["reset", "reboot"])
@pytest.mark.parametrize("after", [None, [], [{"optionValue": "X"}]], ids=["none", "empty", "no-field"])
def test_unreadable_stream_state_gives_no_verdict(monkeypatch, op, after) -> None:
    server = _Server(_state())
    _then(server, camlist=after)
    clients = _clients(server, monkeypatch)
    out = tm._tool_set_camera(clients, {"camera": "X", op: True})
    assert out["verified"] is False
    assert out["verify_error_kind"] == "verify_error"
    server.state["camlist"] = _camlist()
    with pytest.raises(BiError, match="whether the camera was online"):
        tm._tool_set_camera(clients, {"camera": "X", op: True, "raw": True})


def test_read_back_text_is_not_quoted(monkeypatch) -> None:
    server = _Server(_state())
    _then(server, camconfig={**CAMCONFIG, "pause": "reply text"})
    out = tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", "pause": 1})
    assert "reply text" not in str(out)


def test_pause_mismatch_message(monkeypatch) -> None:
    out = tm._tool_set_camera(
        _clients(_Server(_state()), monkeypatch), {"camera": "X", "pause": 1}
    )
    assert out["verify_error"] == (
        "pause=1 was sent but the camera shows pause=0 (before: 0). Codes 1..10 "
        "add time, so check it before sending again."
    )


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout, httpx.PoolTimeout])
@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_write_that_timed_out_before_leaving_still_raises(monkeypatch, tool, args, exc) -> None:
    def unsent(_body):
        raise exc("no connection")

    with pytest.raises(BiUnreachable, match="timed out"):
        tool(_clients(_Server(_state(), unsent), monkeypatch), args)


# --- review round 2 -----------------------------------------------------------

@pytest.mark.parametrize("enable", [True, False])
def test_enable_also_returns_the_profile_override(monkeypatch, enable) -> None:
    """Blue Iris resets the camera's own profile and lock along with it."""
    state = {**_state(), "camconfig": {**CAMCONFIG, "enabled": not enable, "profile": 3, "lock": 1}}

    def on_write(_body):
        server.state["camconfig"] = {**CAMCONFIG, "enabled": enable}
        return {"result": "success"}

    server = _Server(state, on_write)
    out = tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", "enable": enable})
    assert (out["ok"], out["previous"], out["new"]) == (True, not enable, enable)
    assert (out["previous_profile"], out["previous_lock"]) == (3, 1)


def test_raw_enable_error_lists_the_profile_override(monkeypatch) -> None:
    state = {**_state(), "camconfig": {**CAMCONFIG, "profile": 3, "lock": 1}}
    with pytest.raises(BiError, match="Previous values: enabled=True, profile=3, lock=1"):
        tm._tool_set_camera(
            _clients(_Server(state), monkeypatch), {"camera": "X", "enable": False, "raw": True}
        )


@pytest.mark.parametrize("bad", [{"profile": None}, {"lock": "zz"}])
def test_enable_needs_a_readable_profile_override(monkeypatch, bad) -> None:
    server = _Server({**_state(), "camconfig": {**CAMCONFIG, **bad}})
    with pytest.raises(BiError, match="Nothing was sent"):
        tm._tool_set_camera(_clients(server, monkeypatch), {"camera": "X", "enable": False})
    assert server.writes == []


CAM, PROFILE, RECORD = tm._tool_set_camera, tm._tool_set_profile, tm._tool_update_record
RETRY = "Retry once Blue Iris is responsive."


@pytest.mark.parametrize(
    ("tool", "args", "state", "message"),
    [
        (CAM, {"camera": "X", "hide": True}, {"camlist": None},
         "bi_set_camera on 'X' refused: the camera list could not be read. Nothing was sent."),
        (CAM, {"camera": "X", "hide": True}, {"camlist": []},
         "bi_set_camera: camera 'X' not found in camlist. Nothing was sent. Use "
         "bi_list_cameras to verify the short name."),
        (CAM, {"camera": "X", "hide": True}, {"camlist": _camlist() * 2},
         "bi_set_camera on 'X' refused: more than one camera has that name, so the change "
         "could hit the wrong one. Nothing was sent. Rename one in the Blue Iris UI."),
        (CAM, {"camera": "X", "hide": True}, {"camlist": [{"optionValue": "X", "group": []}]},
         "bi_set_camera on 'X' refused: that is a camera group, or its entry could not be "
         "read. Nothing was sent. Pass a single camera."),
        (CAM, {"camera": "X", "audio": True}, {"camconfig": {}},
         "bi_set_camera op='audio' on 'X' refused: the current value could not be read, so "
         f"the change could not be undone. Nothing was sent. {RETRY}"),
        (PROFILE, {"profile": 2}, {"status": {}},
         "bi_set_profile refused: the current profile and lock could not be read, so the "
         f"change could be neither verified nor undone. Nothing was sent. {RETRY}"),
        (RECORD, {"path": "@1", "memo": "new"}, {"clipstats": {"memo": 1}},
         "bi_update_record on '@1' refused: clipstats gave no usable memo and flags, so the "
         f"change could not be undone. Nothing was sent. {RETRY}"),
    ],
)  # fmt: skip
def test_refusal_messages(monkeypatch, tool, args, state, message) -> None:
    server = _Server({**_state(), **state})
    with pytest.raises(BiError) as e:
        tool(_clients(server, monkeypatch), args)
    assert str(e.value) == message
    assert server.writes == []


@pytest.mark.parametrize(
    ("tool", "args", "after", "message", "previous"),
    [
        (CAM, {"camera": "X", "audio": True}, {"camconfig": {}},
         "the read-back had no usable value.", "previous=False"),
        (CAM, {"camera": "X", "hide": True}, {"camlist": []},
         "the read-back had no usable value.", "previous=False"),
        (CAM, {"camera": "X", "reboot": True}, {"camlist": []},
         "no read showed whether the camera was online after the write.", "previous=None"),
        (PROFILE, {"profile": 2}, {"status": {}},
         "the read-back had no usable profile and lock.", "profile=1, lock=0"),
        (RECORD, {"path": "@1", "memo": "new"}, {"clipstats": {}},
         "post-write clipstats had no usable memo and flags, so the change can't be confirmed.",
         "memo='old', flags=2"),
        (RECORD, {"path": "@1", "flagged": False}, {"clipstats": {"memo": "old"}},
         "post-write clipstats had no usable flags, so the change can't be confirmed.",
         "memo='old', flags=2"),
        (RECORD, {"path": "@1", "memo": "new", "preserve_flagged": False},
         {"clipstats": {"memo": "new"}},
         "post-write clipstats had no usable flags, so the change can't be confirmed.",
         "memo='old', flags=2"),
    ],
)  # fmt: skip
@pytest.mark.usefixtures("short_dip_window")
def test_unverified_messages(monkeypatch, tool, args, after, message, previous) -> None:
    server = _Server(_state())
    _then(server, **after)
    clients = _clients(server, monkeypatch)
    assert tool(clients, args)["verify_error"] == message
    server.state = _state()
    name = {CAM: "bi_set_camera", PROFILE: "bi_set_profile", RECORD: "bi_update_record"}[tool]
    with pytest.raises(BiError) as e:
        tool(clients, {**args, "raw": True})
    assert str(e.value) == (
        f"{name}: Blue Iris replied to the write, but it could not be verified: {message} "
        f"Check the current state before retrying. Previous values: {previous}."
    )


@pytest.mark.parametrize("landed", [True, False])
def test_lost_reply_messages(monkeypatch, landed) -> None:
    server = _Server(_state())
    server.on_write = lambda b: (_land(server, b) if landed else None) or httpx.Response(503)
    after = (
        "The read-back shows the change."
        if landed
        else "sent profile=2 but post-write status shows profile=1. The change may have been "
        "blocked by a schedule hold (lock=0) or refused by Blue Iris. Previous profile was 1."
    )
    with pytest.raises(BiError) as e:
        PROFILE(_clients(server, monkeypatch), {"profile": 2, "raw": True})
    assert str(e.value) == (
        "bi_set_profile: the write was sent, but its reply was lost (Blue Iris returned "
        f"HTTP 503 (0 bytes)). {after} Check the current state before retrying. Previous "
        "values: profile=1, lock=0."
    )


def test_write_tools_share_one_contract_text(monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(tm, "register_tool", lambda n, _f, description, **_k: seen.update({n: description}))
    tm.register()
    for name in ("bi_set_camera", "bi_set_profile", "bi_update_record"):
        assert tm._WRITE_CONTRACT in seen[name]
        assert "not an error" not in seen[name] and "never an error" not in seen[name]


# --- review round 3: the whole record is compared, not just what was asked ----

FLAGGED, PROTECTED, ARCHIVE, EXPORT = 2, 4, 64, 512
RECORD_CHANGES = [
    ({"memo": "new"}, "new", 0, 0),
    ({"memo": "new", "preserve_flagged": False}, "new", 0, 0),
    ({"protected": True}, "old", PROTECTED, 0),
    ({"memo": "new", "protected": True}, "new", PROTECTED, 0),
    ({"flagged": False}, "old", 0, FLAGGED),
    ({"flags": 1, "mask": 1}, "old", 1, 0),
]


@pytest.mark.parametrize("raw", [False, True], ids=["shaped", "raw"])
@pytest.mark.parametrize("before", [0, FLAGGED | ARCHIVE, PROTECTED | EXPORT])
@pytest.mark.parametrize(("args", "memo", "on", "off"), RECORD_CHANGES)
def test_only_the_exact_expected_record_is_verified(
    monkeypatch, args, memo, on, off, before, raw
) -> None:
    flags = (before | on) & ~off

    def run(after):
        server = _Server({"clipstats": {"memo": "old", "flags": before}})
        _then(server, clipstats=after)
        clients = _clients(server, monkeypatch)
        if not raw:
            return RECORD(clients, {"path": "@1", **args})["verified"]
        try:
            RECORD(clients, {"path": "@1", **args, "raw": True})
        except BiError as e:
            assert f"memo='old', flags={before}" in str(e)
            return False
        return True

    assert run({"memo": memo, "flags": flags}) is True
    # Bits nobody has named are Blue Iris's own business.
    assert run({"memo": memo, "flags": flags ^ 1024}) is True
    assert run({"memo": "", "flags": flags}) is False
    for bit in (FLAGGED, PROTECTED, ARCHIVE, EXPORT):
        allowed = bit == FLAGGED and args.get("preserve_flagged") is False
        assert run({"memo": memo, "flags": flags ^ bit}) is allowed, bit


def test_side_effect_message(monkeypatch) -> None:
    server = _Server({"clipstats": {"memo": "old", "flags": FLAGGED | ARCHIVE}})
    _then(server, clipstats={"memo": "", "flags": PROTECTED})
    out = RECORD(_clients(server, monkeypatch), {"path": "@1", "protected": True})
    assert out["verify_error_kind"] == "verify_mismatch"
    assert out["verify_error"] == (
        "Blue Iris also changed what wasn't asked for (memo, flagged True->False, "
        "archive True->False). Restore it from the previous values."
    )


# --- review round 3: raw needs a success too -----------------------------------

@pytest.mark.usefixtures("short_dip_window")
@pytest.mark.parametrize("reply", [{}, {"result": "queued"}], ids=["empty", "odd"])
@pytest.mark.parametrize(
    ("tool", "args", "after"),
    [
        *[(*w.values, "The read-back shows the change.") for w in WRITES],
        (CAM, {"camera": "X", "reboot": True},
         "No stream drop was seen, so it is unknown whether the reboot ran."),
    ],
)  # fmt: skip
def test_raw_reply_without_success_raises(monkeypatch, tool, args, after, reply) -> None:
    server = _Server(_state())
    server.on_write = lambda b: ("reboot" in b or _land(server, b)) and None or reply
    clients = _clients(server, monkeypatch)
    with pytest.raises(BiError) as e:
        tool(clients, {**args, "raw": True})
    assert f"Blue Iris did not confirm the write (no 'success' in its reply). {after} Check" in str(e.value)
    assert "Previous values: " in str(e.value)


@pytest.mark.parametrize("online", ["false", "true", 1, None])
def test_reset_needs_a_real_online_state(monkeypatch, online) -> None:
    server = _Server({"camlist": _camlist(online)})
    with pytest.raises(BiBadRequest, match="Nothing was sent"):
        CAM(_clients(server, monkeypatch), {"camera": "X", "reset": True})
    assert server.writes == []


# --- review round 4: preserve_flagged alone decides what may happen to `flagged`

FLAG_CHANGES = [
    ({}, 0),
    ({"flags": 0, "mask": 0}, 0),
    ({"flags": 2, "mask": 4}, 4),
    ({"flags": 1, "mask": 1}, 1),
    ({"protected": True}, PROTECTED),
    ({"archive": False}, ARCHIVE),
    ({"flagged": True}, FLAGGED),
    ({"flagged": False}, FLAGGED),
    ({"flags": 0, "mask": 6}, 6),
]


@pytest.mark.parametrize("keep", [None, True, False])
@pytest.mark.parametrize("before", [0, FLAGGED, FLAGGED | PROTECTED | ARCHIVE])
@pytest.mark.parametrize(("change", "mask"), FLAG_CHANGES)
def test_a_memo_write_keeps_flagged_unless_told_otherwise(
    monkeypatch, change, mask, before, keep
) -> None:
    server = _Server({"clipstats": {"memo": "old", "flags": before}})

    def on_write(body):
        """Clears flagged on a memo write unless the mask covers it. Seen live
        for a memo alone; assumed for a mask without that bit."""
        sent = body.get("mask", 0)
        flags = (before & ~sent) | (body.get("flags", 0) & sent)
        if not sent & FLAGGED:
            flags &= ~FLAGGED
        server.state["clipstats"] = {"memo": body["memo"], "flags": flags}
        return {"result": "success"}

    server.on_write = on_write
    args = {"path": "@1", "memo": "new", **change}
    if keep is not None:
        args["preserve_flagged"] = keep
    out = RECORD(_clients(server, monkeypatch), args)
    assert out["verified"] is True
    pinned = keep is not False and not mask & FLAGGED
    assert server.writes[0].get("mask", 0) == (mask | FLAGGED if pinned else mask)
    assert out.get("flagged_auto_preserved", False) is pinned
    if pinned:
        assert out["flags"] & FLAGGED == before & FLAGGED


# --- every write tool: exact arguments, one real camera -----------------------

@pytest.fixture
def write_tools(monkeypatch) -> dict:
    """The write tools as registered: what the server and the CLI both call."""
    tools = {}
    monkeypatch.setattr(tm, "register_tool", lambda name, fn, **_k: tools.update({name: fn}))
    tm.register()
    return tools


GOOD_ARGS = {
    "bi_trigger_camera": {"camera": "X"},
    "bi_set_ptz_preset": {"camera": "X", "preset": 1},
    "bi_export_clip": {"path": "@1", "startms": 0},
    "bi_set_profile": {"profile": 2},
    "bi_update_record": {"path": "@1", "memo": "new"},
    "bi_set_camera": {"camera": "X", "audio": True},
}
BAD_ARGS = [
    *[(name, {"protect": True}, "'protect' was unexpected") for name in GOOD_ARGS],
    ("bi_set_profile", {"profile": True}, "True is not of type"),
    ("bi_set_profile", {"profile": 1.5}, "1.5 is not of type"),
    ("bi_set_profile", {"profile": None}, "None is not of type"),
    ("bi_set_ptz_preset", {"preset": True}, "True is not of type"),
    ("bi_set_ptz_preset", {"preset": 2.7}, "2.7 is not of type"),
    ("bi_export_clip", {"startms": True}, "True is not of type"),
    ("bi_export_clip", {"audio": "false"}, "'false' is not of type"),
    ("bi_update_record", {"flags": True, "mask": True}, "True is not of type"),
    ("bi_set_camera", {"pause": True}, "True is not of type"),
    ("bi_trigger_camera", {"camera": 5}, "5 is not of type"),
    ("bi_trigger_camera", {"raw": "yes"}, "'yes' is not of type"),
]


def test_every_write_tool_is_covered(write_tools) -> None:
    assert set(write_tools) == set(GOOD_ARGS)


@pytest.mark.parametrize("name", GOOD_ARGS)
def test_good_arguments_are_sent(monkeypatch, write_tools, name) -> None:
    server = _Server(_state())
    write_tools[name](_clients(server, monkeypatch), GOOD_ARGS[name])
    assert len(server.writes) == 1


@pytest.mark.parametrize(("name", "bad", "why"), BAD_ARGS)
def test_bad_arguments_send_nothing(monkeypatch, write_tools, name, bad, why) -> None:
    server = _Server(_state())
    with pytest.raises(BiBadRequest) as e:
        write_tools[name](_clients(server, monkeypatch), {**GOOD_ARGS[name], **bad})
    assert str(e.value).startswith(f"{name}: ")
    assert why in str(e.value)
    assert str(e.value).endswith("Nothing was sent.")
    assert server.writes == []


def test_rename_still_gets_its_own_refusal(monkeypatch, write_tools) -> None:
    server = _Server(_state())
    with pytest.raises(BiBadRequest, match="no longer renames cameras"):
        write_tools["bi_set_camera"](
            _clients(server, monkeypatch), {"camera": "X", "rename": "Y"}
        )
    assert server.writes == []


def test_boolean_profile_is_refused_by_the_tool_itself(monkeypatch) -> None:
    server = _Server(_state())
    with pytest.raises(BiBadRequest):
        PROFILE(_clients(server, monkeypatch), {"profile": True})
    assert server.writes == []


@pytest.mark.parametrize("name", ["bi_trigger_camera", "bi_set_ptz_preset"])
@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (None, "on 'X' refused: the camera list could not be read. Nothing was sent."),
        ([], ": camera 'X' not found in camlist. Nothing was sent. Use bi_list_cameras to "
         "verify the short name."),
        (_camlist() * 2, "on 'X' refused: more than one camera has that name, so the change "
         "could hit the wrong one. Nothing was sent. Rename one in the Blue Iris UI."),
        ([{"optionValue": "X", "group": []}], "on 'X' refused: that is a camera group, or its entry could not be "
         "read. Nothing was sent. Pass a single camera."),
    ],
    ids=["unreadable", "missing", "shared-name", "group"],
)  # fmt: skip
def test_trigger_and_ptz_need_exactly_one_camera(
    monkeypatch, write_tools, name, rows, message
) -> None:
    server = _Server({"camlist": rows})
    with pytest.raises(BiBadRequest) as e:
        write_tools[name](_clients(server, monkeypatch), GOOD_ARGS[name])
    assert str(e.value) == name + (message if message.startswith(":") else f" {message}")
    assert server.writes == []


# --- second review, round 1 ---------------------------------------------------

def test_unique_profile_name_still_works(monkeypatch, write_tools) -> None:
    server = _Server(_state())
    server.on_write = lambda b: _land(server, b) or {"result": "success"}
    server.profiles = ["Inactive", "Home", "Away", "", ""]
    clients = _clients(server, monkeypatch)
    assert write_tools["bi_set_profile"](clients, {"profile": "Away"})["verified"] is True
    assert server.writes[0]["profile"] == 2


@pytest.mark.parametrize("raw", [False, True], ids=["shaped", "raw"])
@pytest.mark.parametrize("lost", LOST.values(), ids=LOST.keys())
@pytest.mark.parametrize(
    ("name", "check"),
    [
        ("bi_trigger_camera", "Look for the alert with bi_list_alerts before triggering again."),
        ("bi_set_ptz_preset", "Check bi_get_ptz_status before sending it again."),
        ("bi_export_clip", "Look for the job with mode='list' before exporting again."),
    ],
)
def test_lost_reply_without_a_previous_value_says_it_may_have_run(
    monkeypatch, write_tools, name, check, lost, raw
) -> None:
    server = _Server(_state(), lost)
    with pytest.raises(BiError) as e:
        write_tools[name](_clients(server, monkeypatch), {**GOOD_ARGS[name], "raw": raw})
    message = str(e.value)
    assert message.startswith(f"{name}: the write was sent, but its reply was lost (")
    assert WHY[lost] in message
    assert message.endswith(f"). It may have run. {check}")
    assert e.value.hint == "Don't resend it blindly: a second one may run as well."
    assert len(server.writes) == 1


@pytest.mark.parametrize("name", ["bi_trigger_camera", "bi_set_ptz_preset"])
def test_unclear_reply_says_check_first(monkeypatch, write_tools, name) -> None:
    server = _Server(_state(), lambda _b: {})
    out = write_tools[name](_clients(server, monkeypatch), GOOD_ARGS[name])
    assert out["ok"] is False
    assert out["reason"] == shapers._NO_WRITE_RESULT


@pytest.mark.parametrize(
    ("tok", "want"),
    [
        ("--memo=2024", "2024"),
        ("--memo=true", "true"),
        ("--camera=101", "101"),
        ("--preset=3", 3),
        ("--raw=true", True),
        ("--raw", True),
        ("--profile=2", "2"),
        ("--profile=true", "true"),
        ("--profile=Away", "Away"),
        ("--unknown=5", 5),
    ],
)
def test_cli_keeps_text_arguments_as_text(tok, want) -> None:
    schema = {
        "properties": {
            "memo": {"type": "string"}, "camera": {"type": "string"},
            "preset": {"type": "integer"}, "raw": {"type": "boolean"},
            "profile": {"type": ["integer", "string"]},
        }
    }  # fmt: skip
    (value,) = _parse_kv_args([tok], schema).values()
    assert value == want and type(value) is type(want)


def test_cli_passes_the_tool_schema(monkeypatch, capsys) -> None:
    # Not `from bi_mcp import tools`: test_mutation_gate leaves that name on a
    # reloaded copy, and the CLI reads this one.
    pkg = importlib.import_module("bi_mcp.tools")
    seen = {}
    schema = {"properties": {"camera": {"type": "string"}, "limit": {"type": "integer"}}}
    monkeypatch.setitem(pkg.TOOLS, "bi_fake", lambda _c, args: seen.update(args))
    monkeypatch.setitem(pkg.TOOL_SCHEMAS, "bi_fake", schema)
    monkeypatch.setattr(cli, "from_env", lambda: None)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)  # the real one has credentials
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    assert cli.cli_main(["bi_fake", "--camera=101", "--limit=5"]) == 0
    assert seen == {"camera": "101", "limit": 5}


# --- second review, round 2 ---------------------------------------------------

def test_profile_name_is_looked_up_in_a_new_login(monkeypatch, write_tools) -> None:
    """The names from the first login go stale when profiles are reordered."""
    server = _Server(_state())
    server.on_write = lambda b: _land(server, b) or {"result": "success"}
    server.profiles = ["Inactive", "Day", "Away", "Night"]
    clients = _clients(server, monkeypatch)
    clients.read.login_data["profiles"] = ["Inactive", "Day", "Night", "Away"]
    write_tools["bi_set_profile"](clients, {"profile": "Night"})
    assert server.writes[0]["profile"] == 3


@pytest.mark.parametrize("asked", ["Night", "2"])
@pytest.mark.parametrize("names", [None, [], "Night"], ids=["none", "empty", "text"])
def test_unreadable_profile_names_are_refused(monkeypatch, write_tools, names, asked) -> None:
    server = _Server(_state())
    server.profiles = names
    with pytest.raises(BiError) as e:
        write_tools["bi_set_profile"](_clients(server, monkeypatch), {"profile": asked})
    assert str(e.value) == (
        "bi_set_profile refused: the profile names could not be read. Nothing was sent. "
        f"{RETRY}"
    )
    assert server.writes == []


@pytest.mark.parametrize(("text", "code"), [("1", 1), ("-1", -1), ("0", 0), ("5m", 2)])
def test_pause_code_may_come_as_text(text, code) -> None:
    assert tm._coerce_pause(text) == code


@pytest.mark.parametrize("last", [{"error": 1}, [], None, "text"])
@pytest.mark.parametrize(
    ("op", "cmd", "stale"),
    [
        ({"hide": True}, "camlist", _camlist()),
        ({"pause": 2}, "camconfig", CAMCONFIG),
        ({"audio": True}, "camconfig", CAMCONFIG),
    ],
    ids=["hide", "pause", "audio"],
)
def test_only_the_last_read_back_is_judged(monkeypatch, op, cmd, stale, last) -> None:
    server = _Server(_state())
    reads = [stale]

    def handler(request):
        body = json.loads(request.content)
        if server.writes and body["cmd"] == cmd:
            server.state[cmd] = reads.pop(0) if reads else last
        return server(request)

    out = CAM(_clients(handler, monkeypatch), {"camera": "X", **op})
    assert (out["ok"], out["verified"]) == (True, False)
    assert out["verify_error_kind"] == "verify_error"
    assert "new" not in out


# --- second review, round 3 ---------------------------------------------------

@pytest.mark.usefixtures("short_dip_window")
@pytest.mark.parametrize("op", ALL_OPS, ids=lambda o: next(iter(o)))
def test_camera_is_read_in_a_new_session_before_the_write(monkeypatch, op) -> None:
    """The session that wrote last reads old values for 2-3 s."""
    server = _Server(_state())
    clients = _clients(server, monkeypatch)
    shared = []
    call = clients.read.call
    monkeypatch.setattr(clients.read, "call", lambda cmd, **k: shared.append(cmd) or call(cmd, **k))
    CAM(clients, {"camera": "X", **op})
    assert shared == []
    assert len(server.writes) == 1


def test_wrong_admin_password_before_the_write_names_the_admin_settings(monkeypatch) -> None:
    server = _Server(_state())
    clients = _clients(server, monkeypatch)

    @contextlib.contextmanager
    def rejected():
        c = BiClient("h", 81, "u", "p")
        monkeypatch.setattr(c, "call", lambda *_a, **_k: (_ for _ in ()).throw(BiAuthFailed("no")))
        yield c

    monkeypatch.setattr(clients, "fresh_admin_session", rejected)
    with pytest.raises(BiAdminAuthFailed):
        CAM(clients, {"camera": "X", "audio": True})
    assert server.writes == []


@pytest.mark.parametrize("data", [None, [], "text"], ids=["null", "list", "text"])
@pytest.mark.parametrize("first_step", [True, False], ids=["no-password", "password"])
def test_login_without_account_data_does_not_crash(monkeypatch, data, first_step) -> None:
    """A crash in the verify login lost the previous values of a sent write."""
    c = BiClient("h", 81, "u", "p")
    ok = {"result": "success", "session": TOKEN, "data": data}
    replies = [ok] if first_step else [{"result": "fail", "session": TOKEN}, ok]
    monkeypatch.setattr(c, "_post", lambda _body: replies.pop(0))
    assert c.ensure_login() == {}
    assert c.session == TOKEN


@pytest.mark.parametrize("text", ["1_2", " 3", "3 ", "٣", "+3", "1.0", ""])
def test_cli_converts_only_plain_numbers(text) -> None:
    schema = {"properties": {"preset": {"type": "integer"}}}
    assert _parse_kv_args([f"--preset={text}"], schema) == {"preset": text}


@pytest.mark.parametrize("argv", [["--preset=3", "--preset=4"], ["--raw", "--raw=false"]])
def test_cli_refuses_a_repeated_argument(monkeypatch, capsys, argv) -> None:
    pkg = importlib.import_module("bi_mcp.tools")
    ran = []
    monkeypatch.setitem(pkg.TOOLS, "bi_fake", lambda *_a: ran.append(1))
    monkeypatch.setitem(pkg.TOOL_SCHEMAS, "bi_fake", {})
    monkeypatch.setattr(cli, "from_env", lambda: None)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(cli, "setup_logging", lambda: None)
    assert cli.cli_main(["bi_fake", *argv]) == 1
    name = argv[0][2:].partition("=")[0]
    assert json.loads(capsys.readouterr().err)["error"] == f"--{name} is given more than once."
    assert ran == []


@pytest.mark.parametrize(
    ("named", "asked", "want"),
    [
        ({3: "3", 5: "3"}, "3", None),
        ({5: "3"}, "3", None),
        ({5: " 3 "}, "3", None),
        ({3: "3"}, "3", 3),
        ({}, "3", 3),
        ({}, " 3 ", 3),
        ({3: "3", 5: "3"}, 3, 3),  # an integer is never a name
        ({4: "-1"}, "-1", None),
        ({4: "-1"}, -1, -1),
        ({}, "-1", -1),
        ({4: "", 5: ""}, "", None),
        ({4: " "}, " ", None),
        ({4: "Away", 5: "Away"}, "Away", None),
        ({4: "Away", 5: "away"}, "Away", None),
        ({4: "Away", 5: "Away "}, "Away", None),
        ({4: "Away"}, " away", 4),
        ({4: "2024"}, "2024", 4),
        ({}, "2024", None),
        ({}, "--1", None),
        ({}, "²", None),
    ],
)
def test_profile_with_more_than_one_reading_is_never_sent(
    monkeypatch, write_tools, named, asked, want
) -> None:
    server = _Server(_state())
    server.on_write = lambda b: _land(server, b) or {"result": "success"}
    server.profiles = [named.get(i, f"P{i}") for i in range(8)]
    clients = _clients(server, monkeypatch)
    with contextlib.nullcontext() if want is not None else pytest.raises(BiBadRequest):
        write_tools["bi_set_profile"](clients, {"profile": asked})
    assert [w["profile"] for w in server.writes] == ([] if want is None else [want])


@pytest.mark.parametrize(
    ("names", "asked", "could"),
    [(["Off", "3", "Day", "Night"], "3", "[1, 3]"), (["Off", "Day"], "Away", "none")],
    ids=["ambiguous", "missing"],
)
def test_profile_text_message(names, asked, could) -> None:
    with pytest.raises(BiBadRequest) as e:
        tm._profile_from_text(asked, names)
    assert str(e.value) == (
        f"'profile' {asked!r} must mean exactly one profile, but could mean {could}. Nothing "
        "was sent. Use a name no other profile shares, or the number as an integer. "
        f"Available: {names!r}"
    )


# --- Codex review -------------------------------------------------------------

@pytest.mark.parametrize("op", ALL_OPS, ids=lambda o: next(iter(o)))
@pytest.mark.parametrize(
    "row",
    [
        {"optionValue": "X", "xsize": 2, "ysize": 2, "rects": []},
        {**_camlist()[0], "isOnline": None},
        {**_camlist()[0], "isOnline": "true"},
    ],
    ids=["group-without-its-key", "no-online-state", "text-online-state"],
)
def test_a_row_must_look_like_a_camera(monkeypatch, op, row) -> None:
    """Live, every camera has a true/false isOnline and no group does."""
    server = _Server({**_state(), "camlist": [row]})
    with pytest.raises(BiBadRequest, match="Nothing was sent"):
        CAM(_clients(server, monkeypatch), {"camera": "X", **op})
    assert server.writes == []


def test_a_null_profile_name_is_not_the_text_none() -> None:
    with pytest.raises(BiBadRequest, match="could mean none"):
        tm._profile_from_text("None", ["Off", "Day", None, 5])
    assert tm._profile_from_text("5", ["Off", "Day", None, 5]) == 5


@pytest.mark.parametrize(("tool", "args"), WRITES)
def test_a_read_without_success_authorizes_nothing(monkeypatch, tool, args) -> None:
    server = _Server(_state())

    def handler(request):
        reply = server(request)
        return httpx.Response(200, json={**json.loads(reply.content), "result": "error"})

    with pytest.raises(BiError, match="did not report success"):
        tool(_clients(handler, monkeypatch), args)
    assert server.writes == []


def test_unclear_read_message(monkeypatch) -> None:
    c = _clients(_Server({}, lambda _b: {"result": "error", "data": 1}), monkeypatch).read
    with pytest.raises(BiError) as e:
        c.call("alertlist")
    assert str(e.value) == "Blue Iris did not report success for cmd=alertlist."
    assert [f for f in tm._UPDATE_ACCESS_DENIED_FRAGMENTS if f in str(e.value)] == []


@pytest.mark.parametrize("lock", [1.8, True, "1.0", " 1", "x", None, []])
def test_lock_is_a_plain_number_or_nothing(lock) -> None:
    assert tm._lock_number(lock) is None


@pytest.mark.parametrize(("lock", "want"), [("0", 0), ("2", 2), (0, 0), (1, 1)])
def test_lock_as_blue_iris_sends_it(lock, want) -> None:
    assert tm._lock_number(lock) == want


@pytest.mark.parametrize("after", [{"protected": True}, {"archive": True}])
def test_opt_out_covers_memo_writes_only(monkeypatch, after) -> None:
    """Blue Iris clears flagged on a memo write; anywhere else it is a loss."""
    server = _Server({"clipstats": {"memo": "old", "flags": FLAGGED}})
    bit = PROTECTED if "protected" in after else ARCHIVE
    _then(server, clipstats={"memo": "old", "flags": bit})
    out = RECORD(
        _clients(server, monkeypatch), {"path": "@1", "preserve_flagged": False, **after}
    )
    assert out["verified"] is False
    assert "flagged True->False" in out["verify_error"]


@pytest.mark.parametrize(
    ("code", "seconds"),
    [(1, 30), (2, 300), (3, 1800), (4, 3600), (5, 7200), (6, 10800), (7, 18000),
     (8, 36000), (9, 86400), (10, 900)],
)  # fmt: skip
def test_pause_length_is_checked(code, seconds) -> None:
    for before in (0, 600):
        want = before + seconds
        assert tm._pause_problem(code, before, want, 0) is None
        assert tm._pause_problem(code, before, want - 23, 20) is None  # counted down
        assert tm._pause_problem(code, before, want - 23, 0) is not None
        assert tm._pause_problem(code, before, want + 60, 0) is not None
        assert tm._pause_problem(code, before, 1, 0) is not None
