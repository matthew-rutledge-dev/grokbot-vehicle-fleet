"""Energy-site coordinator: Wall Connector live_status and charger_live_status.

Read-only. Polls GET /api/1/energy_sites/{id}/live_status on the same scan
interval as the vehicles. While a Wall Connector is in use (or reports a fault)
it also reads charger_live_status on that interval, and only about hourly while
every connector is idle; the dedicated answer wins over live_status for the
fields both carry. Never calls a vehicle endpoint and never wakes a car.

A missing wall_connectors list is treated as empty. A 403 (missing
energy_device_data, or no access to the site) is logged once and does not
fail the config entry.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import FleetAuthError, FleetClient, FleetError, FleetRateLimited
from .latch import (
    LATCH_CHARGER_LIVE_STATUS,
    LATCH_ENERGY_LIVE_STATUS,
    LatchStore,
)
from .const import (
    CHARGER_IDLE_INTERVAL,
    CHARGER_MAX_BACKOFF_S,
    DOMAIN,
    EVENT_WALL_CONNECTOR_SESSION,
    LOGGER,
    NO_FAULT_CODES,
    STORAGE_VERSION,
    WALL_CONNECTOR_STATE_TEXT,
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


# Fields charger_live_status may carry for a connector. They use the same
# names and units as live_status (state code, fault code, power in watts, VIN),
# and a field that is missing or not the expected type is simply not used.
CHARGER_FIELDS = (
    "wall_connector_state",
    "wall_connector_fault_state",
    "wall_connector_power",
    "vin",
)


def charger_overlay(payload: Any) -> dict[str, dict[str, Any]]:
    """Per-din fields taken from a charger_live_status answer (untyped, so checked)."""
    overlay: dict[str, dict[str, Any]] = {}
    for item in parse_wall_connectors(payload):
        fields: dict[str, Any] = {}
        state = _int_or_none(item.get("wall_connector_state"))
        if state is not None:
            fields["wall_connector_state"] = state
        fault = _int_or_none(item.get("wall_connector_fault_state"))
        if fault is not None:
            fields["wall_connector_fault_state"] = fault
        power = _float_or_none(item.get("wall_connector_power"))
        if power is not None:
            fields["wall_connector_power"] = power
        vin = normalize_vin(item.get("vin"))
        if vin is not None:
            fields["vin"] = vin
        if fields:
            overlay[item["din"]] = fields
    return overlay


def fault_text(code: int | None) -> str | None:
    """Plain words for a fault code, or None when there is no fault to report."""
    if code is None or code in NO_FAULT_CODES:
        return None
    return f"Unknown fault (code {code}), check the Tesla app"


def status_text(snapshot: dict[str, Any]) -> str | None:
    """One plain-words line for a connector: state, power while charging, any fault."""
    if not snapshot:
        return None
    word = snapshot.get("state")
    raw = snapshot.get("wall_connector_state")
    if word in WALL_CONNECTOR_STATE_TEXT:
        text = WALL_CONNECTOR_STATE_TEXT[word]
    elif raw is not None:
        text = f"Unknown status (code {raw})"
    else:
        return None
    power = snapshot.get("wall_connector_power")
    if word == "charging" and isinstance(power, int | float) and power > 0:
        text += f" at {power / 1000:.1f} kW"
    fault = fault_text(snapshot.get("wall_connector_fault_state"))
    return f"{text}; {fault}" if fault else text


def _in_use(item: dict[str, Any]) -> bool:
    """True when a live_status connector is plugged in, drawing power or faulted."""
    state = _int_or_none(item.get("wall_connector_state"))
    if is_plugged(state, normalize_vin(item.get("vin"))):
        return True
    power = _float_or_none(item.get("wall_connector_power"))
    if power is not None and power > 0:
        return True
    fault = _int_or_none(item.get("wall_connector_fault_state"))
    return fault is not None and fault not in NO_FAULT_CODES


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



# Explicit energy fields sometimes present on a wall_connector object or session
# payload. Site-level live_status fields like energy_left are not used.
_ENERGY_KWH_KEYS = ("energy_kwh", "session_energy_kwh", "energy_added_kwh")
_ENERGY_WH_KEYS = (
    "energy_wh",
    "session_energy_wh",
    "energy_added_wh",
    "wall_connector_energy_wh",
)

# A single Wall Connector session is well below this; values at or above are
# treated as a lifetime meter and differenced from the reading at plug-in.
_LIFETIME_ENERGY_KWH = 1000.0
# A reported value this many kWh above the energy already accumulated this
# session (and at least twice that total) is also treated as a lifetime meter.
# This catches a new charger whose lifetime total is still under 1000 kWh.
_LIFETIME_ABOVE_SESSION_KWH = 20.0
_WATTS_PER_KWH_SECOND = 3_600_000.0


def max_integration_seconds(interval: timedelta) -> float:
    """Skip trapezoid steps longer than this after a restart or a missed poll.

    At least 30 minutes, and at least two scan intervals, so a brief HA restart
    still counts, but hours of downtime are not filled in at the last power.
    """
    return max(interval.total_seconds() * 2, 30 * 60)


def parse_api_datetime(value: Any, fallback: datetime) -> datetime:
    """Parse a live_status timestamp, or return fallback."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        if parsed is None:
            return fallback
    else:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return dt_util.as_utc(parsed)


