"""Cabin climate (command entity; only when commands are enabled)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import VehicleFleetConfigEntry
from .api import FleetError
from .const import DOMAIN
from .entity import VehicleFleetCommandEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VehicleFleetConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Fail closed: no entity unless commands are enabled."""
    if not entry.runtime_data.commands_enabled:
        return
    entities: list[ClimateEntity] = []
    for v in entry.runtime_data.vehicles:
        entities.append(VehicleFleetClimate(v))
        entities.append(VehicleFleetCabinOverheatProtection(v))
    async_add_entities(entities)


class VehicleFleetClimate(VehicleFleetCommandEntity, ClimateEntity):
    """Cabin climate on/off and driver/passenger temperature."""

    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT_COOL]
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    # Alias for Home Assistant before 2026.11. 2026.11+ prefers the native_
    # attribute when both are present and does not warn (removed in 2027.11).
    _attr_temperature_unit = _attr_native_temperature_unit
    _attr_min_temp = 15.0
    _attr_max_temp = 28.0
    _attr_target_temperature_step = 0.5
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, vehicle) -> None:
        """Initialize (same key as core: driver_temp)."""
        super().__init__(vehicle, "driver_temp")

    @property
    def hvac_mode(self) -> HVACMode | None:
        """On or off."""
        value = self.get("climate_state_is_climate_on")
        if value is None:
            return None
        return HVACMode.HEAT_COOL if value else HVACMode.OFF

    @property
    def native_current_temperature(self) -> float | None:
        """Inside temperature, in the device's unit."""
        return self.get("climate_state_inside_temp")

    @property
    def native_target_temperature(self) -> float | None:
        """Driver setting, in the device's unit."""
        return self.get("climate_state_driver_temp_setting")

    # Home Assistant before 2026.11 only reads the names without the native_
    # prefix. 2026.11+ uses the native_ names when a class provides both and
    # does not warn.
    current_temperature = native_current_temperature
    target_temperature = native_target_temperature

    async def async_turn_on(self) -> None:
        """Start climate (user action only)."""
        await self.send("auto_conditioning_start")
        self.coordinator.set_value("climate_state_is_climate_on", True)

    async def async_turn_off(self) -> None:
        """Stop climate (user action only)."""
        await self.send("auto_conditioning_stop")
        self.coordinator.set_value("climate_state_is_climate_on", False)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set on/off."""
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
        else:
            await self.async_turn_on()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set both seats' target temperature."""
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="missing_temperature"
            )
        await self.send("set_temps", {"driver_temp": temp, "passenger_temp": temp})
        self.coordinator.set_value("climate_state_driver_temp_setting", temp)
        if (mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            await self.async_set_hvac_mode(mode)


# Same states, modes and levels as Home Assistant core tesla_fleet.
COP_MODES: dict[str, HVACMode] = {
    "Off": HVACMode.OFF,
    "On": HVACMode.COOL,
    "FanOnly": HVACMode.FAN_ONLY,
}
# cop_activation_temperature string -> Celsius (plugin: low 30, medium 35, high 40).
COP_LEVELS: dict[str, int] = {"Low": 30, "Medium": 35, "High": 40}
COP_TEMP_TO_LEVEL: dict[int, str] = {30: "low", 35: "medium", 40: "high"}
# cop_temp numbers (plugin COP_PROTO / COP_REST, field-tested on a signed-command
# car). Signed commands through tesla-http-proxy need the protobuf enum (1/2/3);
# the Fleet API docs' 0/1/2 apply only to cars that do not take signed commands
# (the proxy forwards those unsigned).
COP_PROTO: dict[str, int] = {"low": 1, "medium": 2, "high": 3}
COP_REST: dict[str, int] = {"low": 0, "medium": 1, "high": 2}


class VehicleFleetCabinOverheatProtection(VehicleFleetCommandEntity, ClimateEntity):
    """Cabin overheat protection: off / on (A/C) / fan only, plus its level."""

    _attr_hvac_modes = list(COP_MODES.values())
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_temperature_unit = _attr_native_temperature_unit
    _attr_min_temp = float(COP_LEVELS["Low"])
    _attr_max_temp = float(COP_LEVELS["High"])
    _attr_target_temperature_step = 5.0

    def __init__(self, vehicle) -> None:
        """Initialize (same key as core)."""
        super().__init__(vehicle, "climate_state_cabin_overheat_protection")

    @property
    def supported_features(self) -> ClimateEntityFeature:
        """Level is settable only when the car says it supports it."""
        features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        if self.get("vehicle_config_cop_user_set_temp_supported"):
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Off, on or fan only."""
        return COP_MODES.get(self._value) if isinstance(self._value, str) else None

    @property
    def native_current_temperature(self) -> float | None:
        """Inside temperature."""
        return self.get("climate_state_inside_temp")

    @property
    def native_target_temperature(self) -> float | None:
        """Activation level as Celsius (30/35/40)."""
        level = self.get("climate_state_cop_activation_temperature")
        return COP_LEVELS.get(level) if isinstance(level, str) else None

    current_temperature = native_current_temperature
    target_temperature = native_target_temperature

    async def async_turn_on(self) -> None:
        """On with A/C."""
        await self.async_set_hvac_mode(HVACMode.COOL)

    async def async_turn_off(self) -> None:
        """Off."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """set_cabin_overheat_protection, same body as the plugin."""
        if hvac_mode == HVACMode.OFF:
            body, state = {"on": False, "fan_only": False}, "Off"
        elif hvac_mode == HVACMode.COOL:
            body, state = {"on": True, "fan_only": False}, "On"
        elif hvac_mode == HVACMode.FAN_ONLY:
            body, state = {"on": True, "fan_only": True}, "FanOnly"
        else:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_cop_mode"
            )
        await self.send("set_cabin_overheat_protection", body)
        self.coordinator.set_value(self.key, state)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """set_cop_temp: 30/35/40 C = low/medium/high."""
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="missing_temperature"
            )
        level = COP_TEMP_TO_LEVEL.get(int(temp)) if float(temp).is_integer() else None
        if level is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_cop_temp"
            )
        await self._ensure_online()
        # The cop_temp number depends on whether the car takes signed commands
        # (same rule as the plugin). Unknown = refuse; nothing is sent.
        try:
            status = await self.coordinator.client.fleet_status(self.vehicle.vin)
        except FleetError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"command": "set_cop_temp", "error": str(err)},
            ) from err
        required = status.get("command_protocol_required")
        if required is True:
            cop_temp = COP_PROTO[level]
        elif required is False:
            cop_temp = COP_REST[level]
        else:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cop_mapping_unknown"
            )
        await self.send_checked("set_cop_temp", {"cop_temp": cop_temp})
        self.coordinator.set_value("climate_state_cop_activation_temperature", level.capitalize())
        if (mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            await self.async_set_hvac_mode(mode)
