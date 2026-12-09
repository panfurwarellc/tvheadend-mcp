"""Smoke tests for tvheadend-mcp — no live Tvheadend server required.

The HTTP layer is faked with an in-memory opener that serves canned
responses shaped like the real Tvheadend 4.x API, so these tests cover
config parsing, request building, response mapping, the DVR-config
uuid resolution, and the MCP tool schemas end to end.
"""

import asyncio
import json
import urllib.parse
import urllib.request

import pytest

from tvheadend_mcp.client import TvheadendClient, TvheadendConfig, TvheadendError
from tvheadend_mcp.server import build_server

DEFAULT_CFG = "4e1cfc1d1056c9f0f4cbb1466b77bb18"
MOVIES_CFG = "74812ef03d5b88753a3e519bc2585c0e"
CHAN_A = "b733b9878dad4da16ff9c531d5f5abea"
CHAN_B = "95bc11e9b39f2749b24232598b65760c"

SERVERINFO = {
    "sw_version": "4.3.0~pre+test",
    "api_version": 19,
    "name": "Tvheadend",
    "capabilities": ["caclient", "tvadapters", "libav"],
}

CHANNEL_GRID = {
    "entries": [
        {"uuid": CHAN_A, "name": "Miramax Movie Channel", "number": 2101, "enabled": True},
        {"uuid": CHAN_B, "name": "Gravitas Movies", "number": 2102, "enabled": True},
    ],
    "total": 2,
}

EPG_GRID = {
    "entries": [
        {
            "eventId": 101,
            "channelUuid": CHAN_A,
            "channelName": "Miramax Movie Channel",
            "channelNumber": 2101,
            "start": 1796784360,
            "stop": 1796792460,
            "title": "Paycheck",
            "subtitle": "",
            "summary": "A engineer has his memory erased.",
        },
        {
            "eventId": 102,
            "channelUuid": CHAN_B,
            "channelName": "Gravitas Movies",
            "channelNumber": 2102,
            "start": 1796792100,
            "stop": 1796799300,
            "title": "Donnie Darko",
            "subtitle": "",
            "summary": "A teenager is visited by a figure in a rabbit suit.",
        },
    ],
    "totalCount": 2,
}

DVR_GRID = {
    "entries": [
        {
            "uuid": "entry-upcoming",
            "enabled": True,
            "start": 1796784360,
            "stop": 1796792460,
            "channel": CHAN_A,
            "channelname": "Miramax Movie Channel",
            "title": {"eng": "Paycheck"},
            "subtitle": {"eng": ""},
            "status": "Scheduled for recording",
            "sched_status": "scheduled",
            "config_name": MOVIES_CFG,
            "filename": "",
            "errors": 0,
            "data_errors": 0,
        },
        {
            "uuid": "entry-done",
            "enabled": True,
            "start": 1796000000,
            "stop": 1796003600,
            "channel": CHAN_B,
            "channelname": "Gravitas Movies",
            "title": {"eng": "Old Movie"},
            "subtitle": {"eng": ""},
            "status": "Completed OK",
            "sched_status": "completed",
            "config_name": DEFAULT_CFG,
            "filename": "/recordings/Old Movie.ts",
            "errors": 0,
            "data_errors": 0,
        },
    ],
    "totalCount": 2,
}

CONFIG_GRID = {
    "entries": [
        {"uuid": DEFAULT_CFG, "name": "default", "profile": "p1", "storage": "/recordings"},
        {"uuid": MOVIES_CFG, "name": "movies", "profile": "p2", "storage": "/recordings/movies"},
    ],
    "total": 2,
}


class FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()
        self.status = 200

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Routes requests by path and records them for assertions."""

    def __init__(self):
        self.requests = []  # list of (method, url, body_str)

    def open(self, req, timeout=None):
        body = req.data.decode() if req.data else ""
        self.requests.append((req.get_method(), req.full_url, body))
        path = urllib.parse.urlparse(req.full_url).path
        if path == "/api/serverinfo":
            return FakeResponse(SERVERINFO)
        if path == "/api/channel/grid":
            return FakeResponse(CHANNEL_GRID)
        if path == "/api/epg/events/grid":
            return FakeResponse(EPG_GRID)
        if path == "/api/dvr/entry/grid":
            return FakeResponse(DVR_GRID)
        if path == "/api/dvr/config/grid":
            return FakeResponse(CONFIG_GRID)
        if path == "/api/dvr/entry/create":
            return FakeResponse({"uuid": "new-entry-uuid"})
        if path == "/api/idnode/delete":
            return FakeResponse({})
        raise AssertionError(f"Unexpected request path: {path}")


def make_client(opener=None, **cfg_kwargs):
    cfg = TvheadendConfig(base_url="http://tvh.test:9981", **cfg_kwargs)
    return TvheadendClient(cfg, opener=opener if opener is not None else FakeOpener())


def call_tool(mcp, name, args=None, expect_list=False):
    result = asyncio.run(mcp.call_tool(name, args or {}))
    content = result[0] if isinstance(result, tuple) else result
    texts = [c.text for c in content if getattr(c, "type", "") == "text"]
    assert texts, f"tool {name} returned no text content: {result!r}"
    # FastMCP emits one text block per item for list-returning tools.
    parsed = [json.loads(t) for t in texts]
    if expect_list:
        return parsed
    assert len(parsed) == 1, f"tool {name} returned {len(parsed)} blocks"
    return parsed[0]


# -- config -----------------------------------------------------------------


def test_config_defaults():
    cfg = TvheadendConfig.from_env({})
    assert cfg.base_url == "http://localhost:9981"
    assert cfg.username is None and cfg.password is None
    assert cfg.has_credentials is False


def test_config_from_env():
    cfg = TvheadendConfig.from_env(
        {
            "TVHEADEND_URL": "http://example.lan:9981/",
            "TVHEADEND_USER": "alice",
            "TVHEADEND_PASS": "secret",
            "TVHEADEND_TIMEOUT": "5",
        }
    )
    assert cfg.base_url == "http://example.lan:9981"  # trailing slash stripped
    assert cfg.username == "alice"
    assert cfg.timeout == 5.0
    assert cfg.has_credentials is True


def test_digest_auth_handler_only_with_credentials():
    real_plain = TvheadendClient(TvheadendConfig(base_url="http://tvh.test:9981"))
    assert not any(
        isinstance(h, urllib.request.HTTPDigestAuthHandler)
        for h in real_plain._opener.handlers
    )
    real_auth = TvheadendClient(
        TvheadendConfig(base_url="http://tvh.test:9981", username="u", password="p")
    )
    assert any(
        isinstance(h, urllib.request.HTTPDigestAuthHandler)
        for h in real_auth._opener.handlers
    )


# -- tool schemas -------------------------------------------------------------


def test_tool_schemas():
    mcp = build_server(make_client())
    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert set(by_name) == {
        "server_info",
        "list_channels",
        "search_epg",
        "list_dvr_entries",
        "list_dvr_configs",
        "create_dvr_entry",
        "delete_dvr_entry",
    }
    create_schema = by_name["create_dvr_entry"].inputSchema
    props = create_schema["properties"]
    assert {"title", "channel_uuid", "start", "stop", "config"} <= set(props)
    assert set(create_schema["required"]) == {"title", "channel_uuid", "start", "stop"}


# -- tools over the fake HTTP layer ------------------------------------------


def test_server_info_tool():
    info = call_tool(build_server(make_client()), "server_info")
    assert info["version"] == "4.3.0~pre+test"
    assert info["api_version"] == 19
    assert info["url"] == "http://tvh.test:9981"


def test_list_channels_tool():
    channels = call_tool(build_server(make_client()), "list_channels", expect_list=True)
    assert [c["name"] for c in channels] == ["Miramax Movie Channel", "Gravitas Movies"]
    assert channels[0]["uuid"] == CHAN_A
    assert channels[0]["number"] == 2101


def test_search_epg_title_filter():
    mcp = build_server(make_client())
    hits = call_tool(mcp, "search_epg", {"query": "paycheck"}, expect_list=True)
    assert len(hits) == 1
    assert hits[0]["title"] == "Paycheck"
    assert hits[0]["start"] == 1796784360
    assert hits[0]["start_iso"].startswith("2026-")
    everything = call_tool(mcp, "search_epg", {"query": ""}, expect_list=True)
    assert len(everything) == 2


def test_search_epg_channel_scope_sends_channel_param():
    opener = FakeOpener()
    mcp = build_server(make_client(opener))
    call_tool(mcp, "search_epg", {"query": "", "channel_uuid": CHAN_B}, expect_list=True)
    epg_calls = [u for (m, u, b) in opener.requests if "/api/epg/events/grid" in u]
    assert epg_calls and f"channel={CHAN_B}" in epg_calls[0]


def test_list_dvr_entries_states():
    mcp = build_server(make_client())
    upcoming = call_tool(mcp, "list_dvr_entries", {"state": "upcoming"}, expect_list=True)
    assert [e["title"] for e in upcoming] == ["Paycheck"]
    assert upcoming[0]["state"] == "upcoming"
    completed = call_tool(mcp, "list_dvr_entries", {"state": "completed"}, expect_list=True)
    assert [e["title"] for e in completed] == ["Old Movie"]
    assert completed[0]["filename"].endswith(".ts")
    assert len(call_tool(mcp, "list_dvr_entries", {"state": "all"}, expect_list=True)) == 2


def test_list_dvr_configs_tool():
    configs = call_tool(build_server(make_client()), "list_dvr_configs", expect_list=True)
    by_name = {c["name"]: c for c in configs}
    assert by_name["movies"]["uuid"] == MOVIES_CFG
    assert by_name["default"]["uuid"] == DEFAULT_CFG


def _created_conf(opener):
    creates = [
        (u, b) for (m, u, b) in opener.requests if "/api/dvr/entry/create" in u
    ]
    assert creates, "no create request was made"
    form = urllib.parse.parse_qs(creates[0][1])
    return json.loads(form["conf"][0])


def test_create_dvr_entry_resolves_config_name_to_full_uuid():
    opener = FakeOpener()
    mcp = build_server(make_client(opener))
    result = call_tool(
        mcp,
        "create_dvr_entry",
        {
            "title": "Paycheck",
            "channel_uuid": CHAN_A,
            "start": 1796784360,
            "stop": 1796792460,
            "config": "movies",
        },
    )
    assert result["uuid"] == "new-entry-uuid"
    conf = _created_conf(opener)
    assert conf["config_name"] == MOVIES_CFG  # full uuid, never the name
    assert conf["channel"] == CHAN_A
    assert conf["title"] == {"eng": "Paycheck"}
    assert conf["start"] == 1796784360 and conf["stop"] == 1796792460


def test_create_dvr_entry_short_prefix_is_resolved_not_passed_through():
    opener = FakeOpener()
    mcp = build_server(make_client(opener))
    call_tool(
        mcp,
        "create_dvr_entry",
        {
            "title": "Paycheck",
            "channel_uuid": CHAN_A,
            "start": 1796784360,
            "stop": 1796792460,
            "config": "74812ef0",  # the production trap: a bare prefix
        },
    )
    conf = _created_conf(opener)
    assert conf["config_name"] == MOVIES_CFG


def test_resolve_config_errors():
    client = make_client()
    with pytest.raises(TvheadendError):
        client.resolve_dvr_config("no-such-config")
    with pytest.raises(TvheadendError):
        # A full-length but unknown uuid must fail loudly, not fall back.
        client.resolve_dvr_config("0" * 32)


def test_create_dvr_entry_accepts_iso_times():
    opener = FakeOpener()
    mcp = build_server(make_client(opener))
    call_tool(
        mcp,
        "create_dvr_entry",
        {
            "title": "Paycheck",
            "channel_uuid": CHAN_A,
            "start": "2026-12-09T02:46:00Z",
            "stop": "2026-12-09T05:01:00Z",
        },
    )
    conf = _created_conf(opener)
    assert conf["start"] == 1796784360
    assert conf["stop"] == 1796792460
    assert "config_name" not in conf  # no config requested -> server default


def test_delete_dvr_entry_tool():
    opener = FakeOpener()
    mcp = build_server(make_client(opener))
    result = call_tool(mcp, "delete_dvr_entry", {"uuid": "entry-upcoming"})
    assert result == {"deleted": "entry-upcoming"}
    deletes = [(u, b) for (m, u, b) in opener.requests if "/api/idnode/delete" in u]
    assert deletes and "uuid=entry-upcoming" in deletes[0][1]
