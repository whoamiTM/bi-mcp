"""Errors must not quote a Blue Iris reply: it can carry the session token.

The error text goes to the MCP client, so into transcripts and logs. Messages
are compared whole, so any quoted part of a reply fails, not just the token.
Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import ast
import contextlib
import json
import socket
import threading
import traceback
from pathlib import Path

import httpx
import pytest

from bi_mcp import client as client_mod
from bi_mcp.client import BiClient, BiClients
from bi_mcp.errors import BiBadRequest, BiError, BiNotFound, BiUnreachable
from bi_mcp.tools.tools_cameras import (
    _CAMCONFIG_FALLBACK_FRAGMENTS,
    _tool_get_camera_config,
)
from bi_mcp.tools.tools_mutations import (
    _CLIPSTATS_NOT_A_CLIP_FRAGMENTS,
    _UPDATE_ACCESS_DENIED_FRAGMENTS,
)

TOKEN = "f00dfacef00dfacef00dfacef00dface"


def _client(*replies: httpx.Response) -> BiClient:
    """Serves `replies` in order."""
    left = list(replies)
    c = BiClient("h", 81, "u", "p")
    c._http = httpx.Client(
        base_url="http://h:81",
        transport=httpx.MockTransport(lambda _req: left.pop(0)),
    )
    return c


# Every phrase a tool looks for in Blue Iris's own failure reasons.
REASONS = (
    *_CAMCONFIG_FALLBACK_FRAGMENTS,
    *_CLIPSTATS_NOT_A_CLIP_FRAGMENTS,
    *_UPDATE_ACCESS_DENIED_FRAGMENTS,
)


def _reply(status: int, body: bytes) -> httpx.Response:
    """The header holds the token and every reason too: no part of a reply,
    not just its body, may reach an error."""
    ctype = f"text/plain; x={TOKEN} {' '.join(REASONS)}"
    return httpx.Response(status, content=body, headers={"content-type": ctype})


def _assert_message(exc: BiError, expected: str) -> None:
    assert str(exc) == expected
    # The chained cause is printed too when this escapes as a traceback.
    assert TOKEN not in "".join(traceback.format_exception(exc))
    # What the MCP client gets, hint included.
    assert TOKEN not in str(exc.to_dict())


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b'{"session":"%s", oops' % TOKEN.encode(), "JSONDecodeError"),
        (b'{"session":"%s","n":"\xe9"}' % TOKEN.encode(), "UnicodeDecodeError"),
    ],
    ids=["bad-json", "not-utf8"],
)
def test_unparseable_reply(body, error) -> None:
    with pytest.raises(BiError) as e:
        _client(_reply(200, body))._post({"cmd": "login"})
    _assert_message(
        e.value,
        f"Blue Iris returned non-JSON: HTTP 200 ({len(body)} bytes): {error}",
    )


@pytest.mark.parametrize(
    ("value", "kind"), [([TOKEN], "list"), (TOKEN, "str")], ids=["list", "str"]
)
def test_reply_that_is_not_an_object(value, kind) -> None:
    body = json.dumps(value).encode()
    with pytest.raises(BiError) as e:
        _client(_reply(200, body))._post({"cmd": "login"})
    _assert_message(
        e.value,
        f"Blue Iris returned an unexpected reply: HTTP 200 ({len(body)} bytes), "
        f"JSON {kind}",
    )


@pytest.mark.parametrize(("status", "kind"), [(503, BiError), (400, BiBadRequest)])
def test_http_error_on_json(status, kind) -> None:
    # A two-byte character: the length is in bytes.
    body = f"é session={TOKEN}".encode()
    with pytest.raises(kind) as e:
        _client(_reply(status, body))._post({"cmd": "login"})
    _assert_message(
        e.value, f"Blue Iris returned HTTP {status} ({len(body)} bytes)"
    )


@pytest.mark.parametrize("status", [401, 403])
def test_image_still_denied_after_relogin(monkeypatch, status) -> None:
    body = f"session={TOKEN}".encode()
    c = _client(_reply(401, b"first"), _reply(status, body))
    c.session = TOKEN
    monkeypatch.setattr(c, "_relogin", lambda _stale: TOKEN)
    with pytest.raises(BiBadRequest) as e:
        c.get_bytes("/image/cam")
    # Describes the second reply, not the first.
    _assert_message(
        e.value,
        f"Blue Iris returned HTTP {status} ({len(body)} bytes) "
        "on /image/cam after re-login",
    )


@pytest.mark.parametrize("status", [400, 500])
def test_image_http_error(status) -> None:
    body = f"session={TOKEN}".encode()
    c = _client(_reply(status, body))
    c.session = TOKEN
    with pytest.raises(BiBadRequest) as e:
        c.get_bytes("/image/cam")
    _assert_message(
        e.value, f"Blue Iris returned HTTP {status} ({len(body)} bytes) on /image/cam"
    )


def test_not_found_on_json() -> None:
    with pytest.raises(BiNotFound) as e:
        _client(_reply(404, TOKEN.encode()))._post({"cmd": "login"})
    _assert_message(e.value, "Blue Iris HTTP 404 on /json — is the web server enabled?")


def test_image_not_found() -> None:
    c = _client(_reply(404, TOKEN.encode()))
    c.session = TOKEN
    with pytest.raises(BiNotFound) as e:
        c.get_bytes("/image/cam")
    _assert_message(e.value, "Blue Iris HTTP 404 on /image/cam")


@contextlib.contextmanager
def _raw_server(reply: bytes):
    """Sends `reply` as is. MockTransport skips the HTTP parser, whose errors
    quote the bytes they reject."""
    with socket.create_server(("127.0.0.1", 0)) as srv:
        srv.settimeout(5)

        def serve() -> None:
            conn, _ = srv.accept()
            with conn:
                conn.recv(65536)
                conn.sendall(reply)

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        yield srv.getsockname()[1]
        t.join(5)


@pytest.mark.parametrize("path", ["json", "image"])
@pytest.mark.parametrize(
    "reply",
    [
        b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n{"session":"%s"}\r\n',
        b'{"session":"%s"}\r\n\r\n',
        b"HTTP/1.1 200 OK\r\nbad header %s\r\n\r\n",
    ],
    ids=["bad-chunk", "no-status-line", "bad-header"],
)
def test_reply_that_is_not_valid_http(reply, path) -> None:
    with _raw_server(reply % TOKEN.encode()) as port:
        c = BiClient("127.0.0.1", port, "u", "p")
        c.session = TOKEN
        with contextlib.closing(c), pytest.raises(BiUnreachable) as e:
            c._post({"cmd": "login"}) if path == "json" else c.get_bytes("/image/cam")
    _assert_message(e.value, "HTTP error talking to Blue Iris: RemoteProtocolError")


@pytest.mark.parametrize(
    "name", [b"Caf\xe9", b"a\x01b", b"a\\qb"], ids=["not-utf8", "control-char", "bad-escape"]
)
def test_garbled_camconfig_is_not_taken_for_missing_permission(name) -> None:
    """The decoder's wording ("Invalid control character") matched the "invalid"
    that sends bi_get_camera_config to its shallow fallback."""
    admin = _client(_reply(200, b'{"result":"success","data":{"name":"%s"}}' % name))
    read = _client(_reply(200, b'{"result":"success","data":[{"optionValue":"cam"}]}'))
    for c in (admin, read):
        c.session, c.login_data = TOKEN, {"admin": c is admin}
    with pytest.raises(BiError, match="returned non-JSON"):
        _tool_get_camera_config(BiClients(read=read, admin=admin), {"short": "cam"})


def test_errors_only_use_approved_values() -> None:
    """Catches a reply quoted in any error these methods raise, including one
    no test here triggers. Not approved: r, body, ctype, params, or a caught
    parser error."""
    approved = {
        "self.host", "self.port", "status", "path", "got",
        "_describe_reply(status, body)", "type(e).__name__", "type(reply).__name__",
    }  # fmt: skip
    tree = ast.parse(Path(client_mod.__file__).read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BiClient")
    methods = {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}
    bad, raises = [], 0

    def scan(node: ast.AST, allowed: set[str]) -> None:
        nonlocal raises
        if isinstance(node, ast.ExceptHandler) and node.type is not None:
            # No reply was read yet, so these can't quote one.
            if ast.unparse(node.type) in (
                "httpx.ConnectError",
                "(httpx.ConnectTimeout, httpx.PoolTimeout)",
                "httpx.TimeoutException",
            ):
                allowed = allowed | {"e"}
        if isinstance(node, ast.Raise) and node.exc is not None:
            raises += 1
            for arg in [*node.exc.args, *(k.value for k in node.exc.keywords)]:
                parts = arg.values if isinstance(arg, ast.JoinedStr) else [arg]
                for part in parts:
                    value = part.value if isinstance(part, ast.FormattedValue) else part
                    if not isinstance(value, ast.Constant) and ast.unparse(value) not in allowed:
                        bad.append(f"line {node.lineno}: {ast.unparse(value)}")
        for child in ast.iter_child_nodes(node):
            scan(child, allowed)

    for name in ("get_bytes", "_get_raw", "_send", "_post"):
        scan(methods[name], approved)
    assert raises >= 11
    assert bad == []


@pytest.mark.parametrize(
    ("status", "body"),
    [(200, b"garbage"), (200, b"[]"), (400, b""), (404, b""), (503, b"")],
)
def test_bad_reply_never_reads_as_a_blue_iris_reason(status, body) -> None:
    """The tools act on these phrases: they fall back to shallow data, or
    re-send a write as admin."""
    with pytest.raises(BiError) as e:
        _client(_reply(status, body))._post({"cmd": "camconfig"})
    assert [f for f in REASONS if f in str(e.value).lower()] == []


def test_image_empty_after_relogin(monkeypatch) -> None:
    c = _client(_reply(302, b""), _reply(302, b""))
    c.session = TOKEN
    monkeypatch.setattr(c, "_relogin", lambda _stale: TOKEN)
    with pytest.raises(BiError) as e:
        c.get_bytes("/image/cam")
    _assert_message(
        e.value, "Blue Iris returned an empty body (HTTP 302) on /image/cam after re-login"
    )