def trapezoid_kwh(power_a: float | None, power_b: float | None, dt_seconds: float) -> float:
    """Energy in kWh under a straight line between two watt samples."""
    if dt_seconds <= 0:
        return 0.0
    pa = 0.0 if power_a is None else max(float(power_a), 0.0)
    pb = 0.0 if power_b is None else max(float(power_b), 0.0)
    return (pa + pb) / 2.0 * dt_seconds / _WATTS_PER_KWH_SECOND


def reported_energy_kwh(item: dict[str, Any] | None) -> float | None:
    """Session energy in kWh if live_status or the connector object has a field.

    Keys ending in _kwh are used as-is; keys ending in _wh are divided by 1000.
    Returns None when no known field is present.
    """
    if not isinstance(item, dict):
        return None
    for key in _ENERGY_KWH_KEYS:
        value = _float_or_none(item.get(key))
        if value is not None and value >= 0:
            return float(value)
    for key in _ENERGY_WH_KEYS:
        value = _float_or_none(item.get(key))
        if value is not None and value >= 0:
            return float(value) / 1000.0
    return None


def _round_kwh(value: float) -> float:
    return round(max(value, 0.0), 6)


def _integrate_kwh(prev: dict[str, Any], power: float | None, now: datetime, max_dt: float) -> float:
    """Add one trapezoid step to the previous session energy, if the gap is short."""
    energy = _float_or_none(prev.get("session_energy")) or 0.0
    last_at = prev.get("energy_last_at") or prev.get("updated_at")
    last_dt = parse_api_datetime(last_at, now)
    dt = (now - last_dt).total_seconds()
    if 0 < dt <= max_dt:
        last_power = _float_or_none(prev.get("energy_last_power"))
        if last_power is None:
            last_power = _float_or_none(prev.get("wall_connector_power"))
        energy += trapezoid_kwh(last_power, power, dt)
    return _round_kwh(energy)


def _session_so_far(prev: dict[str, Any]) -> float:
    """Energy already accumulated in the current session, or 0."""
    return _float_or_none(prev.get("session_energy")) or 0.0


def _baseline_is_set(data: dict[str, Any]) -> bool:
    """True once a reported meter has been classified (session or lifetime)."""
    return bool(data.get("energy_baseline_set"))


def is_lifetime_meter(reported: float, session_so_far: float) -> bool:
    """True when a reported reading is a running meter, not this session's energy."""
    if reported >= _LIFETIME_ENERGY_KWH:
        return True
    session_so_far = max(session_so_far, 0.0)
    return reported > session_so_far + _LIFETIME_ABOVE_SESSION_KWH and reported > session_so_far * 2


