"""tvheadend-mcp — an MCP server that lets an AI agent run a Tvheadend DVR.

Exposes the Tvheadend HTTP API as Model Context Protocol tools:

- ``server_info``       version / API level / capabilities
- ``list_channels``     every channel (name, number, uuid)
- ``search_epg``        search the programme guide by title / channel
- ``list_dvr_entries``  upcoming, recording and completed DVR entries
- ``create_dvr_entry``  schedule a recording
- ``delete_dvr_entry``  delete a DVR entry
- ``list_dvr_configs``  DVR configuration profiles

Configuration is via environment variables only — see
:class:`tvheadend_mcp.client.TvheadendConfig`.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

from .client import TvheadendClient, TvheadendConfig, TvheadendError, localized_text

__all__ = ["build_server", "create_client", "main"]


def create_client() -> TvheadendClient:
    return TvheadendClient(TvheadendConfig.from_env())


def _iso(epoch: Any) -> Optional[str]:
    """Render a Unix epoch as an ISO-8601 UTC string (None if invalid)."""
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _to_epoch(value: Any) -> int:
    """Accept an epoch int or an ISO-8601 string and return epoch seconds."""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _channel_summary(entry: dict) -> dict:
    return {
        "name": entry.get("name", ""),
        "number": entry.get("number", 0),
        "uuid": entry.get("uuid", ""),
        "enabled": entry.get("enabled", True),
    }


def _epg_summary(entry: dict) -> dict:
    return {
        "event_id": entry.get("eventId"),
        "title": localized_text(entry.get("title")),
        "subtitle": localized_text(entry.get("subtitle")),
        "channel": entry.get("channelName", ""),
        "channel_number": entry.get("channelNumber"),
        "channel_uuid": entry.get("channelUuid", ""),
        "start": entry.get("start"),
        "start_iso": _iso(entry.get("start")),
        "stop": entry.get("stop"),
        "stop_iso": _iso(entry.get("stop")),
        "summary": localized_text(entry.get("summary") or entry.get("description")),
    }


def _dvr_state(entry: dict) -> str:
    """Bucket a DVR entry into upcoming / recording / completed / other."""
    sched = str(entry.get("sched_status", "")).lower()
    status = str(entry.get("status", "")).lower()
    if sched == "recording" or status == "recording":
        return "recording"
    if sched.startswith("completed") or status.startswith("completed") or status == "file missing":
        return "completed"
    if sched == "scheduled" or status.startswith("scheduled"):
        return "upcoming"
    return sched or status or "unknown"


def _dvr_summary(entry: dict) -> dict:
    return {
        "uuid": entry.get("uuid", ""),
        "title": localized_text(entry.get("title")),
        "subtitle": localized_text(entry.get("subtitle")),
        "channel": entry.get("channelname", ""),
        "channel_uuid": entry.get("channel", ""),
        "start": entry.get("start"),
        "start_iso": _iso(entry.get("start")),
        "stop": entry.get("stop"),
        "stop_iso": _iso(entry.get("stop")),
        "state": _dvr_state(entry),
        "status": entry.get("status", ""),
        "enabled": entry.get("enabled", True),
        "config_uuid": entry.get("config_name", ""),
        "filename": entry.get("filename", ""),
        "errors": entry.get("errors", 0),
        "data_errors": entry.get("data_errors", 0),
    }


def build_server(client: Optional[TvheadendClient] = None) -> FastMCP:
    """Build the FastMCP server. A client may be injected (used by tests)."""
    tvh = client or create_client()
    mcp = FastMCP("tvheadend-mcp")

    @mcp.tool()
    def server_info() -> dict:
        """Get the Tvheadend server version, API level and capabilities."""
        info = tvh.server_info()
        return {
            "name": info.get("name", "Tvheadend"),
            "version": info.get("sw_version", ""),
            "api_version": info.get("api_version"),
            "capabilities": info.get("capabilities", []),
            "url": tvh.config.base_url,
        }

    @mcp.tool()
    def list_channels(limit: int = 1000) -> list:
        """List all channels with their name, number and uuid.

        Use the uuid from here when searching the EPG for one channel or
        when scheduling a recording.
        """
        return [_channel_summary(c) for c in tvh.list_channels(limit=limit)]

    @mcp.tool()
    def search_epg(query: str = "", channel_uuid: str = "", limit: int = 50) -> list:
        """Search the electronic programme guide (EPG).

        ``query`` is a case-insensitive substring match on the programme
        title (empty matches everything). ``channel_uuid`` optionally
        restricts the search to one channel (see list_channels).
        Results include start/stop times as Unix epochs plus ISO-8601
        UTC — the epochs are what create_dvr_entry needs.
        """
        events = tvh.epg_events(channel_uuid=channel_uuid or None, limit=1000)
        needle = query.strip().lower()
        results = []
        for event in events:
            summary = _epg_summary(event)
            if needle and needle not in summary["title"].lower():
                continue
            results.append(summary)
            if len(results) >= max(1, limit):
                break
        return results

    @mcp.tool()
    def list_dvr_entries(state: str = "all", limit: int = 1000) -> list:
        """List DVR entries: scheduled recordings and their outcomes.

        ``state`` filters the list: "upcoming", "recording",
        "completed" or "all" (default).
        """
        entries = [_dvr_summary(e) for e in tvh.list_dvr_entries(limit=limit)]
        wanted = state.strip().lower()
        if wanted in ("upcoming", "recording", "completed"):
            entries = [e for e in entries if e["state"] == wanted]
        entries.sort(key=lambda e: e["start"] or 0)
        return entries

    @mcp.tool()
    def list_dvr_configs() -> list:
        """List the DVR configuration profiles (name + full uuid).

        A recording is created against one of these configs. Always use
        the full uuid (or the exact name) — a shortened uuid prefix is
        silently ignored by Tvheadend, which then records with the
        default config instead.
        """
        return [
            {
                "name": c.get("name", ""),
                "uuid": c.get("uuid", ""),
                "profile_uuid": c.get("profile", ""),
                "storage": c.get("storage", ""),
            }
            for c in tvh.list_dvr_configs()
        ]

    @mcp.tool()
    def create_dvr_entry(
        title: str,
        channel_uuid: str,
        start: Any,
        stop: Any,
        config: str = "",
    ) -> dict:
        """Schedule a recording on a channel.

        ``start``/``stop`` are Unix epochs (see search_epg) or ISO-8601
        strings. ``channel_uuid`` comes from list_channels / search_epg.
        ``config`` is a DVR config NAME or FULL uuid (see
        list_dvr_configs); when omitted, the TVHEADEND_DVR_CONFIG
        environment variable is used if set, otherwise Tvheadend's own
        default config. The config is always resolved to its full uuid
        before the entry is created — a partial uuid would silently
        record with the default config.
        """
        start_epoch = _to_epoch(start)
        stop_epoch = _to_epoch(stop)
        if stop_epoch <= start_epoch:
            raise TvheadendError("stop must be after start")
        conf: dict = {
            "start": start_epoch,
            "stop": stop_epoch,
            "channel": channel_uuid,
            "title": {"eng": title},
        }
        config_ref = config or os.environ.get("TVHEADEND_DVR_CONFIG", "")
        if config_ref:
            conf["config_name"] = tvh.resolve_dvr_config(config_ref)
        uuid = tvh.create_dvr_entry(conf)
        return {
            "uuid": uuid,
            "title": title,
            "channel_uuid": channel_uuid,
            "start": start_epoch,
            "start_iso": _iso(start_epoch),
            "stop": stop_epoch,
            "stop_iso": _iso(stop_epoch),
            "config_uuid": conf.get("config_name", "(server default)"),
        }

    @mcp.tool()
    def delete_dvr_entry(uuid: str) -> dict:
        """Delete a DVR entry by uuid (see list_dvr_entries).

        Deleting an upcoming entry cancels the recording. Deleting a
        completed entry removes the entry only — use Tvheadend itself
        if you also need the recorded file managed.
        """
        tvh.delete_entry(uuid)
        return {"deleted": uuid}

    return mcp


def main() -> None:
    """Console entry point: run the MCP server over stdio."""
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
