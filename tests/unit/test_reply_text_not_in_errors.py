"""Errors must not quote a Blue Iris reply: it can carry the session token.

The error text goes to the MCP client, so into transcripts and logs.
Fakes only; nothing here talks to Blue Iris.
"""

from __future__ import annotations

import traceback

import httpx
import pytest

from bi_mcp.client import BiClient
from bi_mcp.errors import BiBadRequest, BiError

TOKEN = "f00dfacef00dfacef00dfacef00dface"


def _client(status: int, body: bytes) -> BiClient:
    c = BiClient("h", 81, "u", "p")
    c._http = httpx.Client(
        base_url="http://h:81",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                status, content=body, headers={"content-type": "text/plain"}
            )
        ),
    )
    return c


def _assert_clean(exc: BaseException, status: int, body: bytes) -> None:
    shown = "".join(traceback.format_exception(exc)) + str(getattr(exc, "hint", ""))
    assert TOKEN not in shown
    # Still enough to diagnose with.
    assert f"HTTP {status}" in str(exc)
    assert "text/plain" in str(exc)
    assert f"{len(body)} bytes" in str(exc)


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (200, b'{"session":"%s", oops' % TOKEN.encode(), BiError),
        (200, b'{"session":"%s","n":"\xe9"}' % TOKEN.encode(), BiError),
        (200, b'["%s"]' % TOKEN.encode(), BiError),
        (503, b"busy session=%s" % TOKEN.encode(), BiError),
        (400, b"bad session=%s" % TOKEN.encode(), BiBadRequest),
    ],
    ids=["bad-json", "not-utf8", "not-an-object", "5xx", "4xx"],
)
def test_json_reply_text_is_not_quoted(status, body, kind) -> None:
    with pytest.raises(kind) as e:
        _client(status, body)._post({"cmd": "login"})
    _assert_clean(e.value, status, body)


@pytest.mark.parametrize("status", [403, 500], ids=["denied-after-relogin", "other"])
def test_image_reply_text_is_not_quoted(monkeypatch, status) -> None:
    body = b"session=%s" % TOKEN.encode()
    c = _client(status, body)
    c.session = TOKEN
    monkeypatch.setattr(c, "_relogin", lambda _stale: TOKEN)
    with pytest.raises(BiBadRequest) as e:
        c.get_bytes("/image/cam")
    _assert_clean(e.value, status, body)
