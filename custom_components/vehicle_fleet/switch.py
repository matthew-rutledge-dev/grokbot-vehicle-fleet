"""Switches (command entities; only when commands are enabled)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import (
    SwitchDeviceClass,
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import VehicleFleetConfigEntry
from .entity import VehicleFleetCommandEntity

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class VehicleFleetSwitchDescription(SwitchEntityDescription):
    """Switch description: command names and bodies for on/off."""

    on_command: tuple[str, dict[str, Any]]
    off_command: tuple[str, dict[str, Any]]
    is_on: Callable[[Any], bool] = bool
    on_value: Any = True
    off_value: Any = False
    # Comfort commands the car only applies with climate on (never auto-started).
    on_requires_climate: bool = False
    # Commands the car answers by turning cabin climate on (max defrost). After
    # an accepted "on", record climate on too, so a seat or steering wheel
    # heater sent right after is not refused as "climate off".
    on_turns_climate_on: bool = False
    # Optional hardware feature: available only while the car reports the field.
    unavailable_if_none: bool = False


DESCRIPTIONS: tuple[VehicleFleetSwitchDescription, ...] = (
    VehicleFleetSwitchDescription(
        key="vehicle_state_sentry_mode",
        device_class=SwitchDeviceClass.SWITCH,
        on_command=("set_sentry_mode", {"on": True}),
        off_command=("set_sentry_mode", {"on": False}),
    ),
    VehicleFleetSwitchDescription(
        key="charge_state_charging_state",
        device_class=SwitchDeviceClass.SWITCH,
        on_command=("charge_start", {}),
        off_command=("charge_stop", {}),
        is_on=lambda v: v in ("Starting", "Charging"),
        on_value="Starting",
        off_value="Stopped",
    ),
    # Max defrost / preconditioning. Same body as the plugin's set_defrost_max.
    # defrost_mode is 0 off, 1 normal, 2 max.
    VehicleFleetSwitchDescription(
        key="climate_state_defrost_mode",
        device_class=SwitchDeviceClass.SWITCH,
        on_command=("set_preconditioning_max", {"on": True}),
        off_command=("set_preconditioning_max", {"on": False}),
        # Only max (2) is this switch's "on"; normal defrost (1) reads as off.
        is_on=lambda v: v == 2,
        on_value=2,
        off_value=0,
        on_turns_climate_on=True,
    ),
    # On/off only (plugin set_steering_wheel_heater). Core tesla_fleet uses a
    # heat-level select instead, but the stock tesla-http-proxy has no handler
    # for the heat-level command, so no level entity is offered.
    VehicleFleetSwitchDescription(
        key="climate_state_steering_wheel_heater",
        device_class=SwitchDeviceClass.SWITCH,
        on_command=("remote_steering_wheel_heater_request", {"on": True}),
        off_command=("remote_steering_wheel_heater_request", {"on": False}),
        on_requires_climate=True,
    ),
    # Bioweapon Defense Mode needs HEPA filtration; other cars omit this field.
    # Both directions are explicit user actions, so both set manual_override
    # (as Home Assistant core's teslemetry integration does).
    VehicleFleetSwitchDescription(
        key="climate_state_bioweapon_mode",
        device_class=SwitchDeviceClass.SWITCH,
        icon="mdi:biohazard",
        on_command=("set_bioweapon_mode", {"on": True, "manual_override": True}),
        off_command=("set_bioweapon_mode", {"on": False, "manual_override": True}),
        on_turns_climate_on=True,
        unavailable_if_none=True,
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
        VehicleFleetSwitch(v, d) for v in entry.runtime_data.vehicles for d in DESCRIPTIONS
    )


class VehicleFleetSwitch(VehicleFleetCommandEntity, SwitchEntity):
    """Command switch."""

    entity_description: VehicleFleetSwitchDescription

    def __init__(self, vehicle, description: VehicleFleetSwitchDescription) -> None:
        """Initialize."""
        super().__init__(vehicle, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Unavailable when the car does not report this optional feature."""
        if not super().available:
            return False
        if self.entity_description.unavailable_if_none:
            return self._value is not None
        return True

    @property
    def is_on(self) -> bool | None:
        """Last known state."""
        value = self._value
        return None if value is None else self.entity_description.is_on(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on (user action only)."""
        if self.entity_description.on_requires_climate:
            self._require_climate_on()
        await self.send(*self.entity_description.on_command)
        self.coordinator.set_value(self.key, self.entity_description.on_value)
        if self.entity_description.on_turns_climate_on:
            # Only after the car accepted it; a refused command raises above.
            self.coordinator.set_value("climate_state_is_climate_on", True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off (user action only)."""
        await self.send(*self.entity_description.off_command)
        self.coordinator.set_value(self.key, self.entity_description.off_value)
