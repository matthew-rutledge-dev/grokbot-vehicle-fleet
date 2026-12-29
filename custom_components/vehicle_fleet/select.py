"""Seat heaters and climate keeper (command entities; only when commands are enabled).

Keys, options and seat positions match Home Assistant core ``tesla_fleet``.
The request body is exactly what the plugin's set_seat_heater tool sends
(mcp/vehicle-fleet/src/tools/commands.ts, seatHeaterBody): both the Fleet API
docs' field names (seat_position / seat_heater_level) and the names the stock
tesla-http-proxy has read (heater / level).

Seat heat only works with climate on. Climate is never started here; a level
above off is refused while the last known climate state is off.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import VehicleFleetConfigEntry
from .const import DOMAIN
from .entity import VehicleFleetCommandEntity

PARALLEL_UPDATES = 1

OPTIONS = ["off", "low", "medium", "high"]

# Same values as the plugin's set_climate_keeper_mode (its "on" is Keep mode).
KEEPER_COMMANDS = {"off": 0, "keep": 1, "dog": 2, "camp": 3}
# Fleet API climate_state.climate_keeper_mode -> option.
KEEPER_STATES = {"off": "off", "on": "keep", "dog": "dog", "camp": "camp"}

# Seat positions (Fleet API remote_seat_heater_request); same numbers as the
# plugin's SEATS map: driver/front_left 0, passenger/front_right 1, rear_left 2,
# rear_center 4, rear_right 5, third_row_left 7, third_row_right 8.
SEAT_FRONT_LEFT = 0
SEAT_FRONT_RIGHT = 1
SEAT_REAR_LEFT = 2
SEAT_REAR_CENTER = 4
SEAT_REAR_RIGHT = 5
SEAT_THIRD_ROW_LEFT = 7
SEAT_THIRD_ROW_RIGHT = 8


def seat_heater_body(position: int, level: int) -> dict[str, int]:
    """Same body as the plugin's seatHeaterBody (both key sets)."""
    return {
        "seat_position": position,
        "seat_heater_level": level,
        "heater": position,
        "level": level,
    }


def _rear(entity: VehicleFleetSeatHeater) -> bool:
    return entity.get("vehicle_config_rear_seat_heaters") != 0


def _rear_center(entity: VehicleFleetSeatHeater) -> bool:
    """Rear center only when the car has rear heaters and reports this key."""
    return _rear(entity) and entity.get("climate_state_seat_heater_rear_center") is not None


def _third_row(entity: VehicleFleetSeatHeater) -> bool:
    return entity.get("vehicle_config_third_row_seats") not in ("None", None)


@dataclass(frozen=True, kw_only=True)
class SeatHeaterDescription(SelectEntityDescription):
    """Seat heater: Fleet API seat position and when the seat exists."""

    position: int
    available_fn: Callable[[Any], bool] = lambda _: True


DESCRIPTIONS: tuple[SeatHeaterDescription, ...] = (
    SeatHeaterDescription(key="climate_state_seat_heater_left", position=SEAT_FRONT_LEFT),
    SeatHeaterDescription(key="climate_state_seat_heater_right", position=SEAT_FRONT_RIGHT),
    SeatHeaterDescription(
        key="climate_state_seat_heater_rear_left", position=SEAT_REAR_LEFT, available_fn=_rear
    ),
    SeatHeaterDescription(
        key="climate_state_seat_heater_rear_center",
        position=SEAT_REAR_CENTER,
        available_fn=_rear_center,
    ),
    SeatHeaterDescription(
        key="climate_state_seat_heater_rear_right", position=SEAT_REAR_RIGHT, available_fn=_rear
    ),
    SeatHeaterDescription(
        key="climate_state_seat_heater_third_row_left",
        position=SEAT_THIRD_ROW_LEFT,
        available_fn=_third_row,
        entity_registry_enabled_default=False,
    ),
    SeatHeaterDescription(
        key="climate_state_seat_heater_third_row_right",
        position=SEAT_THIRD_ROW_RIGHT,
        available_fn=_third_row,
        entity_registry_enabled_default=False,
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
    entities: list[SelectEntity] = []
    for v in entry.runtime_data.vehicles:
        entities.extend(VehicleFleetSeatHeater(v, d) for d in DESCRIPTIONS)
        entities.append(VehicleFleetClimateKeeper(v))
    async_add_entities(entities)


class VehicleFleetSeatHeater(VehicleFleetCommandEntity, SelectEntity):
    """One seat heater, level off/low/medium/high (0-3)."""

    entity_description: SeatHeaterDescription
    _attr_options = OPTIONS

    def __init__(self, vehicle, description: SeatHeaterDescription) -> None:
        """Initialize."""
        super().__init__(vehicle, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Unavailable when the car reports no such seat heater."""
        return super().available and self.entity_description.available_fn(self)

    @property
    def current_option(self) -> str | None:
        """Last known level. Tesla can report levels above 3, or "SNA"."""
        value = self._value
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return OPTIONS[max(0, min(value, len(OPTIONS) - 1))]

    async def async_select_option(self, option: str) -> None:
        """Send remote_seat_heater_request (user action only)."""
        level = OPTIONS.index(option)
        if level:
            self._require_climate_on()
        await self.send(
            "remote_seat_heater_request",
            seat_heater_body(self.entity_description.position, level),
        )
        self.coordinator.set_value(self.key, level)


class VehicleFleetClimateKeeper(VehicleFleetCommandEntity, SelectEntity):
    """Climate keeper: off, keep, dog (pet) or camp."""

    _attr_icon = "mdi:dog"

    def __init__(self, vehicle) -> None:
        """Initialize."""
        super().__init__(vehicle, "climate_state_climate_keeper_mode")
        self._attr_options = list(KEEPER_COMMANDS)

    @property
    def current_option(self) -> str | None:
        """Last known keeper mode."""
        value = self._value
        return KEEPER_STATES.get(value) if isinstance(value, str) else None

    async def async_select_option(self, option: str) -> None:
        """Send set_climate_keeper_mode (user action only)."""
        if option not in KEEPER_COMMANDS:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_climate_keeper_mode"
            )
        await self.send("set_climate_keeper_mode", {"climate_keeper_mode": KEEPER_COMMANDS[option]})
        # Only after the car accepted it; a refused command raises above.
        self.coordinator.set_value(self.key, "on" if option == "keep" else option)
        if option != "off":
            self.coordinator.set_value("climate_state_is_climate_on", True)
