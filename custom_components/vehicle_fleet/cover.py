"""Trunk, frunk, charge port door and window covers (command entities; only when commands are enabled).

Keys, device class and names mirror HA core's `tesla_fleet`:
`cover.<car>_trunk` (rear, open and close), `cover.<car>_frunk` (open only),
`cover.<car>_charge_port_door` (open and close) and `cover.<car>_windows`
(open vents, close closes all windows).
The rear trunk command `actuate_trunk` is a toggle, so open and close only send
when the last known state says the trunk is not already in the wanted state.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import VehicleFleetConfigEntry
from .entity import VehicleFleetCommandEntity

PARALLEL_UPDATES = 1

# Fleet reports trunks as 0 (closed) or non-zero (open).
CLOSED = 0
OPEN = 1

CHARGE_PORT_KEY = "charge_state_charge_port_door_open"
WINDOW_KEYS = (
    "vehicle_state_fd_window",
    "vehicle_state_fp_window",
    "vehicle_state_rd_window",
    "vehicle_state_rp_window",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VehicleFleetConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Fail closed: no entity unless commands are enabled."""
    if not entry.runtime_data.commands_enabled:
        return
    async_add_entities(
        entity(v)
        for v in entry.runtime_data.vehicles
        for entity in (RearTrunkCover, FrontTrunkCover, ChargePortDoorCover, WindowsCover)
    )


class _TrunkCover(VehicleFleetCommandEntity, CoverEntity):
    """Shared trunk state: closed when the value is 0, unknown when missing."""

    _attr_device_class = CoverDeviceClass.DOOR

    @property
    def is_closed(self) -> bool | None:
        """Last known state; None when the car has not reported it."""
        value = self._value
        return None if value is None else value == CLOSED


class RearTrunkCover(_TrunkCover):
    """Rear trunk: open and close (both send the `actuate_trunk` toggle)."""

    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "vehicle_state_rt")

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open (user action only). No-op when already open, so the toggle cannot close it.

        Unknown state sends, as in core tesla_fleet.
        """
        if self.is_closed is False:
            return
        await self.send("actuate_trunk", {"which_trunk": "rear"})
        self.coordinator.set_value(self.key, OPEN)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close (user action only). No-op when already closed, so the toggle cannot open it.

        Unknown state sends, as in core tesla_fleet.
        """
        if self.is_closed is True:
            return
        await self.send("actuate_trunk", {"which_trunk": "rear"})
        self.coordinator.set_value(self.key, CLOSED)


class FrontTrunkCover(_TrunkCover):
    """Frunk: open only (the frunk cannot be closed remotely)."""

    _attr_supported_features = CoverEntityFeature.OPEN

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "vehicle_state_ft")

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open (user action only). No-op when already open."""
        if self.is_closed is False:
            return
        await self.send("actuate_trunk", {"which_trunk": "front"})
        self.coordinator.set_value(self.key, OPEN)


class ChargePortDoorCover(VehicleFleetCommandEntity, CoverEntity):
    """Charge port door: open and close (`charge_port_door_open` / `_close`)."""

    _attr_device_class = CoverDeviceClass.DOOR
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, CHARGE_PORT_KEY)

    @property
    def is_closed(self) -> bool | None:
        """Closed when the car reports the door not open; None when not reported."""
        value = self._value
        return None if value is None else not bool(value)

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open (user action only). On some models this also unlatches the cable."""
        await self.send("charge_port_door_open")
        self.coordinator.set_value(self.key, True)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close (user action only)."""
        await self.send("charge_port_door_close")
        self.coordinator.set_value(self.key, False)


def _number(value: Any) -> float | None:
    """A real number, or None (bools are not coordinates)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


class WindowsCover(VehicleFleetCommandEntity, CoverEntity):
    """All windows: open vents them, close closes them (`window_control`)."""

    _attr_device_class = CoverDeviceClass.WINDOW
    _attr_supported_features = CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "windows")

    @property
    def is_closed(self) -> bool | None:
        """Open if any reported window is open, closed if all reported ones are closed.

        None when the car reports no window at all (cached data often omits them).
        """
        values = [
            n for n in (_number(self.get(key)) for key in WINDOW_KEYS) if n is not None
        ]
        if not values:
            return None
        return not any(v > CLOSED for v in values)

    def _coords(self) -> tuple[float, float]:
        """The car's last known coordinates, or 0/0 when location is off or unknown.

        Tesla's REST `window_control` takes `lat`/`lon`; the signed path does not
        use them. No extra read is made for them.
        """
        lat = _number(self.get("drive_state_latitude"))
        lon = _number(self.get("drive_state_longitude"))
        if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
            return 0, 0
        return lat, lon

    def _set_windows(self, value: int) -> None:
        data = dict(self.coordinator.data or {})
        for key in WINDOW_KEYS:
            data[key] = value
        self.coordinator.async_set_updated_data(data)

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Vent the windows (user action only)."""
        lat, lon = self._coords()
        await self.send("window_control", {"command": "vent", "lat": lat, "lon": lon})
        self._set_windows(OPEN)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close all windows (user action only)."""
        lat, lon = self._coords()
        await self.send("window_control", {"command": "close", "lat": lat, "lon": lon})
        self._set_windows(CLOSED)
