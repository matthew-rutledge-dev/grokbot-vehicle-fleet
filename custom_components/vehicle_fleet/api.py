"""Minimal async Fleet API client for the Vehicle Fleet integration.

Reads go to the regional Fleet API. Signed vehicle commands go only to the
user-configured command proxy (tesla-http-proxy). The wake call goes to the
Fleet API and is only reachable from a user-pressed button.
"""

from __future__ import annotations

import ipaddress
import json
import re
import ssl
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import aiohttp

from .sanitize import redact
from .const import (
    AUTO_DETECT_REGIONS,
    BASE_URL_PATTERN,
    HTTP_TIMEOUT,
    LOGGER,
    REGION_BASE_URLS,
    RETRY_AFTER_MAX_DIGITS,
    RETRY_AFTER_MAX_S,
    RETRY_AFTER_MIN_S,
)
from .usage import (
    CATEGORY_COMMAND,
    CATEGORY_DATA,
    CATEGORY_OTHER,
    CATEGORY_WAKE,
)

# Called with (category, HTTP status) for every response, or (category, None)
# when the request got no response. See usage.py.
UsageRecorder = Callable[[str, int | None], None]


def parse_retry_after(value: str | None, now: datetime | None = None) -> int | None:
    """Seconds from a Retry-After header, or None when it is missing or unusable.

    The header is either whole seconds ("120") or an HTTP-date. A date becomes the
    number of seconds from now, clamped to 1 minute .. 24 hours (a date in the past
    or a clock that is off cannot cause a hot loop or a days-long silence). Plain
    seconds are returned as sent (a digit string longer than 9 digits is the
    24-hour maximum); callers apply their own limits.
    """
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        # Compare by significant digits: leading zeros do not make a value long
        # ("0000000120" is 120). Python refuses to convert very long digit strings
        # (ValueError), and a value with more than 9 significant digits is far above
        # any clamp: treat it as the 24-hour maximum.
        digits = value.lstrip("0")
        if len(digits) > RETRY_AFTER_MAX_DIGITS:
            return RETRY_AFTER_MAX_S
        return int(digits) if digits else 0
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = (when - (now or datetime.now(UTC))).total_seconds()
    return int(min(max(seconds, RETRY_AFTER_MIN_S), RETRY_AFTER_MAX_S))


ERROR_EXCERPT_CHARS = 200


def error_excerpt(raw: str | None, limit: int = ERROR_EXCERPT_CHARS) -> str:
    """A short single-line excerpt of an error body, sanitised before it is cut.

    The whole body is redacted first, then cut to ``limit``: cutting first could
    split a VIN, scheme-less URL or JWT so the patterns miss the pieces.
    """
    if not raw:
        return ""
    text = redact(raw)
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _with_excerpt(message: str, excerpt: str) -> str:
    return f"{message}: {excerpt}" if excerpt else message


