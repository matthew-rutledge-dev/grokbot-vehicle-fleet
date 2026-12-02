"""Binary sensors. Keys mirror HA core's tesla_fleet."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import VehicleFleetConfigEntry
from .const import NO_FAULT_CODES, STATE_ONLINE
from .energy import EnergySiteCoordinator, fault_text
from .entity import VehicleFleetEntity, WallConnectorEntity
from .sensor import wall_connector_device

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class VehicleFleetBinaryDescription(BinarySensorEntityDescription):
    """Binary sensor description."""

    is_on: Callable[[Any], bool] = bool


def _open(key: str, device_class: BinarySensorDeviceClass) -> VehicleFleetBinaryDescription:
    # Fleet reports doors/trunks/windows as 0 (closed) or non-zero (open).
    return VehicleFleetBinaryDescription(
        key=key, device_class=device_class, is_on=lambda v: bool(v)
    )


DESCRIPTIONS: tuple[VehicleFleetBinaryDescription, ...] = (
    VehicleFleetBinaryDescription(
        key="state",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on=lambda v: v == STATE_ONLINE,
    ),
    VehicleFleetBinaryDescription(
        key="charge_state_conn_charge_cable",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on=lambda v: v != "<invalid>",
    ),
    VehicleFleetBinaryDescription(
        key="vehicle_state_sentry_mode",
        device_class=BinarySensorDeviceClass.RUNNING,
    ),
    _open("vehicle_state_df", BinarySensorDeviceClass.DOOR),
    _open("vehicle_state_dr", BinarySensorDeviceClass.DOOR),
    _open("vehicle_state_pf", BinarySensorDeviceClass.DOOR),
    _open("vehicle_state_pr", BinarySensorDeviceClass.DOOR),
    _open("vehicle_state_ft", BinarySensorDeviceClass.OPENING),
    _open("vehicle_state_rt", BinarySensorDeviceClass.OPENING),
    _open("vehicle_state_fd_window", BinarySensorDeviceClass.WINDOW),
    _open("vehicle_state_fp_window", BinarySensorDeviceClass.WINDOW),
    _open("vehicle_state_rd_window", BinarySensorDeviceClass.WINDOW),
    _open("vehicle_state_rp_window", BinarySensorDeviceClass.WINDOW),
    _open("charge_state_charge_port_door_open", BinarySensorDeviceClass.DOOR),
    VehicleFleetBinaryDescription(
        key="vehicle_state_dashcam_state",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on=lambda v: v == "Recording",
    ),
    VehicleFleetBinaryDescription(
        key="vehicle_state_is_user_present",
        device_class=BinarySensorDeviceClass.PRESENCE,
    ),
    # Tesla's service mode flag (vehicle_state.service_mode). Filled from live data
    # and from the one cached read per sleep; reading it never wakes the car.
    VehicleFleetBinaryDescription(
        key="vehicle_state_service_mode",
        is_on=lambda v: v is True,
    ),
    # On while the car is not online, so every value shown is a last known one
    # (Tesla's cached copy, or what the last live read left).
    VehicleFleetBinaryDescription(
        key="is_cached",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VehicleFleetConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up binary sensors."""
    async_add_entities(
        VehicleFleetBinarySensor(vehicle, d)
        for vehicle in entry.runtime_data.vehicles
        for d in DESCRIPTIONS
    )

    known_dins: set[str] = set()

    @callback
    def _add_new_connectors() -> None:
        new: list[BinarySensorEntity] = []
        for site in entry.runtime_data.energy_sites:
            for din in site.coordinator.dins():
                if din in known_dins:
                    continue
                known_dins.add(din)
                device = wall_connector_device(site.coordinator, din)
                new.append(WallConnectorFaultBinarySensor(site.coordinator, din, device))
        if new:
            async_add_entities(new)

    _add_new_connectors()
    for site in entry.runtime_data.energy_sites:
        entry.async_on_unload(site.coordinator.async_add_listener(_add_new_connectors))


class VehicleFleetBinarySensor(VehicleFleetEntity, BinarySensorEntity):
    """Binary sensor."""

    entity_description: VehicleFleetBinaryDescription

    def __init__(self, vehicle, description: VehicleFleetBinaryDescription) -> None:
        """Initialize."""
        super().__init__(vehicle, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return the (last known) state."""
        value = self._value
        return None if value is None else self.entity_description.is_on(value)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Where the shown values came from (cached-data flag), or service mode plus."""
        if self.key == "vehicle_state_service_mode":
            plus = self.get("vehicle_state_service_mode_plus")
            return {"service_mode_plus": plus} if isinstance(plus, bool) else None
        if self.key != "is_cached":
            return None
        as_of = self.coordinator.data_as_of
        return {
            "data_source": self.get("data_source"),
            "data_as_of": as_of.isoformat() if as_of else None,
        }


class WallConnectorFaultBinarySensor(WallConnectorEntity, BinarySensorEntity):
    """On when a Wall Connector reports a fault code that is not a known no-fault value."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_fault", device)

    @property
    def is_on(self) -> bool | None:
        """True for a fault code other than the no-fault values; None before any reading."""
        code = self.connector().get("wall_connector_fault_state")
        return None if code is None else code not in NO_FAULT_CODES

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The raw code and a plain-words description."""
        code = self.connector().get("wall_connector_fault_state")
        return {
            "fault_code": code,
            "description": fault_text(code) or ("No fault reported" if code is not None else None),
            "din": self.din,
        }
