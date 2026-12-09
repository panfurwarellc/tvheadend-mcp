"""Minimal Tvheadend HTTP API client (standard library only).

Wraps the Tvheadend 4.x JSON API (``/api/...``) using nothing but
:mod:`urllib`, so the only runtime dependency of this package is the MCP
SDK itself.

Configuration comes from the environment:

``TVHEADEND_URL``   Base URL of the server (default ``http://localhost:9981``)
``TVHEADEND_USER``  Username for digest auth (optional)
``TVHEADEND_PASS``  Password for digest auth (optional)
``TVHEADEND_TIMEOUT``  Per-request timeout in seconds (default ``30``)

If no username/password are configured the client talks to the server
without authentication, which is how a lot of home installs run on a
trusted LAN / localhost. If credentials *are* configured, HTTP Digest
auth is used, which is what Tvheadend expects for its API.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional

DEFAULT_URL = "http://localhost:9981"
DEFAULT_TIMEOUT = 30.0

_FULL_UUID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_HEX_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{4,31}$")


class TvheadendError(RuntimeError):
    """Raised when the Tvheadend API cannot be reached or returns an error."""


@dataclass
class TvheadendConfig:
    """Connection settings for one Tvheadend server."""

    base_url: str = DEFAULT_URL
    username: Optional[str] = None
    password: Optional[str] = None
    timeout: float = DEFAULT_TIMEOUT

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "TvheadendConfig":
        env = os.environ if env is None else env
        user = env.get("TVHEADEND_USER") or None
        password = env.get("TVHEADEND_PASS") or None
        try:
            timeout = float(env.get("TVHEADEND_TIMEOUT") or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        return cls(
            base_url=(env.get("TVHEADEND_URL") or DEFAULT_URL).rstrip("/"),
            username=user,
            password=password,
            timeout=timeout,
        )

    @property
    def has_credentials(self) -> bool:
        return bool(self.username)


class TvheadendClient:
    """Small synchronous client for the Tvheadend JSON API."""

    def __init__(self, config: Optional[TvheadendConfig] = None, opener=None):
        self.config = config or TvheadendConfig.from_env()
        self._opener = opener if opener is not None else self._build_opener()

    # -- transport ---------------------------------------------------------

    def _build_opener(self):
        handlers = []
        if self.config.has_credentials:
            password_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            password_mgr.add_password(
                None, self.config.base_url, self.config.username, self.config.password or ""
            )
            handlers.append(urllib.request.HTTPDigestAuthHandler(password_mgr))
        return urllib.request.build_opener(*handlers)

    def _request(self, method: str, path: str, params: Optional[dict] = None,
                 form: Optional[dict] = None) -> Any:
        url = self.config.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {"Accept": "application/json"}
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.config.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            hint = ""
            if exc.code in (401, 403):
                hint = (
                    " (authentication failed — check TVHEADEND_USER/TVHEADEND_PASS, "
                    "or see the digest-auth note in the README)"
                )
            raise TvheadendError(
                f"Tvheadend API {method} {path} failed: HTTP {exc.code} {exc.reason}{hint} {detail}".strip()
            ) from exc
        except urllib.error.URLError as exc:
            raise TvheadendError(
                f"Cannot reach Tvheadend at {self.config.base_url}: {exc.reason}"
            ) from exc
        if not body.strip():
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise TvheadendError(
                f"Tvheadend API {method} {path} returned non-JSON data: {body[:200]!r}"
            ) from exc

    def get(self, path: str, params: Optional[dict] = None) -> Any:
        return self._request("GET", path, params=params)

    def post_form(self, path: str, form: dict) -> Any:
        return self._request("POST", path, form=form)

    # -- API endpoints -----------------------------------------------------

    def server_info(self) -> dict:
        """GET /api/serverinfo — version, API level, capabilities."""
        return self.get("/api/serverinfo")

    def list_channels(self, limit: int = 1000) -> list:
        """GET /api/channel/grid — all channels (name, number, uuid, ...)."""
        data = self.get("/api/channel/grid", params={"start": 0, "limit": limit})
        return data.get("entries", []) if isinstance(data, dict) else []

    def epg_events(self, channel_uuid: Optional[str] = None, limit: int = 500) -> list:
        """GET /api/epg/events/grid — raw EPG event entries.

        Optionally scoped to one channel uuid. Filtering by title is done
        by the caller: server-side title filtering varies between
        Tvheadend builds, so we fetch the grid and match locally.
        """
        params: dict = {"start": 0, "limit": limit}
        if channel_uuid:
            params["channel"] = channel_uuid
        data = self.get("/api/epg/events/grid", params=params)
        return data.get("entries", []) if isinstance(data, dict) else []

    def list_dvr_entries(self, limit: int = 1000) -> list:
        """GET /api/dvr/entry/grid — DVR entries (upcoming/recording/done)."""
        data = self.get("/api/dvr/entry/grid", params={"start": 0, "limit": limit})
        return data.get("entries", []) if isinstance(data, dict) else []

    def list_dvr_configs(self) -> list:
        """GET /api/dvr/config/grid — DVR configuration profiles."""
        data = self.get("/api/dvr/config/grid", params={"start": 0, "limit": 200})
        return data.get("entries", []) if isinstance(data, dict) else []

    def resolve_dvr_config(self, name_or_id: str) -> str:
        """Resolve a DVR config name (or id) to its FULL 32-char uuid.

        WARNING — learned the hard way in production: Tvheadend's
        ``/api/dvr/entry/create`` accepts a *short prefix* of a config
        uuid without complaint, but then silently records with the
        DEFAULT config instead of the one you asked for. Never pass a
        prefix (or a bare name) to the create call: always resolve to
        the full uuid here first. This helper therefore refuses to
        return anything that is not a verified full uuid.
        """
        value = (name_or_id or "").strip()
        if not value:
            raise TvheadendError("Empty DVR config name/id")
        configs = self.list_dvr_configs()
        if _FULL_UUID_RE.match(value):
            for cfg in configs:
                if cfg.get("uuid", "").lower() == value.lower():
                    return cfg["uuid"]
            # A full-length uuid that the server doesn't know is almost
            # certainly a typo — fail loudly instead of letting the
            # server fall back to the default config.
            raise TvheadendError(
                f"DVR config uuid {value} not found on this server"
            )
        if _HEX_PREFIX_RE.match(value):
            matches = [
                cfg for cfg in configs
                if cfg.get("uuid", "").lower().startswith(value.lower())
            ]
            if len(matches) == 1:
                return matches[0]["uuid"]
            raise TvheadendError(
                f"DVR config id prefix {value!r} matches {len(matches)} configs; "
                "use the full uuid or the config name"
            )
        # Treat as a config name (exact match, case-insensitive fallback).
        for cfg in configs:
            if cfg.get("name") == value:
                return cfg["uuid"]
        lowered = value.lower()
        for cfg in configs:
            if str(cfg.get("name", "")).lower() == lowered:
                return cfg["uuid"]
        names = ", ".join(str(c.get("name")) for c in configs) or "(none)"
        raise TvheadendError(
            f"DVR config {value!r} not found. Available configs: {names}"
        )

    def create_dvr_entry(self, conf: dict) -> str:
        """POST /api/dvr/entry/create — returns the new entry uuid.

        ``conf`` must already contain the FULL config uuid under
        ``config_name`` (see :meth:`resolve_dvr_config`).
        """
        result = self.post_form(
            "/api/dvr/entry/create", {"conf": json.dumps(conf)}
        )
        uuid = result.get("uuid") if isinstance(result, dict) else None
        if not uuid:
            raise TvheadendError(
                f"Tvheadend did not return a uuid for the new DVR entry: {result!r}"
            )
        return uuid

    def delete_entry(self, uuid: str) -> None:
        """POST /api/idnode/delete — delete any idnode (e.g. a DVR entry)."""
        self.post_form("/api/idnode/delete", {"uuid": uuid})


def localized_text(value: Any) -> str:
    """Flatten a Tvheadend localized string (``{"eng": "..."}``) to text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("eng", "en", "und"):
            if value.get(key):
                return str(value[key])
        for v in value.values():
            if v:
                return str(v)
    return str(value)