class FleetError(Exception):
    """Base error for Fleet API calls."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        """Store a short code, message and the HTTP status."""
        super().__init__(message)
        self.code = code
        self.status = status


class FleetAuthError(FleetError):
    """The access token was rejected (401)."""


class FleetVehicleOffline(FleetError):
    """The vehicle is asleep or offline (408 from vehicle endpoints)."""


class FleetRateLimited(FleetError):
    """HTTP 429. ``retry_after`` is seconds, when Tesla sent one."""

    def __init__(self, message: str, retry_after: int | None) -> None:
        """Store the retry hint."""
        super().__init__("rate_limited", message, 429)
        self.retry_after = retry_after


class CommandsDisabled(FleetError):
    """Read-only mode: commands are off in the options."""


# No-op reasons, scoped to the command that can return them (mirrors
# NOOP_REASONS_BY_COMMAND in mcp/vehicle-fleet/src/errors.ts). A reason not on its
# own command's list is a rejection (e.g. charge_start + "disconnected" fails).
NOOP_REASONS_BY_COMMAND: dict[str, frozenset[str]] = {
    "set_charge_limit": frozenset({"already_set"}),
    "set_charging_amps": frozenset({"already_set"}),
    "charge_start": frozenset({"is_charging", "complete", "requested"}),
    "charge_stop": frozenset({"not_charging"}),
}
# tesla-http-proxy wraps the car's reason as "car could not execute command: <reason>".
_PROXY_REASON_PREFIX = re.compile(r"^\s*car could not execute command:\s*", re.IGNORECASE)


def normalize_reason(reason: Any) -> str:
    """Strip the proxy prefix, trim and lower-case a command reason."""
    if not isinstance(reason, str):
        return ""
    return _PROXY_REASON_PREFIX.sub("", reason).strip().lower()


def check_proxy_url(url: str) -> str:
    """Return a normalized proxy URL or raise ValueError.

    https always; plain http only for loopback hosts (local proxy or tests).
    Mirrors the Node server's checkUrl.
    """
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("invalid_url")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("invalid_url")
    if parts.scheme == "http":
        host = parts.hostname
        loopback = host == "localhost"
        if not loopback:
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = False
        if not loopback:
            raise ValueError("http_not_loopback")
    return url


def build_ssl_context(ca_cert_path: str | None) -> ssl.SSLContext | None:
    """Build an SSL context trusting an extra CA (blocking; run in executor)."""
    if not ca_cert_path:
        return None
    return ssl.create_default_context(cafile=ca_cert_path)


class FleetClient:
    """Thin wrapper over aiohttp with a token getter supplied by OAuth2Session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token_getter: Callable[[], Awaitable[str]],
        base_url: str,
        *,
        commands_enabled: bool = False,
        proxy_url: str | None = None,
        proxy_ssl: ssl.SSLContext | None = None,
        usage: UsageRecorder | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._token = token_getter
        self.base_url = base_url.rstrip("/")
        self.commands_enabled = commands_enabled
        self.proxy_url = proxy_url.rstrip("/") if proxy_url else None
        self._proxy_ssl = proxy_ssl
        self._usage = usage

    def _count(self, category: str, status: int | None) -> None:
        """Count one response (or one failed request) for the local usage report."""
        if self._usage is not None:
            self._usage(category, status)

    async def _request(
        self,
        method: str,
        url: str,
        category: str,
        json: dict[str, Any] | None = None,
        ssl_ctx: ssl.SSLContext | None = None,
    ) -> Any:
        token = await self._token()
        headers = {"Authorization": f"Bearer {token}"}
        kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": aiohttp.ClientTimeout(total=HTTP_TIMEOUT.total_seconds()),
        }
        if json is not None:
            kwargs["json"] = json
        if ssl_ctx is not None:
            kwargs["ssl"] = ssl_ctx
        counted = False
        try:
            async with self._session.request(method, url, **kwargs) as resp:
                # Every response with a status counts, whatever happens to its body.
                self._count(category, resp.status)
                counted = True
                try:
                    body = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    body = None
                status = resp.status
                retry_after = resp.headers.get("Retry-After")
        except (aiohttp.ClientError, TimeoutError) as err:
            if not counted:
                self._count(category, None)
            raise FleetError("network", f"request failed: {type(err).__name__}") from err

        if status == 401:
            raise FleetAuthError("unauthorized", "token rejected", status)
        if status == 408:
            raise FleetVehicleOffline("vehicle_offline", "vehicle is offline or asleep", status)
        if status == 429:
            raise FleetRateLimited("rate limited", parse_retry_after(retry_after))
        if status >= 400:
            msg = ""
            if isinstance(body, dict):
                msg = str(body.get("error") or body.get("error_description") or "")
            raise FleetError("http_error", f"HTTP {status} {msg}".strip(), status)
        if isinstance(body, dict) and "response" in body:
            return body["response"]
        return body

    async def _get_envelope(self, url: str, category: str) -> tuple[int, Any]:
        """GET returning ``(HTTP status, body)`` without unwrapping ``response``.

        Same status mapping as ``_request``. Used where the caller wants to look at
        the whole answer, for example to recognise a shape that differs from the
        documented one.
        """
        token = await self._token()
        kwargs: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {token}"},
            "timeout": aiohttp.ClientTimeout(total=HTTP_TIMEOUT.total_seconds()),
        }
        counted = False
        try:
            async with self._session.request("GET", url, **kwargs) as resp:
                self._count(category, resp.status)
                counted = True
                # Read the text so a non-JSON error body (plain text, HTML) is kept too.
                try:
                    raw = await resp.text()
                except (aiohttp.ClientError, UnicodeDecodeError):
                    raw = ""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = None
                status = resp.status
                retry_after = resp.headers.get("Retry-After")
        except (aiohttp.ClientError, TimeoutError) as err:
            if not counted:
                self._count(category, None)
            raise FleetError("network", f"request failed: {type(err).__name__}") from err
        # Tesla's own error text: sanitised, then cut to about 200 characters.
        excerpt = error_excerpt(raw) if status >= 400 else ""
        if status == 401:
            raise FleetAuthError("unauthorized", _with_excerpt("token rejected", excerpt), status)
        if status == 408:
            raise FleetVehicleOffline(
                "vehicle_offline", _with_excerpt("vehicle is offline or asleep", excerpt), status
            )
        if status == 429:
            raise FleetRateLimited(
                _with_excerpt("rate limited", excerpt), parse_retry_after(retry_after)
            )
        if status >= 400:
            raise FleetError(
                "http_error", f"HTTP {status}: {excerpt}" if excerpt else f"HTTP {status}", status
            )
        return status, body

    # Reads -----------------------------------------------------------------

    async def vehicles(self) -> list[dict[str, Any]]:
        """GET /api/1/vehicles. Never wakes the car."""
        res = await self._request("GET", f"{self.base_url}/api/1/vehicles", CATEGORY_OTHER)
        return res if isinstance(res, list) else []

    async def vehicle(self, vin: str) -> dict[str, Any]:
        """GET /api/1/vehicles/{vin}: summary incl. state. Never wakes the car."""
        res = await self._request(
            "GET", f"{self.base_url}/api/1/vehicles/{quote(vin)}", CATEGORY_OTHER
        )
        return res if isinstance(res, dict) else {}

    async def products(self) -> list[dict[str, Any]]:
        """GET /api/1/products (vehicles and energy sites). Never wakes a car."""
        res = await self._request("GET", f"{self.base_url}/api/1/products", CATEGORY_OTHER)
        return res if isinstance(res, list) else []

    async def energy_live_status(self, site_id: str) -> dict[str, Any]:
        """GET /api/1/energy_sites/{id}/live_status (billed data). Never wakes a car.

        ``site_id`` must already be a string of digits (validated by the caller).
        """
        res = await self._request(
            "GET",
            f"{self.base_url}/api/1/energy_sites/{quote(site_id)}/live_status",
            CATEGORY_DATA,
        )
        return res if isinstance(res, dict) else {}

    async def vehicle_data(self, vin: str, endpoints: list[str]) -> dict[str, Any]:
        """GET vehicle_data (billed). Callers only use it while the car is online."""
        q = quote(";".join(endpoints), safe="")
        res = await self._request(
            "GET",
            f"{self.base_url}/api/1/vehicles/{quote(vin)}/vehicle_data?endpoints={q}",
            CATEGORY_DATA,
        )
        return res if isinstance(res, dict) else {}

    async def vehicle_data_cached(self, vin: str) -> dict[str, Any]:
        """GET vehicle_data_cached: Tesla's last known copy (billed as data).

        Never wakes the car and works while it sleeps or is offline. Holds a subset
        of charge_state, climate_state, gui_settings and vehicle_state; never
        drive_state or location. 404 = no cached data yet, 412 = not supported
        (both arrive as ``FleetError`` with that status).
        """
        res = await self._request(
            "GET",
            f"{self.base_url}/api/1/vehicles/{quote(vin)}/vehicle_data_cached",
            CATEGORY_DATA,
        )
        return res if isinstance(res, dict) else {}

    async def charger_live_status(self, site_id: str) -> dict[str, Any]:
        """GET /api/1/energy_sites/{id}/charger_live_status (billed as data).

        Live charging state and power for the site's Wall Connectors and Wall
        Boxes. Never touches a car. ``site_id`` must already be validated digits.
        """
        res = await self._request(
            "GET",
            f"{self.base_url}/api/1/energy_sites/{quote(site_id)}/charger_live_status",
            CATEGORY_DATA,
        )
        return res if isinstance(res, dict) else {}

    async def charging_history(self, vin: str, page_size: int) -> Any:
        """GET dx/charging/history for one VIN, newest first (billed as data).

        Account-level cloud read: no car is contacted and nothing wakes. Needs the
        ``vehicle_charging_cmds`` scope. 403 = scope missing, 404 = no history,
        412 = not supported (all arrive as ``FleetError`` with that status).

        Returns the whole decoded JSON body (the documented answer is
        ``{"response": {"data": [...]}}``); ``extract_history_records`` in
        ``charging_history.py`` finds the list of sessions in it.
        """
        # Only the parameters Tesla's docs list without ambiguity: the VIN filter and
        # the page. ``sortBy`` has no documented list of allowed values, and Tesla's
        # own app uses other sort names ("start_datetime"), so it is left out and the
        # sessions are sorted newest first on our side (shape_sessions).
        q = urlencode({"vin": vin, "pageNo": 1, "pageSize": page_size})
        _status, body = await self._get_envelope(
            f"{self.base_url}/api/1/dx/charging/history?{q}", CATEGORY_DATA
        )
        return body

    # Writes (user-pressed entities only) ------------------------------------

    def _require_commands(self) -> None:
        if not self.commands_enabled:
            raise CommandsDisabled("commands_disabled", "commands are off (read-only mode)")

    async def wake_up(self, vin: str) -> dict[str, Any]:
        """POST wake_up (billed as a wake). Only from the Wake button."""
        self._require_commands()
        res = await self._request(
            "POST",
            f"{self.base_url}/api/1/vehicles/{quote(vin)}/wake_up",
            CATEGORY_WAKE,
            json={},
        )
        return res if isinstance(res, dict) else {}

    async def command(self, vin: str, name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST a signed vehicle command through the configured command proxy."""
        self._require_commands()
        if not self.proxy_url:
            raise FleetError("no_proxy", "no command proxy configured")
        if not re.fullmatch(r"[a-z_]+", name):
            raise FleetError("bad_command", "invalid command name")
        res = await self._request(
            "POST",
            f"{self.proxy_url}/api/1/vehicles/{quote(vin)}/command/{name}",
            CATEGORY_COMMAND,
            json=body or {},
            ssl_ctx=self._proxy_ssl,
        )
        if isinstance(res, dict) and res.get("result") is False:
            reason = normalize_reason(res.get("reason"))
            if reason in NOOP_REASONS_BY_COMMAND.get(name, ()):
                # Already in the requested state: success, nothing changed.
                return {**res, "no_change": True, "reason": reason}
            raise FleetError("rejected", f"vehicle refused: {res.get('reason') or 'no reason given'}")
        return res if isinstance(res, dict) else {}

    async def fleet_status(self, vin: str) -> dict[str, Any]:
        """POST fleet_status (unpriced "other"). Never wakes the car.

        Returns ``paired`` and ``command_protocol_required`` (True/False/None).
        Only used before a command whose body depends on the transport.
        """
        res = await self._request(
            "POST",
            f"{self.base_url}/api/1/vehicles/fleet_status",
            CATEGORY_OTHER,
            json={"vins": [vin]},
        )
        res = res if isinstance(res, dict) else {}
        paired = res.get("key_paired_vins")
        unpaired = res.get("unpaired_vins")
        info = (res.get("vehicle_info") or {}).get(vin) or {}
        required = info.get("vehicle_command_protocol_required")
        return {
            "paired": True
            if isinstance(paired, list) and vin in paired
            else False
            if isinstance(unpaired, list) and vin in unpaired
            else None,
            "command_protocol_required": required if isinstance(required, bool) else None,
        }


async def detect_base_url(
    session: aiohttp.ClientSession,
    token_getter: Callable[[], Awaitable[str]],
    usage: UsageRecorder | None = None,
) -> tuple[str | None, str]:
    """Auto-detect the account region via /api/1/users/region (na, then eu)."""
    last: Exception | None = None
    for region in AUTO_DETECT_REGIONS:
        client = FleetClient(session, token_getter, REGION_BASE_URLS[region], usage=usage)
        try:
            res = await client._request(
                "GET", f"{client.base_url}/api/1/users/region", CATEGORY_OTHER
            )
        except FleetAuthError:
            raise
        except FleetError as err:
            last = err
            continue
        url = res.get("fleet_api_base_url") if isinstance(res, dict) else None
        if not isinstance(url, str) or not re.fullmatch(BASE_URL_PATTERN, url):
            last = FleetError("bad_region", "region endpoint returned an unexpected base URL")
            continue
        reg = res.get("region") if isinstance(res.get("region"), str) else None
        return reg, url
    LOGGER.debug("Region auto-detect failed: %s", last)
    raise last or FleetError("bad_region", "region detection failed")
