"""Errors must not quote a Blue Iris reply: it can carry the session token.

The error text goes to the MCP client, so into transcripts and logs. Messages
are compared whole, so any quoted part of a reply fails, not just the token.
Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import traceback

import httpx
import pytest

from bi_mcp.client import BiClient
from bi_mcp.errors import BiBadRequest, BiError, BiNotFound, BiUnreachable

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


def _reply(status: int, body: bytes, ctype: str | None = "text/plain") -> httpx.Response:
    headers = {"content-type": ctype} if ctype else {}
    return httpx.Response(status, content=body, headers=headers)


def _assert_message(exc: BaseException, expected: str) -> None:
    assert str(exc) == expected
    # The chained cause is printed too when this escapes as a traceback.
    assert TOKEN not in "".join(traceback.format_exception(exc))


def _decode_error(body: bytes) -> str:
    with pytest.raises(ValueError) as e:
        json.loads(body)
    return str(e.value)


@pytest.mark.parametrize(
    "body",
    [
        b'{"session":"%s", oops' % TOKEN.encode(),
        b'{"session":"%s","n":"\xe9"}' % TOKEN.encode(),
    ],
    ids=["bad-json", "not-utf8"],
)
def test_unparseable_reply(body) -> None:
    with pytest.raises(BiError) as e:
        _client(_reply(200, body, "text/html"))._post({"cmd": "login"})
    _assert_message(
        e.value,
        f"Blue Iris returned non-JSON: HTTP 200 (text/html, {len(body)} bytes): "
        f"{_decode_error(body)}",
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
        f"Blue Iris returned an unexpected reply: HTTP 200 (text/plain, {len(body)} bytes), "
        f"JSON {kind}",
    )


@pytest.mark.parametrize(("status", "kind"), [(503, BiError), (400, BiBadRequest)])
def test_http_error_on_json(status, kind) -> None:
    # No content type, and a two-byte character: the length is in bytes.
    body = f"é session={TOKEN}".encode()
    with pytest.raises(kind) as e:
        _client(_reply(status, body, None))._post({"cmd": "login"})
    _assert_message(
        e.value, f"Blue Iris returned HTTP {status} (no content type, {len(body)} bytes)"
    )


@pytest.mark.parametrize("status", [401, 403])
def test_image_still_denied_after_relogin(monkeypatch, status) -> None:
    body = f"session={TOKEN}".encode()
    c = _client(_reply(401, b"first", "text/html"), _reply(status, body))
    c.session = TOKEN
    monkeypatch.setattr(c, "_relogin", lambda _stale: TOKEN)
    with pytest.raises(BiBadRequest) as e:
        c.get_bytes("/image/cam")
    # Describes the second reply, not the first.
    _assert_message(
        e.value,
        f"Blue Iris returned HTTP {status} (text/plain, {len(body)} bytes) "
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
        e.value, f"Blue Iris returned HTTP {status} (text/plain, {len(body)} bytes) on /image/cam"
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