def _apply_reported(prev: dict[str, Any], reported: float) -> tuple[float, float, float]:
    """Turn a reported reading into (session_energy, baseline, offset).

    The lifetime / baseline check runs whenever no baseline exists yet, not
    only at plug-in: a field that first appears mid-session, or after an
    upgrade with a session already in progress, must not be used raw.

    If the meter rolls back below the baseline, re-baseline and keep the
    energy accumulated so far (offset), so later increments still add.
    """
    prev_energy = _session_so_far(prev)
    if _baseline_is_set(prev):
        baseline = _float_or_none(prev.get("energy_baseline")) or 0.0
        offset = _float_or_none(prev.get("energy_offset")) or 0.0
        if reported < baseline:
            return prev_energy, reported, prev_energy
        return _round_kwh(offset + (reported - baseline)), baseline, offset
    if is_lifetime_meter(reported, prev_energy):
        return prev_energy, reported, prev_energy
    return _round_kwh(reported), 0.0, 0.0


def _reported_fields(energy: float, baseline: float, offset: float) -> dict[str, Any]:
    return {
        "session_energy": _round_kwh(energy),
        "energy_source": "reported",
        "energy_baseline": baseline,
        "energy_offset": offset,
        "energy_baseline_set": True,
    }


def _start_session_energy(item: dict[str, Any], power: float | None, started: str) -> dict[str, Any]:
    """Energy fields for a session that just began (or was first seen plugged in)."""
    reported = reported_energy_kwh(item)
    if reported is None:
        return {
            "session_energy": 0.0,
            "session_started": started,
            "energy_source": "integrated",
            "energy_baseline": None,
            "energy_offset": 0.0,
            "energy_baseline_set": False,
            "energy_last_power": power,
            "energy_last_at": started,
        }
    energy, baseline, offset = _apply_reported({}, reported)
    return {
        **_reported_fields(energy, baseline, offset),
        "session_started": started,
        "energy_last_power": power,
        "energy_last_at": started,
    }


