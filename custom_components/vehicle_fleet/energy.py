"""Energy-site coordinator: Wall Connector live_status only.

Read-only. Polls GET /api/1/energy_sites/{id}/live_status on the same scan
interval as the vehicles. Never calls a vehicle endpoint and never wakes a car.

A missing wall_connectors list is treated as empty. A 403 (missing
energy_device_data, or no access to the site) is logged once and does not
fail the config entry.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import FleetAuthError, FleetClient, FleetError, FleetRateLimited
from .const import (
    DOMAIN,
    EVENT_WALL_CONNECTOR_SESSION,
    LOGGER,
    STORAGE_VERSION,
    WALL_CONNECTOR_STATES,
)

# Optional identifier-like fields sometimes seen on a wall_connector object.
# live_status is not documented to include a car SID; VIN is the unique car id
# when the handshake reports it. These are passed through only when present.
_ID_KEYS = ("sid", "vehicle_id", "vehicle_sid", "session_id", "charge_session_id")

_SITE_ID_RE = re.compile(r"^\d{1,20}$")


def site_id_from_product(product: dict[str, Any]) -> str | None:
    """Return a safe energy_site_id string, or None if the product has none."""
    raw = product.get("energy_site_id")
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        if not (-(2**53) < raw < 2**53) or raw < 0:
            return None
        raw = str(raw)
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not _SITE_ID_RE.fullmatch(raw):
        return None
    return raw


def parse_wall_connectors(data: Any) -> list[dict[str, Any]]:
    """Normalize wall_connectors from a list or a din-keyed dict. Missing -> []."""
    if not isinstance(data, dict):
        return []
    raw = data.get("wall_connectors")
    if raw is None:
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = list(raw.values())
    else:
        return []
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        din = item.get("din")
        if isinstance(din, str) and din:
            result.append(item)
    return result


def normalize_vin(value: Any) -> str | None:
    """A non-empty VIN string, or None when unplugged / missing."""
    if isinstance(value, str):
        vin = value.strip()
        if vin:
            return vin
    return None


def vin_last6(vin: str | None) -> str | None:
    """Last six characters of a VIN, for attributes and logs."""
    if not vin:
        return None
    return vin[-6:] if len(vin) >= 6 else vin


def map_state(raw: Any) -> str | None:
    """Map a captured wall_connector_state code to an enum string."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return WALL_CONNECTOR_STATES.get(raw)
    if isinstance(raw, float) and raw.is_integer():
        return WALL_CONNECTOR_STATES.get(int(raw))
    return None


def extra_ids(item: dict[str, Any]) -> dict[str, Any]:
    """Identifier-like fields, only when the API actually sent one."""
    out: dict[str, Any] = {}
    for key in _ID_KEYS:
        value = item.get(key)
        if value is not None and value != "":
            out[key] = value
    return out


def is_missing_energy_access(err: FleetError) -> bool:
    """403 on an energy endpoint: missing scope or no access to the site."""
    return err.status == 403


def is_plugged(state: int | None, vin: str | None) -> bool:
    """True when a vehicle appears to be on the cable."""
    if vin:
        return True
    if state == 2:
        return False
    if state in WALL_CONNECTOR_STATES and WALL_CONNECTOR_STATES[state] != "unplugged":
        return True
    return False


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


class EnergySiteCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls live_status for one energy site and fires session events."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: FleetClient,
        site_id: str,
        *,
        interval: timedelta,
        site_name: str | None = None,
    ) -> None:
        """Initialize. ``site_id`` is a validated digit string."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} energy site",
            update_interval=interval,
        )
        self.client = client
        self.site_id = site_id
        self.site_name = site_name
        self.base_interval = interval
        self.missing_scope = False
        self._logged_missing_scope = False
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.energy.{site_id}"
        )
        self.data = {
            "energy_site_id": site_id,
            "wall_connectors": {},
            "missing_scope": False,
        }

    async def async_restore(self) -> None:
        """Load last connector snapshots (last session VIN) with no API call."""
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        connectors = stored.get("wall_connectors")
        if not isinstance(connectors, dict):
            return
        restored: dict[str, Any] = {}
        for din, item in connectors.items():
            if not isinstance(din, str) or not isinstance(item, dict):
                continue
            restored[din] = dict(item)
        self.data = {
            **self.data,
            "wall_connectors": restored,
            "restored": True,
        }

    def connector(self, din: str) -> dict[str, Any]:
        """Current snapshot for one Wall Connector, or empty."""
        items = (self.data or {}).get("wall_connectors") or {}
        item = items.get(din) if isinstance(items, dict) else None
        return item if isinstance(item, dict) else {}

    def dins(self) -> list[str]:
        """DINs currently known for this site."""
        items = (self.data or {}).get("wall_connectors") or {}
        return list(items) if isinstance(items, dict) else []

    async def _async_update_data(self) -> dict[str, Any]:
        # missing_scope stays latched until the config entry reloads (reauth
        # reloads it), so a 403 is not retried on every poll.
        if self.missing_scope:
            return self.data or {}
        self.update_interval = self.base_interval
        previous = dict(((self.data or {}).get("wall_connectors") or {}))
        try:
            fresh = await self.client.energy_live_status(self.site_id)
        except FleetRateLimited as err:
            if err.retry_after:
                self.update_interval = timedelta(seconds=max(err.retry_after, 60))
            LOGGER.warning(
                "Fleet API rate limited on energy site live_status; keeping last values"
            )
            return self.data or {}
        except FleetAuthError as err:
            raise ConfigEntryAuthFailed("token rejected") from err
        except FleetError as err:
            if is_missing_energy_access(err):
                self.missing_scope = True
                if not self._logged_missing_scope:
                    LOGGER.warning(
                        "Energy site live_status was refused (HTTP 403). "
                        "The token may lack the energy_device_data scope; "
                        "sign in again in the integration to add it. "
                        "Wall Connector entities will stay empty until then."
                    )
                    self._logged_missing_scope = True
                return {
                    **(self.data or {}),
                    "missing_scope": True,
                    "wall_connectors": previous,
                }
            raise UpdateFailed(str(err)) from err

        now = dt_util.utcnow().isoformat()
        timestamp = fresh.get("timestamp") if isinstance(fresh.get("timestamp"), str) else now
        current: dict[str, dict[str, Any]] = {}
        for item in parse_wall_connectors(fresh):
            din = item["din"]
            vin = normalize_vin(item.get("vin"))
            raw_state = _int_or_none(item.get("wall_connector_state"))
            prev = previous.get(din) if isinstance(previous.get(din), dict) else {}
            last_vin = vin or prev.get("last_session_vin")
            last_at = prev.get("last_session_at") if not vin else now
            if vin and vin != prev.get("last_session_vin"):
                last_at = now
            snapshot = {
                "din": din,
                "vin": vin,
                "vin_last6": vin_last6(vin),
                "wall_connector_state": raw_state,
                "state": map_state(raw_state),
                "wall_connector_power": _float_or_none(item.get("wall_connector_power")),
                "wall_connector_fault_state": _int_or_none(item.get("wall_connector_fault_state")),
                "last_session_vin": last_vin if isinstance(last_vin, str) or last_vin is None else None,
                "last_session_vin_last6": vin_last6(last_vin if isinstance(last_vin, str) else None),
                "last_session_at": last_at,
                "updated_at": now,
                **extra_ids(item),
            }
            current[din] = snapshot
            self._fire_transition(din, prev, snapshot, timestamp if isinstance(timestamp, str) else now)

        data = {
            "energy_site_id": self.site_id,
            "timestamp": timestamp,
            "wall_connectors": current,
            "missing_scope": False,
        }
        await self._store.async_save({"wall_connectors": current})
        return data

    @callback
    def _fire_transition(
        self,
        din: str,
        previous: dict[str, Any],
        current: dict[str, Any],
        timestamp: str,
    ) -> None:
        """Fire a session event on plug-in, unplug, or VIN change."""
        prev_vin = normalize_vin(previous.get("vin"))
        had_previous = bool(previous)
        cur_vin = current.get("vin")
        prev_plugged = is_plugged(previous.get("wall_connector_state"), prev_vin)
        cur_plugged = is_plugged(current.get("wall_connector_state"), cur_vin)

        if had_previous and prev_vin and cur_vin and prev_vin != cur_vin:
            kind = "vin_changed"
        elif (not had_previous and cur_vin) or (had_previous and not prev_plugged and cur_plugged):
            kind = "plugged"
        elif had_previous and prev_plugged and not cur_plugged:
            kind = "unplugged"
        else:
            return

        event = {
            "event": kind,
            "din": din,
            "energy_site_id": self.site_id,
            "vin": cur_vin,
            "vin_last6": current.get("vin_last6"),
            "previous_vin": prev_vin,
            "previous_vin_last6": vin_last6(prev_vin),
            "wall_connector_state": current.get("wall_connector_state"),
            "timestamp": timestamp,
        }
        # Include a SID-like field only when Tesla sent one (none is documented).
        for key in _ID_KEYS:
            if key in current:
                event[key] = current[key]
        self.hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, event)
