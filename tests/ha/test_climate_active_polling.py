"""0.9.18: poll every 2 minutes while climate is on and the car is online.

Mocked HTTP only; nothing real is contacted. Placeholder identifiers only.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.components.climate import (
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_OFF, SERVICE_TURN_ON
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet.const import CLIMATE_ACTIVE_INTERVAL

from .conftest import VIN, calls_to, mock_fleet
from .test_command_entities import DEFROST, data, ok

CLIMATE = "climate.example_car_climate"
PARKED = {"scan_interval_minutes": 30}


def coordinator(hass: HomeAssistant, entry) -> Any:
    return entry.runtime_data.vehicles[0].coordinator


def summaries(aioclient_mock: AiohttpClientMocker) -> int:
    return len(calls_to(aioclient_mock, f"/vehicles/{VIN}"))


async def advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def climate_call(hass: HomeAssistant, service: str, **extra: Any) -> None:
    await hass.services.async_call(
        CLIMATE_DOMAIN, service, {ATTR_ENTITY_ID: CLIMATE, **extra}, blocking=True
    )


async def defrost(hass: HomeAssistant, on: bool) -> None:
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON if on else SERVICE_TURN_OFF, {ATTR_ENTITY_ID: DEFROST}, blocking=True
    )


def test_climate_active_interval_is_two_minutes() -> None:
    assert CLIMATE_ACTIVE_INTERVAL == timedelta(seconds=120)


async def _setup_parked(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, state: str = "online", climate_on: bool = False
):
    from .conftest import make_entry, setup_entry
    from .test_command_entities import CMD_OPTS

    mock_fleet(aioclient_mock, state, data(climate_on=climate_on))
    entry = make_entry({**CMD_OPTS, **PARKED})
    await setup_entry(hass, entry)
    return entry


async def test_parked_online_climate_off_polls_every_30_minutes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup_parked(hass, aioclient_mock, climate_on=False)
    coord = coordinator(hass, entry)
    assert coord.base_interval == timedelta(minutes=30)
    assert coord.update_interval == timedelta(minutes=30)
    before = summaries(aioclient_mock)
    await advance(hass, freezer, timedelta(minutes=5))
    assert summaries(aioclient_mock) == before
    await advance(hass, freezer, timedelta(minutes=26))
    assert summaries(aioclient_mock) == before + 1
    assert coord.update_interval == timedelta(minutes=30)


async def test_parked_online_climate_on_polls_every_2_minutes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup_parked(hass, aioclient_mock, climate_on=True)
    coord = coordinator(hass, entry)
    assert coord.update_interval == timedelta(minutes=2)
    before = summaries(aioclient_mock)
    reads = len(calls_to(aioclient_mock, "/vehicle_data"))
    await advance(hass, freezer, timedelta(seconds=110))
    assert summaries(aioclient_mock) == before
    await advance(hass, freezer, timedelta(seconds=15))
    assert summaries(aioclient_mock) == before + 1
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == reads + 1
    # Still on: stays at 2 minutes.
    await advance(hass, freezer, timedelta(minutes=2, seconds=5))
    assert summaries(aioclient_mock) == before + 2
    assert calls_to(aioclient_mock, "/wake_up", "post") == []


async def test_shorter_configured_interval_is_not_lengthened(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A configured interval shorter than 2 minutes wins while climate is on."""
    from .conftest import make_entry, setup_entry
    from .test_command_entities import CMD_OPTS

    mock_fleet(aioclient_mock, "online", data(climate_on=True))
    entry = make_entry({**CMD_OPTS, "scan_interval_minutes": 5})
    await setup_entry(hass, entry)
    coord = coordinator(hass, entry)
    # The options minimum is 5 minutes; simulate a faster base directly.
    coord.base_interval = timedelta(seconds=60)
    coord.set_value("climate_state_driver_temp_setting", 21.0)
    assert coord.update_interval == timedelta(seconds=60)
    before = summaries(aioclient_mock)
    await advance(hass, freezer, timedelta(seconds=65))
    assert summaries(aioclient_mock) == before + 1
    assert coord.update_interval == timedelta(seconds=60)


