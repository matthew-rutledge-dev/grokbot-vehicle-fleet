"""Vehicle Fleet: Home Assistant integration (cloud polling, read-only by default)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from aiohttp import ClientError, ClientResponseError
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    OAuth2Session,
    async_get_config_entry_implementation,
)
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.event import async_track_time_change, async_track_utc_time_change
from homeassistant.helpers.storage import Store

from .api import (
    FleetAuthError,
    FleetClient,
    FleetError,
    build_ssl_context,
    check_proxy_url,
)
from .const import (
    CONF_BASE_URL,
    CONF_CACHED_DATA,
    CONF_CHARGER_LIVE_STATUS,
    CONF_CHARGING_HISTORY,
    CONF_COMMANDS_ENABLED,
    CONF_LOCATION,
    CONF_PROXY_CA_CERT,
    CONF_PROXY_URL,
    CONF_SCAN_INTERVAL_MIN,
    DEFAULT_SCAN_INTERVAL_MIN,
    DOMAIN,
    LOGGER,
    MAX_SCAN_INTERVAL_MIN,
    MIN_SCAN_INTERVAL_MIN,
    REGION_BASE_URLS,
    STORAGE_VERSION,
)
from .charging_history import ChargingHistoryCoordinator
from .coordinator import VehicleFleetCoordinator
from .energy import EnergySiteCoordinator, is_missing_energy_access, site_id_from_product
from .latch import LatchStore, async_clear_latches
from .usage import CountingOAuth2Implementation, UsageTracker

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.DEVICE_TRACKER,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]
# climate, cover, lock, number, select, switch and button are only imported/loaded when
# commands are on.
# Forwarding them while commands are off still imports climate.py and trips
# Home Assistant's climate deprecation warnings (removed in 2027.11).
COMMAND_PLATFORMS: frozenset[Platform] = frozenset(
    {
        Platform.BUTTON,
        Platform.CLIMATE,
        Platform.COVER,
        Platform.LOCK,
        Platform.NUMBER,
        Platform.SELECT,
        Platform.SWITCH,
    }
)


def platforms_for(commands_enabled: bool) -> list[Platform]:
    """Platforms to set up or unload. Command platforms stay unloaded while read-only."""
    if commands_enabled:
        return list(PLATFORMS)
    return [platform for platform in PLATFORMS if platform not in COMMAND_PLATFORMS]


@dataclass
class VehicleRuntime:
    """One vehicle."""

    vin: str
    coordinator: VehicleFleetCoordinator
    device: DeviceInfo
    # Charging history (None when the option is off).
    history: ChargingHistoryCoordinator | None = None


@dataclass
class EnergySiteRuntime:
    """One energy site (Wall Connector live_status)."""

    site_id: str
    coordinator: EnergySiteCoordinator


@dataclass
class VehicleFleetData:
    """Runtime data for a config entry."""

    client: FleetClient
    usage: UsageTracker
    usage_device: DeviceInfo
    commands_enabled: bool
    location: bool
    vehicles: list[VehicleRuntime] = field(default_factory=list)
    energy_sites: list[EnergySiteRuntime] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)
    # Saved 403 latches (None only for data built without setup).
    latches: LatchStore | None = None


type VehicleFleetConfigEntry = ConfigEntry[VehicleFleetData]


def parse_interval(raw: Any) -> int:
    """Poll interval in minutes: default when unparsable, clamped to [min, max]."""
    if isinstance(raw, bool):
        return DEFAULT_SCAN_INTERVAL_MIN
    try:
        minutes = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_SCAN_INTERVAL_MIN
    return min(max(minutes, MIN_SCAN_INTERVAL_MIN), MAX_SCAN_INTERVAL_MIN)


def _valid_proxy_url(raw: Any) -> str | None:
    """Re-check a stored proxy URL with the options-flow rules; None if invalid."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return check_proxy_url(raw)
    except ValueError:
        return None