def apply_session_energy(
    prev: dict[str, Any],
    snapshot: dict[str, Any],
    item: dict[str, Any],
    now: datetime,
    max_dt: float,
) -> dict[str, Any] | None:
    """Add session energy fields to snapshot. Prefer a reported energy field.

    Returns ended-session details when a session just finished (unplug or VIN
    change), otherwise None. last_session_* fields are always carried forward.
    """
    now_iso = now.isoformat()
    vin = snapshot.get("vin")
    prev_vin = normalize_vin(prev.get("vin")) if prev else None
    had_previous = bool(prev)
    prev_plugged = is_plugged(prev.get("wall_connector_state"), prev_vin) if had_previous else False
    cur_plugged = is_plugged(snapshot.get("wall_connector_state"), vin)
    vin_changed = bool(had_previous and prev_vin and vin and prev_vin != vin)

    for key in (
        "last_session_energy",
        "last_session_started",
        "last_session_ended",
        "last_session_energy_source",
        "last_session_energy_vin",
        "last_session_energy_vin_last6",
    ):
        if key in prev:
            snapshot[key] = prev[key]

    starting_new = cur_plugged and (
        not had_previous
        or not prev_plugged
        or vin_changed
        or not prev.get("session_started")
    )
    ending = had_previous and prev_plugged and (not cur_plugged or vin_changed)
    ended: dict[str, Any] | None = None

    if ending:
        # On a VIN change the current sample belongs to the new car; do not use
        # its reported energy or power for the session that just ended.
        if vin_changed:
            ended_energy = _integrate_kwh(prev, 0.0, now, max_dt)
            source = prev.get("energy_source") or "integrated"
        else:
            reported = reported_energy_kwh(item)
            if reported is not None:
                energy, _baseline, _offset = _apply_reported(prev, reported)
                # If the session counter resets in the unplug sample, keep the
                # energy already accumulated instead of recording 0.
                ended_energy = _round_kwh(max(_session_so_far(prev), energy))
                source = "reported"
            else:
                ended_energy = _integrate_kwh(prev, snapshot.get("wall_connector_power"), now, max_dt)
                source = prev.get("energy_source") or "integrated"
        started = prev.get("session_started")
        snapshot["last_session_energy"] = ended_energy
        snapshot["last_session_started"] = started
        snapshot["last_session_ended"] = now_iso
        snapshot["last_session_energy_source"] = source
        snapshot["last_session_energy_vin"] = prev_vin
        snapshot["last_session_energy_vin_last6"] = vin_last6(prev_vin)
        ended = {
            "energy_kwh": ended_energy,
            "started": started,
            "ended": now_iso,
            "vin": prev_vin,
        }

    if starting_new:
        snapshot.update(_start_session_energy(item, snapshot.get("wall_connector_power"), now_iso))
    elif cur_plugged:
        reported = reported_energy_kwh(item)
        if reported is not None:
            energy, baseline, offset = _apply_reported(prev, reported)
            snapshot.update(_reported_fields(energy, baseline, offset))
        else:
            snapshot["session_energy"] = _integrate_kwh(prev, snapshot.get("wall_connector_power"), now, max_dt)
            snapshot["energy_source"] = prev.get("energy_source") or "integrated"
            for key in ("energy_baseline", "energy_offset", "energy_baseline_set"):
                if key in prev:
                    snapshot[key] = prev[key]
        snapshot["session_started"] = prev.get("session_started") or now_iso
        snapshot["energy_last_power"] = snapshot.get("wall_connector_power")
        snapshot["energy_last_at"] = now_iso
    else:
        if ending:
            snapshot["session_energy"] = snapshot.get("last_session_energy")
            snapshot["session_started"] = snapshot.get("last_session_started")
            snapshot["energy_source"] = snapshot.get("last_session_energy_source")
        else:
            for key in (
                "session_energy",
                "session_started",
                "energy_source",
                "energy_baseline",
                "energy_offset",
                "energy_baseline_set",
            ):
                if key in prev:
                    snapshot[key] = prev[key]
        snapshot["energy_last_power"] = None
        snapshot["energy_last_at"] = now_iso

    return ended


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
        charger_status: bool = True,
        latches: LatchStore | None = None,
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
        self._latches = latches
        self.charger_status = charger_status
        self.charger_calls = 0
        self._charger_scope_missing = False
        self._charger_last: datetime | None = None
        self._charger_retry_after: datetime | None = None
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.energy.{site_id}"
        )
        self.data = {
            "energy_site_id": site_id,
            "wall_connectors": {},
            "missing_scope": False,
        }

    def _storable(self, connectors: dict[str, Any]) -> dict[str, Any]:
        """What is saved: connector snapshots, and a charger back-off still in force."""
        saved: dict[str, Any] = {"wall_connectors": connectors}
        if self._charger_retry_after is not None and self._charger_retry_after > dt_util.utcnow():
            saved["charger_retry_after"] = self._charger_retry_after.isoformat()
        return saved

    async def async_restore(self) -> None:
        """Load last connector snapshots (last session VIN and energy) with no API call."""
        if self._latches is not None:
            if self._latches.is_latched(LATCH_ENERGY_LIVE_STATUS):
                # A 403 before the restart: stay off without asking Tesla again.
                self.missing_scope = True
                self.data = {**self.data, "missing_scope": True}
            if self._latches.is_latched(LATCH_CHARGER_LIVE_STATUS):
                self._charger_scope_missing = True
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        raw = stored.get("charger_retry_after")
        until = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
        if until is not None and until > dt_util.utcnow():
            # A restart must not skip a back-off (429 or an error) that is still running.
            self._charger_retry_after = until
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
                if self._latches is not None:
                    await self._latches.async_latch(LATCH_ENERGY_LIVE_STATUS)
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

        wall_now = dt_util.utcnow()
        timestamp = fresh.get("timestamp") if isinstance(fresh.get("timestamp"), str) else wall_now.isoformat()
        now_dt = parse_api_datetime(timestamp, wall_now)
        now = now_dt.isoformat()
        max_dt = max_integration_seconds(self.base_interval)
        current: dict[str, dict[str, Any]] = {}
        items = parse_wall_connectors(fresh)
        overlay = await self._async_charger_status(items, wall_now)
        for item in items:
            din = item["din"]
            if din in overlay:
                item = {**item, **overlay[din]}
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
                "status_source": "charger_live_status" if din in overlay else "live_status",
                **extra_ids(item),
            }
            ended = apply_session_energy(prev, snapshot, item, now_dt, max_dt)
            current[din] = snapshot
            self._fire_transition(
                din,
                prev,
                snapshot,
                timestamp if isinstance(timestamp, str) else now,
                ended,
            )

        data = {
            "energy_site_id": self.site_id,
            "timestamp": timestamp,
            "wall_connectors": current,
            "missing_scope": False,
        }
        await self._store.async_save(self._storable(current))
        return data

    def _charger_due(self, items: list[dict[str, Any]], now: datetime) -> bool:
        """True when charger_live_status should be read on this poll.

        Every poll while a connector is plugged in, drawing power or faulted;
        otherwise at most once per CHARGER_IDLE_INTERVAL. Never without a
        connector, after a 403, or inside a back-off after an error.
        """
        if not self.charger_status or self._charger_scope_missing or not items:
            return False
        if self._charger_retry_after is not None and now < self._charger_retry_after:
            return False
        if any(_in_use(item) for item in items):
            return True
        return self._charger_last is None or now - self._charger_last >= CHARGER_IDLE_INTERVAL

    async def _async_charger_status(
        self, items: list[dict[str, Any]], now: datetime
    ) -> dict[str, dict[str, Any]]:
        """Read charger_live_status when due. Best effort: a failure never fails the poll."""
        if not self._charger_due(items, now):
            return {}
        # Marked before the call, so a failing endpoint is not asked on every poll.
        self._charger_last = now
        try:
            payload = await self.client.charger_live_status(self.site_id)
        except FleetAuthError as err:
            raise ConfigEntryAuthFailed("token rejected") from err
        except FleetRateLimited as err:
            # Honour Retry-After when Tesla sent one, otherwise wait an hour, so
            # the next poll does not ask again.
            wait = (
                timedelta(seconds=min(max(err.retry_after, 60), CHARGER_MAX_BACKOFF_S))
                if err.retry_after
                else CHARGER_IDLE_INTERVAL
            )
            self._charger_retry_after = now + wait
            LOGGER.debug("charger_live_status was rate limited; using live_status")
            return {}
        except FleetError as err:
            if is_missing_energy_access(err):
                self._charger_scope_missing = True
                if self._latches is not None:
                    await self._latches.async_latch(LATCH_CHARGER_LIVE_STATUS)
                LOGGER.warning(
                    "charger_live_status was refused (HTTP 403); "
                    "using live_status for Wall Connector state"
                )
            else:
                self._charger_retry_after = now + CHARGER_IDLE_INTERVAL
                LOGGER.debug("charger_live_status could not be read: %s", err)
            return {}
        self.charger_calls += 1
        return charger_overlay(payload)

    @callback
    def _fire_transition(
        self,
        din: str,
        previous: dict[str, Any],
        current: dict[str, Any],
        timestamp: str,
        ended: dict[str, Any] | None = None,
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
        if kind == "unplugged":
            # The current sample has no VIN; automations need the car that left
            # so they can build per-VIN totals.
            event["vin"] = prev_vin
            event["vin_last6"] = vin_last6(prev_vin)
        if kind == "plugged":
            event["started"] = current.get("session_started")
            event["energy_kwh"] = current.get("session_energy") or 0.0
        elif ended:
            event["energy_kwh"] = ended.get("energy_kwh")
            event["started"] = ended.get("started")
            event["ended"] = ended.get("ended")
            if kind == "unplugged" and ended.get("vin"):
                event["vin"] = ended["vin"]
                event["vin_last6"] = vin_last6(ended["vin"] if isinstance(ended["vin"], str) else None)
        # Include a SID-like field only when Tesla sent one (none is documented).
        for key in _ID_KEYS:
            if key in current:
                event[key] = current[key]
        self.hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, event)