async def test_asleep_with_climate_on_in_cached_data_keeps_normal_interval(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Asleep: even if the last known climate state is on, no faster polling, no wake."""
    entry = await _setup_parked(hass, aioclient_mock, state="online", climate_on=True)
    coord = coordinator(hass, entry)
    assert coord.update_interval == timedelta(minutes=2)
    mock_fleet(aioclient_mock, "asleep")
    await advance(hass, freezer, timedelta(minutes=2, seconds=5))
    assert hass.states.get("sensor.example_car_vehicle_state").state == "asleep"
    assert coord.update_interval == timedelta(minutes=30)
    before = summaries(aioclient_mock)
    await advance(hass, freezer, timedelta(minutes=3))
    assert summaries(aioclient_mock) == before
    assert calls_to(aioclient_mock, "/vehicle_data") == []
    assert calls_to(aioclient_mock, "/wake_up", "post") == []


async def test_asleep_at_setup_keeps_normal_interval(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup_parked(hass, aioclient_mock, state="asleep", climate_on=True)
    coord = coordinator(hass, entry)
    assert coord.update_interval == timedelta(minutes=30)
    assert calls_to(aioclient_mock, "/vehicle_data") == []
    assert calls_to(aioclient_mock, "/wake_up", "post") == []


async def test_climate_turned_on_reschedules_next_poll_to_2_minutes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Parked 30-minute timer pending: turning climate on moves the next poll to ~2 minutes."""
    entry = await _setup_parked(hass, aioclient_mock, climate_on=False)
    coord = coordinator(hass, entry)
    await advance(hass, freezer, timedelta(minutes=10))
    assert coord.update_interval == timedelta(minutes=30)

    ok(aioclient_mock, "auto_conditioning_start")
    await climate_call(hass, SERVICE_TURN_ON)
    assert hass.states.get(CLIMATE).state == "heat_cool"
    assert coord.update_interval == timedelta(minutes=2)

    # The car now reports climate on and a warmer cabin.
    warm = data(climate_on=True)
    warm["climate_state"]["inside_temp"] = 23.0
    mock_fleet(aioclient_mock, "online", warm)
    await advance(hass, freezer, timedelta(seconds=110))
    assert summaries(aioclient_mock) == 0
    await advance(hass, freezer, timedelta(seconds=15))
    assert summaries(aioclient_mock) == 1
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1
    assert coord.update_interval == timedelta(minutes=2)
    assert calls_to(aioclient_mock, "/wake_up", "post") == []


async def test_hvac_mode_heat_cool_reschedules_next_poll(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup_parked(hass, aioclient_mock, climate_on=False)
    coord = coordinator(hass, entry)
    ok(aioclient_mock, "auto_conditioning_start")
    await climate_call(hass, SERVICE_SET_HVAC_MODE, hvac_mode="heat_cool")
    assert coord.update_interval == timedelta(minutes=2)
    mock_fleet(aioclient_mock, "online", data(climate_on=True))
    await advance(hass, freezer, timedelta(minutes=2, seconds=5))
    assert summaries(aioclient_mock) == 1


async def test_defrost_turned_on_reschedules_next_poll_to_2_minutes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup_parked(hass, aioclient_mock, climate_on=False)
    coord = coordinator(hass, entry)
    await advance(hass, freezer, timedelta(minutes=20))
    ok(aioclient_mock, "set_preconditioning_max")
    await defrost(hass, True)
    assert coord.update_interval == timedelta(minutes=2)
    mock_fleet(aioclient_mock, "online", data(climate_on=True))
    await advance(hass, freezer, timedelta(minutes=2, seconds=5))
    assert summaries(aioclient_mock) == 1
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1


async def test_climate_turned_off_reverts_to_parked_interval(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup_parked(hass, aioclient_mock, climate_on=True)
    coord = coordinator(hass, entry)
    assert coord.update_interval == timedelta(minutes=2)
    ok(aioclient_mock, "auto_conditioning_stop")
    await climate_call(hass, SERVICE_TURN_OFF)
    assert hass.states.get(CLIMATE).state == "off"
    assert coord.update_interval == timedelta(minutes=30)
    mock_fleet(aioclient_mock, "online", data(climate_on=False))
    await advance(hass, freezer, timedelta(minutes=3))
    assert summaries(aioclient_mock) == 0
    await advance(hass, freezer, timedelta(minutes=28))
    assert summaries(aioclient_mock) == 1
    assert coord.update_interval == timedelta(minutes=30)


async def test_climate_off_seen_by_poll_reverts_to_parked_interval(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Climate turned off elsewhere (Tesla app): the next 2-minute poll sees it and reverts."""
    entry = await _setup_parked(hass, aioclient_mock, climate_on=True)
    coord = coordinator(hass, entry)
    mock_fleet(aioclient_mock, "online", data(climate_on=False))
    await advance(hass, freezer, timedelta(minutes=2, seconds=5))
    assert summaries(aioclient_mock) == 1
    assert coord.update_interval == timedelta(minutes=30)
    await advance(hass, freezer, timedelta(minutes=5))
    assert summaries(aioclient_mock) == 1


async def test_other_optimistic_update_while_climate_on_keeps_2_minutes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup_parked(hass, aioclient_mock, climate_on=True)
    coord = coordinator(hass, entry)
    ok(aioclient_mock, "set_temps")
    await climate_call(hass, SERVICE_SET_TEMPERATURE, temperature=22)
    assert coord.update_interval == timedelta(minutes=2)


async def test_climate_started_after_car_woke_between_polls(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Last poll saw the car asleep; it woke since, and climate is started here.

    The command's own online check passes, so the next poll is 2 minutes out.
    """
    entry = await _setup_parked(hass, aioclient_mock, state="asleep", climate_on=False)
    coord = coordinator(hass, entry)
    assert coord.data["state"] == "asleep"
    mock_fleet(aioclient_mock, "online", data(climate_on=True))
    ok(aioclient_mock, "auto_conditioning_start")
    await climate_call(hass, SERVICE_TURN_ON)
    assert coord.update_interval == timedelta(minutes=2)
    await advance(hass, freezer, timedelta(minutes=2, seconds=5))
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1
    assert coord.update_interval == timedelta(minutes=2)
    assert calls_to(aioclient_mock, "/wake_up", "post") == []