async def async_setup_entry(hass: HomeAssistant, entry: VehicleFleetConfigEntry) -> bool:
    """Set up from a config entry."""
    implementation = await async_get_config_entry_implementation(hass, entry)
    usage = UsageTracker(hass, entry.entry_id)
    await usage.async_load()
    # Counts every real token refresh as "auth" usage (not billed).
    oauth = OAuth2Session(
        hass, entry, CountingOAuth2Implementation(implementation, usage.record)
    )

    async def token_getter() -> str:
        try:
            await oauth.async_ensure_token_valid()
        except ClientResponseError as err:
            # Includes HA's OAuth2TokenRequestError family (status-carrying).
            if 400 <= err.status < 500 and err.status != 429:
                raise FleetAuthError("refresh_failed", "token refresh rejected", err.status) from err
            raise FleetError("refresh_failed", "token refresh failed", err.status) from err
        except (ClientError, TimeoutError, OSError) as err:
            # No response (connection error, timeout): retry later, never a raw exception.
            raise FleetError("refresh_failed", f"token refresh failed: {type(err).__name__}") from err
        return oauth.token["access_token"]

    opts: dict[str, Any] = dict(entry.options)
    # Fail closed: only a real boolean True enables commands.
    commands_enabled = opts.get(CONF_COMMANDS_ENABLED) is True
    proxy_url = _valid_proxy_url(opts.get(CONF_PROXY_URL)) if commands_enabled else None
    if commands_enabled and proxy_url is None:
        LOGGER.warning(
            "Stored command proxy URL is missing or invalid; running read-only until it is fixed in the options"
        )
        commands_enabled = False
    raw_ca = opts.get(CONF_PROXY_CA_CERT)
    ca_path = (raw_ca.strip() or None) if isinstance(raw_ca, str) else None
    location = opts.get(CONF_LOCATION, True) is not False
    minutes = parse_interval(opts.get(CONF_SCAN_INTERVAL_MIN))
    # Both default on; only a real boolean False turns them off.
    cached_data = opts.get(CONF_CACHED_DATA, True) is not False
    charger_status = opts.get(CONF_CHARGER_LIVE_STATUS, True) is not False
    charging_history = opts.get(CONF_CHARGING_HISTORY, True) is not False
    # Saved 403 latches, loaded before the first poll of any endpoint that can latch.
    latches = LatchStore(hass, entry)
    await latches.async_load()

    proxy_ssl = None
    if commands_enabled and ca_path:
        try:
            proxy_ssl = await hass.async_add_executor_job(build_ssl_context, ca_path)
        except (OSError, ValueError) as err:
            raise ConfigEntryNotReady("command proxy CA certificate could not be loaded") from err

    base_url = entry.data.get(CONF_BASE_URL) or REGION_BASE_URLS["na"]
    client = FleetClient(
        async_get_clientsession(hass),
        token_getter,
        base_url,
        commands_enabled=commands_enabled,
        proxy_url=proxy_url,
        proxy_ssl=proxy_ssl,
        usage=usage.record,
    )

    try:
        products = await client.vehicles()
    except FleetAuthError as err:
        await usage.async_flush()
        raise ConfigEntryAuthFailed("token rejected") from err
    except FleetError as err:
        await usage.async_flush()
        raise ConfigEntryNotReady(str(err)) from err

    # Calls are account-wide (one app, one token), so the usage report lives on
    # one service device per config entry, not on a vehicle.
    usage_device = DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}-api-usage")},
        entry_type=DeviceEntryType.SERVICE,
        name="Fleet API usage",
        model="Fleet API usage report",
    )
    data = VehicleFleetData(
        client=client,
        usage=usage,
        usage_device=usage_device,
        commands_enabled=commands_enabled,
        location=location,
        options=opts,
        latches=latches,
    )
    for product in products:
        vin = product.get("vin")
        if not isinstance(vin, str) or not vin:
            continue
        coordinator = VehicleFleetCoordinator(
            hass,
            entry,
            client,
            vin,
            product,
            interval=timedelta(minutes=minutes),
            location=location,
            cached_data=cached_data,
        )
        await coordinator.async_restore()
        try:
            await coordinator.async_config_entry_first_refresh()
        except Exception:
            await usage.async_flush()
            raise
        device = DeviceInfo(
            identifiers={(DOMAIN, vin)},
            manufacturer="Tesla",
            name=product.get("display_name") or f"Vehicle {vin[-4:]}",
        )
        runtime = VehicleRuntime(vin=vin, coordinator=coordinator, device=device)
        data.vehicles.append(runtime)
        if charging_history:
            runtime.history = await _async_setup_history(
                hass, entry, client, vin, coordinator, location, latches
            )

    await _async_setup_energy_sites(
        hass, entry, client, data, minutes, charger_status, latches
    )

    entry.runtime_data = data
    await hass.config_entries.async_forward_entry_setups(
        entry, platforms_for(commands_enabled)
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    # Roll the daily counters at local midnight and the monthly ones at the UTC
    # month change, even when no call happens at that moment.
    @callback
    def _tick(_now: datetime) -> None:
        usage.async_tick()

    entry.async_on_unload(
        async_track_time_change(hass, _tick, hour=0, minute=0, second=0)
    )
    entry.async_on_unload(
        async_track_utc_time_change(hass, _tick, hour=0, minute=0, second=0)
    )
    return True


async def _async_setup_history(
    hass: HomeAssistant,
    entry: VehicleFleetConfigEntry,
    client: FleetClient,
    vin: str,
    vehicle: VehicleFleetCoordinator,
    location: bool,
    latches: LatchStore | None = None,
) -> ChargingHistoryCoordinator:
    """Start the charging-history coordinator for one car.

    It reads at most once a day and once after an unplug, and a restart does not
    read again (the time of the last read is saved). A failure never stops setup;
    only a rejected token (401) is an auth failure for the entry.
    """
    history = ChargingHistoryCoordinator(
        hass, entry, client, vin, vehicle, location=location, latches=latches
    )
    await history.async_restore()
    try:
        await history.async_config_entry_first_refresh()
    except ConfigEntryAuthFailed:
        raise
    except Exception as err:  # noqa: BLE001 — history must not fail vehicle setup
        LOGGER.warning("Charging history could not be read: %s", err)
    entry.async_on_unload(history.async_start())
    return history


async def _async_setup_energy_sites(
    hass: HomeAssistant,
    entry: VehicleFleetConfigEntry,
    client,
    data: VehicleFleetData,
    minutes: int,
    charger_status: bool = True,
    latches: LatchStore | None = None,
) -> None:
    """Discover energy sites from /products and start live_status coordinators.

    Failures here never prevent the vehicle entities from loading, except a
    rejected token (401), which is already an auth failure for the entry.
    """
    try:
        products = await client.products()
    except FleetAuthError as err:
        # A rejected token is an auth failure for the entry, so Home Assistant
        # starts its reauth flow instead of failing setup with an unhandled error.
        raise ConfigEntryAuthFailed("token rejected") from err
    except FleetError as err:
        if is_missing_energy_access(err):
            LOGGER.warning(
                "Listing energy sites was refused (HTTP 403). "
                "The token may lack the energy_device_data scope; "
                "sign in again in the integration to add it."
            )
        else:
            LOGGER.warning("Could not list energy sites; Wall Connector entities skipped: %s", err)
        return

    seen: set[str] = set()
    interval = timedelta(minutes=minutes)
    for product in products:
        site_id = site_id_from_product(product)
        if site_id is None or site_id in seen:
            continue
        seen.add(site_id)
        name = product.get("site_name") if isinstance(product.get("site_name"), str) else None
        coordinator = EnergySiteCoordinator(
            hass,
            entry,
            client,
            site_id,
            interval=interval,
            site_name=name,
            charger_status=charger_status,
            latches=latches,
        )
        await coordinator.async_restore()
        try:
            await coordinator.async_config_entry_first_refresh()
        except ConfigEntryAuthFailed:
            raise
        except Exception as err:  # noqa: BLE001 — energy must not fail vehicle setup
            LOGGER.warning(
                "Energy site %s live_status could not be read; Wall Connector entities skipped for it: %s",
                site_id,
                err,
            )
            continue
        data.energy_sites.append(EnergySiteRuntime(site_id=site_id, coordinator=coordinator))


async def _async_reload(hass: HomeAssistant, entry: VehicleFleetConfigEntry) -> None:
    # Reload only for option changes. A token refresh also updates the entry
    # (data), and must not reload it (that would repeat the setup reads).
    if dict(entry.options) != entry.runtime_data.options:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: VehicleFleetConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(
        entry, platforms_for(entry.runtime_data.commands_enabled)
    )
    if unloaded:
        await entry.runtime_data.usage.async_flush()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete saved last values when the entry is removed."""
    # Removed by name as well: a file not yet written to disk is still dropped.
    await async_clear_latches(hass, entry.entry_id)
    prefix = f"{DOMAIN}.{entry.entry_id}."
    storage_dir = hass.config.path(".storage")

    def _list() -> list[str]:
        if not os.path.isdir(storage_dir):
            return []
        return [n for n in os.listdir(storage_dir) if n.startswith(prefix)]

    for name in await hass.async_add_executor_job(_list):
        await Store(hass, STORAGE_VERSION, name).async_remove()
