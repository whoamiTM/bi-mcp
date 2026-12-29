"""Bugs found comparing the tools with the Blue Iris manual, and with a live
server during its daily database compact (2026-12-29)."""

from __future__ import annotations

import contextlib
import json
import re
import time
from types import SimpleNamespace

import pytest

from bi_mcp import reg
from bi_mcp.errors import BiAdminRequired, BiError, BiUnreachable
from bi_mcp.tools import (
    tools_alert_image,
    tools_alerts,
    tools_cameras,
    tools_clips,
    tools_explain_alert,
    tools_mutations,
    tools_timeline,
)

BARE = {"result": "success"}
BUSY = {"clipprocess": "Verifying 95%\r\r13171294430 bytes"}
IDLE = {"clipprocess": "-"}


class _Client:
    """Answers each cmd from `replies`; an exception there is raised."""

    def __init__(self, **replies):
        self.replies = {"camlist": [{"optionValue": "Yard"}], **replies}
        self.sent: list[tuple[str, dict]] = []

    def call(self, cmd, **kw):
        self.sent.append((cmd, kw))
        reply = self.replies[cmd]
        if isinstance(reply, Exception):
            raise reply
        return reply

    admin_call = call
    admin = object()

    def resolve_admin(self):
        return object()


# --- the database is being compacted: no data is not "nothing there" --------


def _explain_still(client):
    client.replies["clipstats"] = {"camera": "Yard", "date": int(time.time()), "path": "@1.jpg", "alertmsec": 0}
    return tools_explain_alert._tool_explain_alert_chain(client, {"camera": "Yard", "path": "@1.jpg"})


_READS = {
    "alerts": lambda c: tools_alerts._tool_list_alerts(c, {"camera": "Yard"}),
    "alerts-raw": lambda c: tools_alerts._tool_list_alerts(c, {"camera": "Yard", "raw": True}),
    "clips": lambda c: tools_clips._tool_list_clips(c, {"camera": "Yard"}),
    "clips-raw": lambda c: tools_clips._tool_list_clips(c, {"camera": "Yard", "raw": True}),
    "image": lambda c: tools_alert_image._tool_get_alert_image(c, {"camera": "Yard"}),
    "explain": _explain_still,
}


@pytest.mark.parametrize("read", _READS)
def test_busy_database_is_not_an_empty_list(read):
    client = _Client(alertlist=BARE, cliplist=BARE, status=BUSY)
    with pytest.raises(BiError, match=r"clip database is busy \(Verifying 95%") as e:
        _READS[read](client)
    assert "does not show that there is nothing" in str(e.value)


def test_busy_database_explains_a_timeline_timeout():
    client = _Client(timeline=BiUnreachable("timed out"), status=BUSY)
    with pytest.raises(BiError, match="clip database is busy"):
        tools_timeline._tool_get_timeline(client, {"camera": "Yard"})


@pytest.mark.parametrize("status", [IDLE, BiUnreachable("down")], ids=["idle", "down"])
def test_other_timeline_timeouts_stay_unreachable(status):
    client = _Client(timeline=BiUnreachable("timed out"), status=status)
    with pytest.raises(BiUnreachable, match="timed out"):
        tools_timeline._tool_get_timeline(client, {"camera": "Yard"})


def test_idle_database_with_no_data_is_an_empty_list():
    client = _Client(alertlist=BARE, cliplist=BARE, status=IDLE)
    assert _READS["alerts"](client) == []
    assert _READS["clips"](client) == []


def test_a_list_does_not_ask_for_the_status():
    client = _Client(alertlist=[], cliplist=[], status=BUSY)
    assert (_READS["alerts"](client), _READS["clips"](client)) == ([], [])
    assert [cmd for cmd, _ in client.sent] == ["alertlist", "cliplist"]


# --- timeline positions as times --------------------------------------------


