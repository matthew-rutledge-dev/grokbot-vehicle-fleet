"""Vehicle coordinator: state check first, vehicle_data only while online.

Cost rule: no billed data call while the car is asleep or offline, and nothing
here ever wakes the car or keeps it awake.

Each poll:
1. ``GET /api/1/vehicles/{vin}`` (vehicle summary, never wakes the car) for the
   connectivity state.
2. Only if the state is ``online``: one ``vehicle_data`` read.
3. Otherwise keep the last values (also persisted across restarts) and only
   update the state. With the cached-data option on (the default), Tesla's last
   known copy (``vehicle_data_cached``, which never wakes the car) is read ONCE
   per sleep: on the first poll after the car goes away. The next read is allowed
   only after the car has been seen online (a live read) again. Cached data has
   no location, so the last location values stay as they were.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    FleetAuthError,
    FleetClient,
    FleetError,
    FleetRateLimited,
    FleetVehicleOffline,
)
from .const import (
    CACHED_MIN_GAP,
    CLIMATE_ACTIVE_INTERVAL,
    DOMAIN,
    ENDPOINTS,
    LOCATION_ENDPOINT,
    LOGGER,
    STATE_ASLEEP,
    STATE_ONLINE,
    STORAGE_VERSION,
)

KEY_STATE = "state"
KEY_DATA_UPDATED = "data_updated"
# When the values shown were measured: the live read time, or Tesla's own
# timestamp on a cached copy.
KEY_DATA_AS_OF = "data_as_of"
# "live" (this poll), "tesla_cache" (vehicle_data_cached) or "stored" (earlier
# values kept across a restart or a sleep).
KEY_DATA_SOURCE = "data_source"
# True while the car is not online, so the values shown are last known ones.
KEY_IS_CACHED = "is_cached"
KEY_CACHED_FETCHED = "cached_fetched_at"

SOURCE_LIVE = "live"
SOURCE_CACHE = "tesla_cache"
SOURCE_STORED = "stored"

KEY_CLIMATE_ON = "climate_state_is_climate_on"

# The only blocks vehicle_data_cached is documented to hold. Anything else
# (drive_state, location, media) is never taken from a cached answer.
CACHED_BLOCKS = ("charge_state", "climate_state", "gui_settings", "vehicle_state")


def flatten(data: dict[str, Any], parent: str | None = None) -> dict[str, Any]:
    """Flatten nested Fleet API fields into ``section_field`` keys (as HA core does)."""
    result: dict[str, Any] = {}
    for key, value in data.items():
        full = f"{parent}_{key}" if parent else key
        if isinstance(value, dict):
            result.update(flatten(value, full))
        else:
            result[full] = value
    return result


class VehicleFleetCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls one vehicle."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: FleetClient,
        vin: str,
        product: dict[str, Any],
        *,
        interval: timedelta,
        location: bool,
        cached_data: bool = True,
    ) -> None:
        """Initialize from the vehicle list entry (no extra call)."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} vehicle",
            update_interval=interval,
        )
        self.client = client
        self.vin = vin
        self.location = location
        self.cached_data = cached_data
        # Latched on a 412 (this car does not support cached data).
        self._cached_unsupported = False
        self.cached_data_calls = 0
        self.base_interval = interval
        # Set when this integration turned climate on (climate or max defrost)
        # while the last poll still showed the car away. The command's own
        # online check saw the car online, so poll soon. Cleared by the next poll.
        self._climate_started = False
        self.endpoints = [*ENDPOINTS, *([LOCATION_ENDPOINT] if location else [])]
        self.vehicle_data_calls = 0
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.{vin[-6:]}"
        )
        self.data = {KEY_STATE: product.get("state")}

    async def async_restore(self) -> None:
        """Load the last values saved before a restart (no API call)."""
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            values = dict(stored)
            if not self.location:
                values = {k: v for k, v in values.items() if not _is_location_key(k)}
            self.data = _derive({**values, KEY_STATE: self.data.get(KEY_STATE)})

    async def _async_update_data(self) -> dict[str, Any]:
        self.update_interval = self.base_interval
        self._climate_started = False
        data = dict(self.data or {})
        try:
            summary = await self.client.vehicle(self.vin)
            state = summary.get("state")
            data[KEY_STATE] = state
            if state != STATE_ONLINE:
                await self._async_cached(data)
                return self._with_interval(_derive(data))
            fresh = await self.client.vehicle_data(self.vin, self.endpoints)
            self.vehicle_data_calls += 1
        except FleetVehicleOffline:
            data[KEY_STATE] = STATE_ASLEEP
            await self._async_cached(data)
            return self._with_interval(_derive(data))
        except FleetRateLimited as err:
            if err.retry_after:
                self.update_interval = timedelta(seconds=max(err.retry_after, 60))
            LOGGER.warning("Fleet API rate limited; keeping last values")
            return _derive(data)
        except FleetAuthError as err:
            raise ConfigEntryAuthFailed("token rejected") from err
        except FleetError as err:
            raise UpdateFailed(str(err)) from err

        values = flatten(fresh)
        if not self.location:
            values = {k: v for k, v in values.items() if not _is_location_key(k)}
        values[KEY_STATE] = values.get(KEY_STATE) or STATE_ONLINE
        now = dt_util.utcnow().isoformat()
        values[KEY_DATA_UPDATED] = now
        values[KEY_DATA_AS_OF] = now
        values[KEY_DATA_SOURCE] = SOURCE_LIVE
        if data.get(KEY_CACHED_FETCHED):
            values[KEY_CACHED_FETCHED] = data[KEY_CACHED_FETCHED]
        await self._store.async_save(values)
        return self._with_interval(_derive(values))

    def _cached_due(self, data: dict[str, Any]) -> bool:
        """True when the one vehicle_data_cached read of this sleep is due.

        Never while online (only called when the car is away). Due when nothing
        was ever fetched, or when the car has been seen online (a live read)
        since the last fetch. Otherwise the answer is no, however long the car
        sleeps: one read per sleep, with no timed repeats. A car that flaps
        awake and away is held to one read per CACHED_MIN_GAP.
        """
        if not self.cached_data or self._cached_unsupported:
            return False
        raw = data.get(KEY_CACHED_FETCHED)
        fetched = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
        if fetched is None:
            return True
        if dt_util.utcnow() - fetched < CACHED_MIN_GAP:
            return False
        updated = self.data_updated
        return updated is not None and updated > fetched

    async def _async_cached(self, data: dict[str, Any]) -> None:
        """Read Tesla's cached copy when due and fold it into ``data``.

        Best effort: a failure here never fails the poll. Only called while the
        car is not online. Never calls vehicle_data and never wakes the car.
        """
        now = dt_util.utcnow()
        if not self._cached_due(data):
            return
        # Marked before the call, so a failing endpoint is not retried every poll,
        # and saved after it, so a restart does not ask again.
        data[KEY_CACHED_FETCHED] = now.isoformat()
        await self._async_fetch_cached(data)
        await self._store.async_save(_storable(data))

    async def _async_fetch_cached(self, data: dict[str, Any]) -> None:
        """One vehicle_data_cached request, merged into ``data`` when it is newer."""
        try:
            payload = await self.client.vehicle_data_cached(self.vin)
        except FleetAuthError as err:
            raise ConfigEntryAuthFailed("token rejected") from err
        except FleetRateLimited:
            LOGGER.debug("Cached vehicle data was rate limited; keeping last values")
            return
        except FleetError as err:
            if err.status == 412:
                self._cached_unsupported = True
                LOGGER.info("This vehicle does not support cached data; not asking again")
            elif err.status == 404:
                LOGGER.debug("Tesla has no cached data for this vehicle yet")
            else:
                LOGGER.debug("Cached vehicle data could not be read: %s", err)
            return
        self.cached_data_calls += 1
        as_of = _cached_as_of(payload)
        if as_of is None:
            LOGGER.debug("Cached vehicle data had no timestamp; ignoring it")
            return
        updated = self.data_updated
        if updated is not None and as_of <= updated:
            # What we already show was read live, at or after Tesla's copy.
            return
        blocks = {b: payload[b] for b in CACHED_BLOCKS if isinstance(payload.get(b), dict)}
        data.update(flatten(blocks))
        data[KEY_DATA_AS_OF] = as_of.isoformat()
        data[KEY_DATA_SOURCE] = SOURCE_CACHE

    @property
    def data_updated(self) -> datetime | None:
        """When vehicle_data last succeeded."""
        raw = (self.data or {}).get(KEY_DATA_UPDATED)
        return dt_util.parse_datetime(raw) if isinstance(raw, str) else None

    @property
    def data_as_of(self) -> datetime | None:
        """When the values shown were measured (live read or Tesla's cached copy)."""
        raw = (self.data or {}).get(KEY_DATA_AS_OF)
        return dt_util.parse_datetime(raw) if isinstance(raw, str) else None

    def _climate_interval(self, data: dict[str, Any]) -> timedelta:
        """Poll interval for these values: 2 minutes while climate is on.

        Only while the car is online, or climate was just started here (the
        command's own online check saw it online, even if the last poll still
        showed it away). Never longer than the configured interval. A sleeping
        or offline car keeps the normal interval; polling never wakes it.
        """
        if data.get(KEY_CLIMATE_ON) is not True:
            return self.base_interval
        if data.get(KEY_STATE) != STATE_ONLINE and not self._climate_started:
            return self.base_interval
        return min(self.base_interval, CLIMATE_ACTIVE_INTERVAL)

    def _with_interval(self, data: dict[str, Any]) -> dict[str, Any]:
        """Pick the interval for the next scheduled poll from fresh values."""
        self.update_interval = self._climate_interval(data)
        return data

    def set_value(self, key: str, value: Any) -> None:
        """Optimistic update after an accepted command (no extra billed read).

        Home Assistant's async_set_updated_data cancels the pending poll and
        schedules the next one a full update_interval from now. So when climate
        turns on, the interval is shortened first and the next poll comes about
        2 minutes later, not at the end of the parked interval.
        """
        data = {**(self.data or {}), key: value}
        if key == KEY_CLIMATE_ON:
            self._climate_started = value is True
        self.update_interval = self._climate_interval(data)
        self.async_set_updated_data(data)


