"""Command platforms stay unimported while commands are off. Placeholder identifiers only."""

from __future__ import annotations

import sys

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet import COMMAND_PLATFORMS, PLATFORMS, platforms_for

from .conftest import PROXY, make_entry, mock_fleet, setup_entry
from .test_commands import CMD_OPTS, COMMAND_DOMAINS

COMMAND_PLATFORM_MODULES = tuple(
    f"custom_components.vehicle_fleet.{platform.value}" for platform in COMMAND_PLATFORMS
)
READ_PLATFORM_MODULES = (
    "custom_components.vehicle_fleet.sensor",
    "custom_components.vehicle_fleet.binary_sensor",
    "custom_components.vehicle_fleet.device_tracker",
    "custom_components.vehicle_fleet.update",
)


def _drop_command_platform_modules() -> None:
    for name in COMMAND_PLATFORM_MODULES:
        sys.modules.pop(name, None)


def test_platforms_for_omits_command_platforms_when_disabled() -> None:
    """Fail closed: climate, lock, switch and button are not in the setup list."""
    enabled = platforms_for(True)
    disabled = platforms_for(False)
    assert enabled == list(PLATFORMS)
    assert Platform.CLIMATE in enabled
    assert Platform.LOCK in enabled
    assert Platform.SWITCH in enabled
    assert Platform.BUTTON in enabled
    assert COMMAND_PLATFORMS.isdisjoint(disabled)
    assert Platform.SENSOR in disabled
    assert Platform.BINARY_SENSOR in disabled
    assert Platform.DEVICE_TRACKER in disabled
    assert Platform.UPDATE in disabled
    assert set(disabled) | COMMAND_PLATFORMS == set(PLATFORMS)


def test_device_tracker_imports_tracker_entity_from_package() -> None:
    """TrackerEntity must come from the package, not the deprecated config_entry alias."""
    from pathlib import Path

    from homeassistant.components.device_tracker import TrackerEntity as PackageTrackerEntity

    from custom_components.vehicle_fleet import device_tracker as module

    assert "device_tracker.config_entry" not in Path(module.__file__).read_text()
    assert module.TrackerEntity is PackageTrackerEntity


async def test_command_platforms_not_imported_when_commands_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """Read-only setup must not import or load climate, lock, switch or button."""
    _drop_command_platform_modules()
    mock_fleet(aioclient_mock, "online")
    entry = make_entry()
    await setup_entry(hass, entry)

    for name in COMMAND_PLATFORM_MODULES:
        assert name not in sys.modules
    for name in READ_PLATFORM_MODULES:
        assert name in sys.modules

    entities = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert entities
    assert not [e for e in entities if e.domain in COMMAND_DOMAINS]


async def test_command_platforms_imported_when_commands_on(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """Enabling commands is what imports and loads the command platforms."""
    _drop_command_platform_modules()
    mock_fleet(aioclient_mock, "online")
    entry = make_entry(CMD_OPTS)
    await setup_entry(hass, entry)

    for name in COMMAND_PLATFORM_MODULES:
        assert name in sys.modules

    entities = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    domains = {e.domain for e in entities}
    assert set(COMMAND_DOMAINS) <= domains
    assert hass.states.get("climate.example_car_climate") is not None
    assert hass.states.get("lock.example_car_lock") is not None


async def test_climate_uses_native_temperature_properties(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The climate entity implements the post-2026.11 native_ temperature API."""
    mock_fleet(aioclient_mock, "online")
    await setup_entry(hass, make_entry({"commands_enabled": True, "proxy_url": PROXY}))
    state = hass.states.get("climate.example_car_climate")
    assert state is not None
    assert state.attributes.get("current_temperature") == 21.5
    assert state.attributes.get("temperature") == 20.0

    from custom_components.vehicle_fleet.climate import VehicleFleetClimate

    assert "native_current_temperature" in VehicleFleetClimate.__dict__
    assert "native_target_temperature" in VehicleFleetClimate.__dict__
    assert "_attr_native_temperature_unit" in VehicleFleetClimate.__dict__
    # Aliases so Home Assistant before 2026.11 still reads temperatures.
    assert (
        VehicleFleetClimate.__dict__["current_temperature"]
        is VehicleFleetClimate.__dict__["native_current_temperature"]
    )
    assert (
        VehicleFleetClimate.__dict__["target_temperature"]
        is VehicleFleetClimate.__dict__["native_target_temperature"]
    )