@pytest.mark.parametrize(("msecpp", "x"), [(None, 1068), (60000, 17)])
def test_timeline_gives_times(msecpp, x):
    reply = {"alerts": [{"x1": x, "x2": x + 1, "record": "@5"}], "clips": [{"x1": -10, "x2": 2, "track": 0}]}
    args = {"camera": "Yard", "startdate": 1_790_000_000, **({"msecpp": msecpp} if msecpp else {})}
    client = _Client(timeline=reply)
    out = tools_timeline._tool_get_timeline(client, args)
    scale = msecpp or 1000
    assert client.sent[-1][1]["msecpp"] == scale

    def iso(pos):
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(1_790_000_000 + pos * scale // 1000))

    assert out["alerts"][0] == {"x1": x, "x2": x + 1, "record": "@5", "start": iso(x), "end": iso(x + 1)}
    assert (out["clips"][0]["start"], out["clips"][0]["end"]) == (iso(-10), iso(2))
    assert "start" not in reply["alerts"][0]
    assert tools_timeline._tool_get_timeline(client, {**args, "raw": True}) == reply


# --- a password in the stream address ---------------------------------------


@pytest.mark.parametrize("raw", [False, True])
@pytest.mark.parametrize(
    "path", ["/snap.cgi?usr=admin&pwd=HUNTER2", "/user=admin_password=HUNTER2_channel=1", "rtsp://admin:HUNTER2@cam/1"]
)
def test_camera_config_hides_a_password_in_the_address(raw, path):
    client = _Client(camconfig={"ippath": path, "subpath": path, "audio": True})
    out = tools_cameras._tool_get_camera_config(client, {"short": "Yard", "raw": raw})
    assert "HUNTER2" not in json.dumps(out)
    assert out["audio"] is True


def test_camera_config_keeps_an_ordinary_address():
    path = "/cam/realmonitor?channel=1&subtype=0&unicast=true&proto=Onvif"
    out = tools_cameras._tool_get_camera_config(_Client(camconfig={"ippath": path}), {"short": "Yard"})
    assert out["ippath"] == path


# --- changing the profile without an admin login ----------------------------


class _NoAdmin:
    def __init__(self, changeprofile):
        self.login_data = {"admin": False, "changeprofile": changeprofile, "profiles": ["Inactive", "Day", "Night"]}
        self.state = {"profile": 1, "lock": 0}
        self.writes: list[tuple[str, dict]] = []

    def resolve_admin(self):
        return None

    def call_raw(self, cmd, **kw):
        self.writes.append((cmd, kw))
        self.state = {"profile": kw["profile"], "lock": 2}
        return BARE

    @contextlib.contextmanager
    def fresh_read_session(self):
        yield SimpleNamespace(call=lambda _cmd: self.state, ensure_login=lambda: self.login_data)

    def verify_call(self, fresh, cmd):
        return fresh.call(cmd)


@pytest.mark.parametrize("profile", [2, "night"])
def test_set_profile_without_admin_uses_the_profile_permission(monkeypatch, profile):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")
    client = _NoAdmin(True)
    out = tools_mutations._tool_set_profile(client, {"profile": profile})
    assert client.writes == [("status", {"profile": 2})]
    assert (out["verified"], out["profile"], out["previous_profile"]) == (True, 2, 1)


@pytest.mark.parametrize("changeprofile", [False, None])
def test_set_profile_needs_admin_or_the_permission(monkeypatch, changeprofile):
    monkeypatch.setenv("BI_MCP_ALLOW_MUTATIONS", "1")
    client = _NoAdmin(changeprofile)
    with pytest.raises(BiAdminRequired, match="Profile/Schedule changes"):
        tools_mutations._tool_set_profile(client, {"profile": 2})
    assert client.writes == []


# --- set_camera's raw reply carries the same address ------------------------


def test_set_camera_raw_hides_a_password_in_the_address():
    reply = {"result": "success", "data": {"ippath": "/a?pwd=HUNTER2", "audio": True}}
    out = tools_mutations._raw_reply("bi_set_camera", reply, None, None, "x")
    assert "HUNTER2" not in json.dumps(out)
    assert out["data"]["audio"] is True
    assert "HUNTER2" in json.dumps(reply)


# --- in a stream address, only known-harmless values are shown --------------

_LEAKS = [
    "/videostream.cgi?loginuse=admin&loginpas=HUNTER2",
    "/v.cgi?user=a&psw=HUNTER2",
    "/s?u=a&p=HUNTER2",
    "/s?channel=1&P=HUNTER2&subtype=0",
    "/user=admin_password=HUNTER2_channel=1_stream=0.sdp",
    "/s?channel=1_psw=HUNTER2",
    "/s?channel=1%26psw=HUNTER2",
    "/s;x=HUNTER2",
    "rtsp://admin:HUNTER2@10.0.0.1/live",
    "/admin:HUNTER2@/live",
    "/s?HUNTER2",
    "/s?HUNTER2=",
    "/s?p=a&HUNTER2=b",
    "/s?p=a/channel=HUNTER2",
    "/s?p=a?HUNTER2/b",
    "/s?channel=1/HUNTER2",
    "/s?channel=admin:HUNTER2",
    "/{}:HUNTER2/live".format("password"),
    "/admin:HUNTER2/live",
    "/webhook/HUNTER2",
    "/bot1:HUNTER2/x",
    "/s?channel=1&token=a&subtype=HUNTER2",
]


@pytest.mark.parametrize("path", _LEAKS)
def test_address_values_are_hidden_unless_known_harmless(path):
    assert "HUNTER2" not in json.dumps(reg.hide_address_secrets({"ippath": path, "subpath": path}))
    for name in ("ip_path", "ip_subpath", "ip_apath", "ptz_page", "image_page", "events_page", "uri"):
        assert "HUNTER2" not in json.dumps(reg._hide_secrets({name: path}, "Yard"))


@pytest.mark.parametrize(
    "path",
    [
        "/cam/realmonitor?channel=1&subtype=0&unicast=true&proto=Onvif",
        "/h264_ulaw.sdp",
        "/Streaming/Channels/101?transportmode=unicast",
        "/axis-media/media.amp?videocodec=h264&resolution=1920x1080&fps=15",
        "",
    ],
)
def test_ordinary_addresses_are_shown(path):
    assert reg.hide_address_secrets({"ippath": path})["ippath"] == path
    assert reg._hide_secrets({"ip_path": path}, "Yard")["ip_path"] == path


def test_hidden_address_keeps_the_harmless_start():
    out = reg.hide_address_secrets({"ippath": "/s?channel=1&p=HUNTER2&subtype=0"})["ippath"]
    assert re.fullmatch(r"/s\?channel=1&\(hidden #[0-9a-f]{12}\)", out)
