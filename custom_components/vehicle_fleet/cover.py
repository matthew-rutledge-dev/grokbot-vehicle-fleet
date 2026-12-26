"""Trunk and frunk covers (command entities; only when commands are enabled).

Keys, device class and names mirror HA core's `tesla_fleet`:
`cover.<car>_trunk` (rear, open and close) and `cover.<car>_frunk` (open only).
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
        for entity in (RearTrunkCover, FrontTrunkCover)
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