# Arrival distance/time are useful without exposing coordinates, and they come
# from drive_state (already fetched) rather than location_data.
_ARRIVAL_KEYS = {
    "drive_state_active_route_miles_to_arrival",
    "drive_state_active_route_minutes_to_arrival",
}


def _is_location_key(key: str) -> bool:
    if key in {
        "drive_state_latitude",
        "drive_state_longitude",
        "drive_state_heading",
        "drive_state_shift_state",
        "drive_state_gps_as_of",
        "drive_state_native_latitude",
        "drive_state_native_longitude",
        "drive_state_corrected_latitude",
        "drive_state_corrected_longitude",
    }:
        return True
    return key.startswith("drive_state_active_route_") and key not in _ARRIVAL_KEYS


def _cached_as_of(payload: dict[str, Any]) -> datetime | None:
    """The newest block timestamp (milliseconds since the epoch) in a cached answer."""
    newest: float | None = None
    for block in CACHED_BLOCKS:
        part = payload.get(block)
        ts = part.get("timestamp") if isinstance(part, dict) else None
        if isinstance(ts, bool) or not isinstance(ts, int | float) or ts <= 0:
            continue
        if newest is None or ts > newest:
            newest = float(ts)
    if newest is None:
        return None
    try:
        return datetime.fromtimestamp(newest / 1000, tz=dt_util.UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _derive(data: dict[str, Any]) -> dict[str, Any]:
    """Set the fields that follow from the state: is_cached, source and as-of."""
    data[KEY_IS_CACHED] = data.get(KEY_STATE) != STATE_ONLINE
    if data[KEY_IS_CACHED] and data.get(KEY_DATA_SOURCE) == SOURCE_LIVE:
        data[KEY_DATA_SOURCE] = SOURCE_STORED
    if not data.get(KEY_DATA_AS_OF) and data.get(KEY_DATA_UPDATED):
        data[KEY_DATA_AS_OF] = data[KEY_DATA_UPDATED]
    return data


def _storable(data: dict[str, Any]) -> dict[str, Any]:
    """Values worth saving across a restart (not the derived flag)."""
    return {k: v for k, v in data.items() if k != KEY_IS_CACHED}
