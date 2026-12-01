"""Location tracker (on by default; turn it off in the options)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import VehicleFleetConfigEntry
from .const import STATE_ONLINE
from .entity import VehicleFleetEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VehicleFleetConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the tracker only when location is on."""
    if not entry.runtime_data.location:
        return
    vehicles = entry.runtime_data.vehicles
    async_add_entities(
        [
            *(VehicleFleetLocation(vehicle) for vehicle in vehicles),
            *(VehicleFleetDestination(vehicle) for vehicle in vehicles),
        ]
    )


def _number(value: Any) -> float | int | None:
    """A real number, or None (booleans and text are not coordinates)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


class VehicleFleetLocation(VehicleFleetEntity, TrackerEntity):
    """Last known location (read only while the car is online)."""

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "location")

    @property
    def latitude(self) -> float | None:
        """Latitude."""
        return self.get("drive_state_latitude")

    @property
    def longitude(self) -> float | None:
        """Longitude."""
        return self.get("drive_state_longitude")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Heading, speed and the time of the GPS fix, when Tesla sent them."""
        attrs: dict[str, Any] = {}
        heading = _number(self.get("drive_state_heading"))
        if heading is not None:
            attrs["heading"] = heading
        speed = _number(self.get("drive_state_speed"))
        if speed is not None:
            attrs["speed"] = speed
        fix = _number(self.get("drive_state_gps_as_of"))
        if fix is not None:
            attrs["gps_as_of"] = dt_util.utc_from_timestamp(fix).isoformat()
        return attrs


class VehicleFleetDestination(VehicleFleetEntity, TrackerEntity):
    """Where the active navigation route ends. Unavailable without a route."""

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "destination")

    @property
    def available(self) -> bool:
        """Only with an online car that reports route coordinates."""
        return (
            super().available
            and self.get("state") == STATE_ONLINE
            and self.latitude is not None
            and self.longitude is not None
        )

    @property
    def latitude(self) -> float | None:
        """Destination latitude."""
        return _number(self.get("drive_state_active_route_latitude"))

    @property
    def longitude(self) -> float | None:
        """Destination longitude."""
        return _number(self.get("drive_state_active_route_longitude"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Destination name and what is left of the trip."""
        attrs: dict[str, Any] = {}
        name = self.get("drive_state_active_route_destination")
        if isinstance(name, str) and name.strip():
            attrs["destination"] = name.strip()
        for attr, key in (
            ("miles_to_arrival", "drive_state_active_route_miles_to_arrival"),
            ("minutes_to_arrival", "drive_state_active_route_minutes_to_arrival"),
        ):
            value = _number(self.get(key))
            if value is not None:
                attrs[attr] = value
        return attrs
