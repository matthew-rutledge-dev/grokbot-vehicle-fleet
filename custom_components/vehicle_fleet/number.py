"""Numbers: charge current and charge limit (command entities; only when commands are enabled)."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE, PRECISION_WHOLE, UnitOfElectricCurrent
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import VehicleFleetConfigEntry
from .const import DOMAIN
from .entity import VehicleFleetCommandEntity

PARALLEL_UPDATES = 1

# Same bounds as the plugin's set_charging_amps tool (mcp/vehicle-fleet/src/tools/commands.ts).
MIN_CHARGING_AMPS = 1
MAX_CHARGING_AMPS = 48


@dataclass(frozen=True, kw_only=True)
class VehicleFleetNumberDescription(NumberEntityDescription):
    """Number description: command, body field and the keys that bound it.

    Keys, units and device classes match Home Assistant core ``tesla_fleet``.
    """

    command: str
    field: str
    hard_min: int
    hard_max: int
    min_key: str | None = None
    max_key: str | None = None


DESCRIPTIONS: tuple[VehicleFleetNumberDescription, ...] = (
    VehicleFleetNumberDescription(
        key="charge_state_charge_current_request",
        native_step=PRECISION_WHOLE,
        native_min_value=MIN_CHARGING_AMPS,
        native_max_value=32,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=NumberDeviceClass.CURRENT,
        mode=NumberMode.AUTO,
        command="set_charging_amps",
        field="charging_amps",
        hard_min=MIN_CHARGING_AMPS,
        hard_max=MAX_CHARGING_AMPS,
        max_key="charge_state_charge_current_request_max",
    ),
    VehicleFleetNumberDescription(
        key="charge_state_charge_limit_soc",
        native_step=PRECISION_WHOLE,
        native_min_value=50,
        native_max_value=100,
        native_unit_of_measurement=PERCENTAGE,
        device_class=NumberDeviceClass.BATTERY,
        mode=NumberMode.AUTO,
        command="set_charge_limit",
        field="percent",
        hard_min=50,
        hard_max=100,
        min_key="charge_state_charge_limit_soc_min",
        max_key="charge_state_charge_limit_soc_max",
    ),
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
        VehicleFleetNumber(v, d) for v in entry.runtime_data.vehicles for d in DESCRIPTIONS
    )


def _clamp(value: object, default: float, low: int, high: int) -> float:
    """A reported bound, kept inside the hard limits; default when missing."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return float(min(high, max(low, value)))


class VehicleFleetNumber(VehicleFleetCommandEntity, NumberEntity):
    """Charge current (A) or charge limit (%)."""

    entity_description: VehicleFleetNumberDescription

    def __init__(self, vehicle, description: VehicleFleetNumberDescription) -> None:
        """Initialize."""
        super().__init__(vehicle, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        """Last known value."""
        value = self._value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return value

    @property
    def native_min_value(self) -> float:
        """Car-reported minimum, inside the plugin's bounds."""
        d = self.entity_description
        if d.min_key is None:
            return float(d.native_min_value)
        return _clamp(self.get(d.min_key), d.native_min_value, d.hard_min, d.hard_max)

    @property
    def native_max_value(self) -> float:
        """Car-reported maximum, inside the plugin's bounds."""
        d = self.entity_description
        if d.max_key is None:
            return float(d.native_max_value)
        return _clamp(self.get(d.max_key), d.native_max_value, d.hard_min, d.hard_max)

    async def async_set_native_value(self, value: float) -> None:
        """Send one command (user action only). already_set counts as success."""
        d = self.entity_description
        target = int(round(value))
        if not d.hard_min <= target <= d.hard_max:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="value_out_of_range",
                translation_placeholders={
                    "value": str(target),
                    "min": str(d.hard_min),
                    "max": str(d.hard_max),
                },
            )
        await self.send(d.command, {d.field: target})
        self.coordinator.set_value(self.key, target)
