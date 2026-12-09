"""Sensors. Keys, translation keys and native units mirror HA core's tesla_fleet."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    DEGREE,
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfPower,
    UnitOfPressure,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util
from homeassistant.util.variance import ignore_variance

from . import VehicleFleetConfigEntry
from .const import DOMAIN, STATE_ONLINE, VEHICLE_STATES, WALL_CONNECTOR_STATE_OPTIONS
from .energy import EnergySiteCoordinator, fault_text, status_text, vin_last6
from .entity import ChargingHistoryEntity, VehicleFleetEntity, WallConnectorEntity
from .usage_sensor import USAGE_DESCRIPTIONS, UsageSensor

PARALLEL_UPDATES = 0

CHARGE_STATES = {
    "Starting": "starting",
    "Charging": "charging",
    "Stopped": "stopped",
    "Complete": "complete",
    "Disconnected": "disconnected",
    "NoPower": "no_power",
}


@dataclass(frozen=True, kw_only=True)
class VehicleFleetSensorDescription(SensorEntityDescription):
    """Sensor description with a value transform."""

    value_fn: Callable[[Any], StateType] = lambda x: x
    unavailable_if_none: bool = False
    # Route and gear values are only trusted while the car is online: a sleeping
    # car keeps its last values, which would show a finished trip.
    online_only: bool = False


@dataclass(frozen=True, kw_only=True)
class VehicleFleetTimeDescription(SensorEntityDescription):
    """A remaining-time field shown as a timestamp (now + minutes)."""

    variance: int = 1


# Fields where Tesla's null is a real answer (parked: speed 0, no gear).
NULL_MEANS_VALUE = frozenset({"drive_state_speed", "drive_state_shift_state"})
GEARS = {"P": "parked", "D": "drive", "R": "reverse", "N": "neutral"}
COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
MAX_STATE_LEN = 255


def _text(value: Any) -> StateType:
    """A non-empty text state, cut to Home Assistant's 255 character limit."""
    if isinstance(value, str) and value.strip():
        return value.strip()[:MAX_STATE_LEN]
    return None


