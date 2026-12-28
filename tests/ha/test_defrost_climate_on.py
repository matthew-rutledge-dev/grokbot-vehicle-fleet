"""0.9.17: turning max defrost on records climate on. Mocked HTTP only; nothing real is contacted."""

from __future__ import annotations

import pytest
from homeassistant.components.select import ATTR_OPTION, SERVICE_SELECT_OPTION
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_OFF, SERVICE_TURN_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .conftest import calls_to
from .test_command_entities import (
    DEFROST,
    SEAT_FL,
    WHEEL,
    assert_only_proxy_posts,
    ok,
    posts,
    setup_on,
)

CLIMATE = "climate.example_car_climate"


async def turn(hass: HomeAssistant, entity_id: str, on: bool) -> None:
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON if on else SERVICE_TURN_OFF, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


async def seat(hass: HomeAssistant, option: str = "medium") -> None:
    await hass.services.async_call(
        SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: SEAT_FL, ATTR_OPTION: option}, blocking=True
    )


async def test_defrost_on_with_climate_off_lets_seat_heater_through(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Climate off: after max defrost is accepted, the driver seat heater is sent."""
    await setup_on(hass, aioclient_mock, climate_on=False)
    assert hass.states.get(CLIMATE).state == "off"
    with pytest.raises(ServiceValidationError):
        await seat(hass)
    assert posts(aioclient_mock, "remote_seat_heater_request") == []

    ok(aioclient_mock, "set_preconditioning_max")
    await turn(hass, DEFROST, True)
    assert hass.states.get(DEFROST).state == "on"
    assert hass.states.get(CLIMATE).state == "heat_cool"

    ok(aioclient_mock, "remote_seat_heater_request")
    await seat(hass)
    assert len(posts(aioclient_mock, "remote_seat_heater_request")) == 1
    assert hass.states.get(SEAT_FL).state == "medium"
    # Climate was never started by a separate command.
    assert posts(aioclient_mock, "auto_conditioning_start") == []
    assert_only_proxy_posts(aioclient_mock)


async def test_defrost_on_with_climate_off_lets_steering_wheel_heater_through(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Climate off: after max defrost is accepted, the steering wheel heater is sent."""
    await setup_on(hass, aioclient_mock, climate_on=False)
    with pytest.raises(ServiceValidationError):
        await turn(hass, WHEEL, True)
    assert posts(aioclient_mock, "remote_steering_wheel_heater_request") == []

    ok(aioclient_mock, "set_preconditioning_max")
    await turn(hass, DEFROST, True)
    assert hass.states.get(CLIMATE).state == "heat_cool"

    ok(aioclient_mock, "remote_steering_wheel_heater_request")
    await turn(hass, WHEEL, True)
    assert [c[2] for c in posts(aioclient_mock, "remote_steering_wheel_heater_request")] == [{"on": True}]
    assert posts(aioclient_mock, "auto_conditioning_start") == []
    assert_only_proxy_posts(aioclient_mock)


async def test_defrost_off_does_not_clear_climate_on(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Turning max defrost off leaves climate on (the car keeps climate running)."""
    await setup_on(hass, aioclient_mock, climate_on=False)
    ok(aioclient_mock, "set_preconditioning_max")
    await turn(hass, DEFROST, True)
    assert hass.states.get(CLIMATE).state == "heat_cool"
    await turn(hass, DEFROST, False)
    assert hass.states.get(DEFROST).state == "off"
    assert hass.states.get(CLIMATE).state == "heat_cool"

    ok(aioclient_mock, "remote_seat_heater_request")
    await seat(hass)
    assert len(posts(aioclient_mock, "remote_seat_heater_request")) == 1
    assert posts(aioclient_mock, "auto_conditioning_stop") == []


async def test_defrost_off_while_climate_off_stays_off(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Turning defrost off never changes the climate state either way."""
    await setup_on(hass, aioclient_mock, climate_on=False)
    ok(aioclient_mock, "set_preconditioning_max")
    await turn(hass, DEFROST, False)
    assert hass.states.get(CLIMATE).state == "off"


@pytest.mark.parametrize("refused", ["rejected", "offline"])
async def test_failed_defrost_on_leaves_climate_untouched(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, refused: str
) -> None:
    """A refused or failed defrost-on leaves climate off, defrost off, and heaters refused."""
    entry = await setup_on(hass, aioclient_mock, climate_on=False)
    if refused == "rejected":
        ok(aioclient_mock, "set_preconditioning_max", reason="could_not_execute", result=False)
    else:
        from .conftest import PROXY, VIN

        aioclient_mock.post(
            f"{PROXY}/api/1/vehicles/{VIN}/command/set_preconditioning_max", status=408, json={"error": "offline"}
        )
    with pytest.raises(HomeAssistantError):
        await turn(hass, DEFROST, True)
    assert len(posts(aioclient_mock, "set_preconditioning_max")) == 1
    assert hass.states.get(DEFROST).state == "off"
    assert hass.states.get(CLIMATE).state == "off"
    coordinator = entry.runtime_data.vehicles[0].coordinator
    assert coordinator.data["climate_state_is_climate_on"] is False

    with pytest.raises(ServiceValidationError):
        await seat(hass)
    with pytest.raises(ServiceValidationError):
        await turn(hass, WHEEL, True)
    assert posts(aioclient_mock, "remote_seat_heater_request") == []
    assert posts(aioclient_mock, "remote_steering_wheel_heater_request") == []
    assert calls_to(aioclient_mock, "wake_up", "post") == []