def _compass(heading: Any) -> str | None:
    """Eight-point compass name for a heading in degrees."""
    if isinstance(heading, bool) or not isinstance(heading, int | float):
        return None
    return COMPASS[int(((heading % 360) + 22.5) // 45) % 8]


def _tire(pos: str) -> VehicleFleetSensorDescription:
    return VehicleFleetSensorDescription(
        key=f"vehicle_state_tpms_pressure_{pos}",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPressure.BAR,
        suggested_unit_of_measurement=UnitOfPressure.PSI,
        device_class=SensorDeviceClass.PRESSURE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
    )


DESCRIPTIONS: tuple[VehicleFleetSensorDescription, ...] = (
    VehicleFleetSensorDescription(
        key="charge_state_charging_state",
        options=list(CHARGE_STATES.values()),
        device_class=SensorDeviceClass.ENUM,
        value_fn=lambda v: CHARGE_STATES.get(v) if isinstance(v, str) else None,
    ),
    VehicleFleetSensorDescription(
        key="charge_state_battery_level",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
    ),
    VehicleFleetSensorDescription(
        key="charge_state_battery_range",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.MILES,
        device_class=SensorDeviceClass.DISTANCE,
        suggested_display_precision=1,
    ),
    VehicleFleetSensorDescription(
        key="charge_state_charge_limit_soc",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
    ),
    VehicleFleetSensorDescription(
        key="charge_state_charger_power",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
    ),
    VehicleFleetSensorDescription(
        key="charge_state_charge_energy_added",
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        suggested_display_precision=1,
    ),
    VehicleFleetSensorDescription(
        key="charge_state_charge_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfSpeed.MILES_PER_HOUR,
        device_class=SensorDeviceClass.SPEED,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    VehicleFleetSensorDescription(
        key="climate_state_inside_temp",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        suggested_display_precision=1,
    ),
    VehicleFleetSensorDescription(
        key="climate_state_outside_temp",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        suggested_display_precision=1,
    ),
    VehicleFleetSensorDescription(
        key="drive_state_speed",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfSpeed.MILES_PER_HOUR,
        device_class=SensorDeviceClass.SPEED,
        value_fn=lambda v: v or 0,
    ),
    VehicleFleetSensorDescription(
        key="drive_state_active_route_miles_to_arrival",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.MILES,
        device_class=SensorDeviceClass.DISTANCE,
        unavailable_if_none=True,
    ),
    VehicleFleetSensorDescription(
        key="vehicle_state_odometer",
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfLength.MILES,
        device_class=SensorDeviceClass.DISTANCE,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    _tire("fl"),
    _tire("fr"),
    _tire("rl"),
    _tire("rr"),
    VehicleFleetSensorDescription(
        key="state",
        options=list(VEHICLE_STATES),
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda v: v if v in VEHICLE_STATES else None,
    ),
)

# Created only when the Location option is on; the coordinator drops the source
# fields when it is off. Each one is unavailable when Tesla does not send the field.
LOCATION_DESCRIPTIONS: tuple[VehicleFleetSensorDescription, ...] = (
    VehicleFleetSensorDescription(
        key="drive_state_active_route_destination",
        value_fn=_text,
        unavailable_if_none=True,
        online_only=True,
    ),
    VehicleFleetSensorDescription(
        key="drive_state_active_route_traffic_minutes_delay",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        suggested_display_precision=0,
        unavailable_if_none=True,
        online_only=True,
    ),
    VehicleFleetSensorDescription(
        key="drive_state_active_route_energy_at_arrival",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        unavailable_if_none=True,
        online_only=True,
    ),
    VehicleFleetSensorDescription(
        key="drive_state_shift_state",
        options=list(GEARS.values()),
        device_class=SensorDeviceClass.ENUM,
        # Fleet sends null while parked; the key itself is present on an online read.
        value_fn=lambda v: GEARS.get(v, None) if isinstance(v, str) else "parked",
        online_only=True,
    ),
    VehicleFleetSensorDescription(
        key="drive_state_heading",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=DEGREE,
        suggested_display_precision=0,
        unavailable_if_none=True,
    ),
)

TIME_DESCRIPTIONS: tuple[VehicleFleetTimeDescription, ...] = (
    VehicleFleetTimeDescription(
        key="charge_state_minutes_to_full_charge",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        variance=4,
    ),
    VehicleFleetTimeDescription(
        key="drive_state_active_route_minutes_to_arrival",
        device_class=SensorDeviceClass.TIMESTAMP,
        variance=1,
    ),
)


def wall_connector_device(coordinator: EnergySiteCoordinator, din: str) -> DeviceInfo:
    """A device per Wall Connector, keyed by din."""
    suffix = din[-4:] if len(din) >= 4 else din
    return DeviceInfo(
        identifiers={(DOMAIN, f"wall-connector:{din}")},
        manufacturer="Tesla",
        name=f"Wall Connector {suffix}",
        model="Wall Connector",
    )


def _wall_connector_entities(coordinator: EnergySiteCoordinator, din: str) -> list[SensorEntity]:
    device = wall_connector_device(coordinator, din)
    return [
        WallConnectorVinSensor(coordinator, din, device),
        WallConnectorStateSensor(coordinator, din, device),
        WallConnectorStatusSensor(coordinator, din, device),
        WallConnectorPowerSensor(coordinator, din, device),
        WallConnectorFaultSensor(coordinator, din, device),
        WallConnectorSessionEnergySensor(coordinator, din, device),
        WallConnectorLastSessionSensor(coordinator, din, device),
        WallConnectorLastSessionEnergySensor(coordinator, din, device),
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VehicleFleetConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors."""
    entities: list[SensorEntity] = []
    for vehicle in entry.runtime_data.vehicles:
        entities.extend(VehicleFleetSensor(vehicle, d) for d in DESCRIPTIONS)
        entities.extend(VehicleFleetTimeSensor(vehicle, d) for d in TIME_DESCRIPTIONS)
        if entry.runtime_data.location:
            entities.extend(
                VehicleFleetHeadingSensor(vehicle, d)
                if d.key == "drive_state_heading"
                else VehicleFleetSensor(vehicle, d)
                for d in LOCATION_DESCRIPTIONS
            )
        entities.append(VehicleFleetDataAgeSensor(vehicle))
        entities.append(VehicleFleetDataAsOfSensor(vehicle))
        if vehicle.history is not None:
            entities.append(LastChargeSessionSensor(vehicle))
            entities.append(ChargingHistoryUpdatedSensor(vehicle))
    data = entry.runtime_data
    entities.extend(
        UsageSensor(data.usage, data.usage_device, entry.entry_id, description)
        for description in USAGE_DESCRIPTIONS
    )
    known_dins: set[str] = set()
    for site in data.energy_sites:
        for din in site.coordinator.dins():
            known_dins.add(din)
            entities.extend(_wall_connector_entities(site.coordinator, din))

    @callback
    def _add_new_connectors() -> None:
        new: list[SensorEntity] = []
        for site in entry.runtime_data.energy_sites:
            for din in site.coordinator.dins():
                if din in known_dins:
                    continue
                known_dins.add(din)
                new.extend(_wall_connector_entities(site.coordinator, din))
        if new:
            async_add_entities(new)

    async_add_entities(entities)
    for site in data.energy_sites:
        entry.async_on_unload(site.coordinator.async_add_listener(_add_new_connectors))


class VehicleFleetSensor(VehicleFleetEntity, SensorEntity):
    """A value sensor. Keeps its last value while the car sleeps."""

    entity_description: VehicleFleetSensorDescription

    def __init__(self, vehicle, description: VehicleFleetSensorDescription) -> None:
        """Initialize."""
        super().__init__(vehicle, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Hide route distance when there is no active route."""
        if not super().available:
            return False
        if self.entity_description.online_only and self.get("state") != STATE_ONLINE:
            return False
        if self.entity_description.unavailable_if_none and self._value is None:
            return False
        if self.entity_description.key == "drive_state_shift_state":
            # The key is missing (not just null) when Tesla sent no drive state.
            return "drive_state_shift_state" in (self.coordinator.data or {})
        return True

    @property
    def native_value(self) -> StateType:
        """Return the (last known) value.

        ``drive_state_speed`` is null while parked; the value function turns
        that into 0, matching HA core tesla_fleet. ``drive_state_shift_state``
        is null in the same way and becomes ``parked``. Other sensors stay
        unknown when the field is missing.
        """
        value = self._value
        if value is None and self.entity_description.key not in NULL_MEANS_VALUE:
            return None
        return self.entity_description.value_fn(value)


class VehicleFleetHeadingSensor(VehicleFleetSensor):
    """Heading in degrees, with the compass direction as an attribute."""

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Eight-point compass direction (N, NE, ...)."""
        return {"compass": _compass(self._value)}


class VehicleFleetTimeSensor(VehicleFleetEntity, SensorEntity):
    """Remaining minutes, shown as a completion timestamp (same as HA core)."""

    entity_description: VehicleFleetTimeDescription
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, vehicle, description: VehicleFleetTimeDescription) -> None:
        """Initialize."""
        super().__init__(vehicle, description.key)
        self.entity_description = description
        self._get_timestamp = ignore_variance(
            func=lambda value: dt_util.now() + timedelta(minutes=value),
            ignored_variance=timedelta(minutes=description.variance),
        )

    @property
    def available(self) -> bool:
        """Unavailable when there is no remaining time (no charge / no route)."""
        value = self._value
        return super().available and isinstance(value, int | float) and value > 0

    @property
    def native_value(self) -> datetime | None:
        """Return now + remaining minutes, with small changes ignored."""
        if not self.available:
            return None
        return self._get_timestamp(self._value)


class VehicleFleetDataAgeSensor(VehicleFleetEntity, SensorEntity):
    """When vehicle data was last read (the car was online at that time)."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "data_age")

    @property
    def native_value(self) -> datetime | None:
        """Return the last vehicle_data time."""
        return self.coordinator.data_updated

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Billed vehicle_data reads made since HA started (this entry)."""
        return {"vehicle_data_reads_since_start": self.coordinator.vehicle_data_calls}


class VehicleFleetDataAsOfSensor(VehicleFleetEntity, SensorEntity):
    """When the values shown were measured: the last live read, or Tesla's cached copy.

    While the car is not online the values are the last known ones; the attributes
    say so (``is_cached``) and where they came from (``data_source``: ``live``,
    ``tesla_cache`` or ``stored``), so a card can read "Asleep, showing values
    from <time>".
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "data_as_of")

    @property
    def native_value(self) -> datetime | None:
        """When the shown values were measured."""
        return self.coordinator.data_as_of

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Whether the values are last known ones, and their source."""
        return {
            "is_cached": bool(self.get("is_cached")),
            "data_source": self.get("data_source"),
            "cached_data_reads_since_start": self.coordinator.cached_data_calls,
        }


class LastChargeSessionSensor(ChargingHistoryEntity, SensorEntity):
    """Energy of the last public or Supercharger session, from Tesla's charging history.

    The attributes carry the rest of the summary (time, cost, location type) and a
    bounded ``sessions`` list for a chart card. ``sessions`` is kept out of the
    recorder, so the database stays small. Nothing here ever reads the API: the
    coordinator reads once a day and once after an unplug.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 1
    _unrecorded_attributes = frozenset({"sessions"})

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "last_charge_session")

    @property
    def _sessions(self) -> list[dict[str, Any]]:
        sessions = (self.coordinator.data or {}).get("sessions")
        return sessions if isinstance(sessions, list) else []

    @property
    def native_value(self) -> float | None:
        """kWh of the newest session, or None when there is none."""
        return self._sessions[0].get("energy_kwh") if self._sessions else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Last session summary, the vehicle ids, and the recent sessions."""
        last = self._sessions[0] if self._sessions else {}
        data = self.coordinator.data or {}
        return {
            "started": last.get("started"),
            "ended": last.get("ended"),
            "cost": last.get("cost"),
            "currency": last.get("currency"),
            "location": last.get("location"),
            "location_type": last.get("location_type"),
            "session_id": last.get("session_id"),
            "session_count": len(self._sessions),
            "status": data.get("status"),
            "fetched_at": data.get("fetched_at"),
            "vin": self.vehicle.vin,
            "vin_last6": vin_last6(self.vehicle.vin),
            "sessions": self._sessions,
        }


class ChargingHistoryUpdatedSensor(ChargingHistoryEntity, SensorEntity):
    """When charging history was last read from Tesla (not when the card was viewed)."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "charging_history_updated")

    @property
    def native_value(self) -> datetime | None:
        """Time of the last answered read, saved across restarts."""
        return self.coordinator.last_fetch

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Last outcome, and the reads made since HA started."""
        return {
            "status": self.coordinator.status,
            "unplug_read_pending": self.coordinator.unplug_pending,
            "reads_since_start": self.coordinator.calls,
            "attempts_since_start": self.coordinator.attempts,
            "sessions_skipped": self.coordinator.sessions_skipped,
            "last_error": self.coordinator.last_error,
            "last_error_at": (
                self.coordinator.last_error_at.isoformat()
                if self.coordinator.last_error_at
                else None
            ),
        }


class WallConnectorVinSensor(WallConnectorEntity, SensorEntity):
    """VIN of the vehicle on the cable; unknown when unplugged."""

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_vin", device)

    @property
    def native_value(self) -> str | None:
        """Last six of the VIN, or None when nothing is plugged in."""
        return self.connector().get("vin_last6")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Full VIN and any SID-like field Tesla included."""
        data = self.connector()
        attrs: dict[str, Any] = {
            "vin": data.get("vin"),
            "din": self.din,
        }
        for key in ("sid", "vehicle_id", "vehicle_sid", "session_id", "charge_session_id"):
            if key in data:
                attrs[key] = data[key]
        return attrs


class WallConnectorStateSensor(WallConnectorEntity, SensorEntity):
    """Mapped wall_connector_state; raw code kept as an attribute."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = WALL_CONNECTOR_STATE_OPTIONS

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_state", device)

    @property
    def native_value(self) -> str | None:
        """Enum string for captured codes; unknown for any other value."""
        return self.connector().get("state")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The raw wall_connector_state integer."""
        return {"wall_connector_state": self.connector().get("wall_connector_state")}


class WallConnectorStatusSensor(WallConnectorEntity, SensorEntity):
    """One plain-words line: state, power while charging, and any fault."""

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_status", device)

    @property
    def native_value(self) -> str | None:
        """For example "Charging at 7.2 kW" or "Plugged in, not charging"."""
        return status_text(self.connector())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Raw state and fault codes, and which endpoint answered."""
        data = self.connector()
        return {
            "state": data.get("state"),
            "wall_connector_state": data.get("wall_connector_state"),
            "wall_connector_fault_state": data.get("wall_connector_fault_state"),
            "source": data.get("status_source"),
            "updated_at": data.get("updated_at"),
            "din": self.din,
        }


class WallConnectorPowerSensor(WallConnectorEntity, SensorEntity):
    """Live power reported by live_status (watts, shown in kW)."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_power", device)

    @property
    def native_value(self) -> float | None:
        """Power in watts."""
        return self.connector().get("wall_connector_power")


class WallConnectorFaultSensor(WallConnectorEntity, SensorEntity):
    """Raw wall_connector_fault_state (no stable public enum)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_fault_state", device)

    @property
    def native_value(self) -> int | None:
        """The raw fault code."""
        return self.connector().get("wall_connector_fault_state")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Plain words: None when the code means no fault."""
        return {"fault": fault_text(self.connector().get("wall_connector_fault_state"))}


class WallConnectorLastSessionSensor(WallConnectorEntity, SensorEntity):
    """Last VIN seen on this connector, kept after unplug."""

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_last_session_vin", device)

    @property
    def native_value(self) -> str | None:
        """Last six of the last session VIN."""
        data = self.connector()
        return data.get("last_session_vin_last6") or vin_last6(data.get("last_session_vin"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Full last-session VIN and when that session was last seen."""
        data = self.connector()
        return {
            "vin": data.get("last_session_vin"),
            "last_session_at": data.get("last_session_at"),
            "din": self.din,
        }


class WallConnectorSessionEnergySensor(WallConnectorEntity, SensorEntity):
    """Energy delivered in the current session (kWh). Resets at plug-in."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_session_energy", device)

    @property
    def native_value(self) -> float | None:
        """Session energy in kWh, or None before the first session."""
        value = self.connector().get("session_energy")
        return value if isinstance(value, int | float) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Full VIN, when this session started, and how energy was measured."""
        data = self.connector()
        return {
            "vin": data.get("vin") or data.get("last_session_vin"),
            "vin_last6": data.get("vin_last6") or data.get("last_session_vin_last6"),
            "din": self.din,
            "started": data.get("session_started"),
            "energy_source": data.get("energy_source"),
        }


class WallConnectorLastSessionEnergySensor(WallConnectorEntity, SensorEntity):
    """Energy delivered in the last completed session (kWh)."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: EnergySiteCoordinator, din: str, device: DeviceInfo) -> None:
        """Initialize."""
        super().__init__(coordinator, din, "wall_connector_last_session_energy", device)

    @property
    def native_value(self) -> float | None:
        """Last session energy in kWh, or None before a session has ended."""
        value = self.connector().get("last_session_energy")
        return value if isinstance(value, int | float) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Full VIN of the car that charged, plus session start and end."""
        data = self.connector()
        return {
            "vin": data.get("last_session_energy_vin") or data.get("last_session_vin"),
            "vin_last6": data.get("last_session_energy_vin_last6") or data.get("last_session_vin_last6"),
            "din": self.din,
            "started": data.get("last_session_started"),
            "ended": data.get("last_session_ended"),
            "energy_source": data.get("last_session_energy_source"),
        }

