"""0.8.6 command entities: charge current/limit, defrost, overheat protection,
seat heaters, steering wheel heater. Mocked HTTP only; nothing real is contacted.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.components.number import ATTR_VALUE, SERVICE_SET_VALUE
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.components.select import ATTR_OPTION, SERVICE_SELECT_OPTION
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    ATTR_TEMPERATURE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet.api import CommandsDisabled, normalize_reason

from .conftest import (
    BASE,
    PROXY,
    VEHICLE_DATA,
    VIN,
    calls_to,
    make_entry,
    mock_fleet,
    setup_entry,
)

CMD_OPTS = {"commands_enabled": True, "proxy_url": PROXY}
CMD = f"{PROXY}/api/1/vehicles/{VIN}/command"
FLEET_STATUS_URL = f"{BASE}/api/1/vehicles/fleet_status"

CURRENT = "number.example_car_charge_current"
LIMIT = "number.example_car_charge_limit"
DEFROST = "switch.example_car_defrost"
WHEEL = "switch.example_car_steering_wheel_heater"
COP = "climate.example_car_cabin_overheat_protection"
SEAT_FL = "select.example_car_seat_heater_front_left"
SEAT_FR = "select.example_car_seat_heater_front_right"
SEAT_RL = "select.example_car_seat_heater_rear_left"
SEAT_RC = "select.example_car_seat_heater_rear_center"
SEAT_RR = "select.example_car_seat_heater_rear_right"
SEAT_3L = "select.example_car_seat_heater_third_row_left"
SEAT_3R = "select.example_car_seat_heater_third_row_right"

NEW_ENTITY_KEYS = {
    ("number", "charge_state_charge_current_request"),
    ("number", "charge_state_charge_limit_soc"),
    ("switch", "climate_state_defrost_mode"),
    ("switch", "climate_state_steering_wheel_heater"),
    ("climate", "climate_state_cabin_overheat_protection"),
    ("select", "climate_state_seat_heater_left"),
    ("select", "climate_state_seat_heater_right"),
    ("select", "climate_state_seat_heater_rear_left"),
    ("select", "climate_state_seat_heater_rear_center"),
    ("select", "climate_state_seat_heater_rear_right"),
    ("select", "climate_state_seat_heater_third_row_left"),
    ("select", "climate_state_seat_heater_third_row_right"),
}


def data(climate_on: bool = True, **vehicle_config: Any) -> dict[str, Any]:
    """Vehicle data with the fields the new entities read."""
    d = copy.deepcopy(VEHICLE_DATA)
    d["charge_state"].update(
        {
            "charge_current_request": 16,
            "charge_current_request_max": 32,
            "charge_limit_soc_min": 50,
            "charge_limit_soc_max": 100,
        }
    )
    d["climate_state"].update(
        {
            "is_climate_on": climate_on,
            "defrost_mode": 0,
            "steering_wheel_heater": False,
            "cabin_overheat_protection": "On",
            "cop_activation_temperature": "High",
            "seat_heater_left": 0,
            "seat_heater_right": 3,
            "seat_heater_rear_left": 0,
            "seat_heater_rear_center": 0,
            "seat_heater_rear_right": 0,
        }
    )
    d["vehicle_config"] = {
        "cop_user_set_temp_supported": True,
        "rear_seat_heaters": 1,
        "third_row_seats": "None",
        **vehicle_config,
    }
    return d


async def setup_on(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, state: str = "online", **kw: Any
):
    """Set up with commands on (and the extra fields)."""
    mock_fleet(aioclient_mock, state, data(**kw))
    entry = make_entry(CMD_OPTS)
    await setup_entry(hass, entry)
    return entry


def ok(aioclient_mock: AiohttpClientMocker, command: str, reason: str = "", result: bool = True):
    """Mock one proxy command response."""
    aioclient_mock.post(f"{CMD}/{command}", json={"response": {"result": result, "reason": reason}})


def posts(aioclient_mock: AiohttpClientMocker, command: str) -> list:
    return calls_to(aioclient_mock, f"/command/{command}", "post")


def assert_only_proxy_posts(aioclient_mock: AiohttpClientMocker) -> None:
    """No command ever goes to the Fleet API host (no wake, no unsigned command)."""
    for c in aioclient_mock.mock_calls:
        if c[0] == "post" and str(c[1]).startswith(BASE):
            assert str(c[1]) == FLEET_STATUS_URL


# Gating ----------------------------------------------------------------------


async def test_commands_off_creates_none_of_the_new_entities(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Read-only: no number/select platform entities and none of the new keys."""
    mock_fleet(aioclient_mock, "online", data())
    entry = make_entry()
    await setup_entry(hass, entry)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert entries
    keys = {(e.domain, e.unique_id.split("-", 1)[1]) for e in entries}
    assert not keys & NEW_ENTITY_KEYS
    assert not [e for e in entries if e.domain in ("number", "select")]
    with pytest.raises(CommandsDisabled):
        await entry.runtime_data.client.command(VIN, "set_charging_amps", {"charging_amps": 8})
    assert calls_to(aioclient_mock, "", "post") == []


async def test_invalid_proxy_creates_none_of_the_new_entities(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """commands_enabled without a valid proxy stays read-only (fail closed)."""
    mock_fleet(aioclient_mock, "online", data())
    entry = make_entry({"commands_enabled": True, "proxy_url": "http://proxy.example.com"})
    await setup_entry(hass, entry)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    keys = {(e.domain, e.unique_id.split("-", 1)[1]) for e in entries}
    assert not keys & NEW_ENTITY_KEYS


async def test_new_entities_created_with_core_keys(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Commands on: every new key exists with tesla_fleet's unique-id key and state."""
    entry = await setup_on(hass, aioclient_mock)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    keys = {(e.domain, e.unique_id.split("-", 1)[1]) for e in entries}
    assert NEW_ENTITY_KEYS <= keys
    for e in entries:
        if (e.domain, e.unique_id.split("-", 1)[1]) in NEW_ENTITY_KEYS:
            assert e.translation_key == e.unique_id.split("-", 1)[1]

    cur = hass.states.get(CURRENT)
    assert cur.state == "16"
    assert cur.attributes["unit_of_measurement"] == "A"
    assert cur.attributes["min"] == 1
    assert cur.attributes["max"] == 32
    lim = hass.states.get(LIMIT)
    assert lim.state == "80"
    assert lim.attributes["unit_of_measurement"] == "%"
    assert (lim.attributes["min"], lim.attributes["max"]) == (50, 100)
    assert hass.states.get(DEFROST).state == "off"
    assert hass.states.get(WHEEL).state == "off"
    cop = hass.states.get(COP)
    assert cop.state == HVACMode.COOL
    assert cop.attributes[ATTR_TEMPERATURE] == 40
    assert cop.attributes[ATTR_SUPPORTED_FEATURES] & ClimateEntityFeature.TARGET_TEMPERATURE
    assert hass.states.get(SEAT_FL).state == "off"
    assert hass.states.get(SEAT_FR).state == "high"
    for eid in (SEAT_RL, SEAT_RC, SEAT_RR):
        assert hass.states.get(eid).state == "off"
    # Third row: disabled by default (as in tesla_fleet).
    for eid in (SEAT_3L, SEAT_3R):
        assert hass.states.get(eid) is None
        assert entity_registry.async_get(eid).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    # Setup sent nothing.
    assert calls_to(aioclient_mock, "", "post") == []


async def test_rear_seats_unavailable_without_rear_heaters(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """vehicle_config_rear_seat_heaters == 0: rear seat heaters are unavailable."""
    await setup_on(hass, aioclient_mock, rear_seat_heaters=0)
    for eid in (SEAT_RL, SEAT_RC, SEAT_RR):
        assert hass.states.get(eid).state == STATE_UNAVAILABLE
    assert hass.states.get(SEAT_FL).state == "off"


async def test_rear_center_unavailable_when_key_missing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Rear heaters present, but no seat_heater_rear_center key: that seat is unavailable."""
    d = data()
    del d["climate_state"]["seat_heater_rear_center"]
    mock_fleet(aioclient_mock, "online", d)
    await setup_entry(hass, make_entry(CMD_OPTS))
    assert hass.states.get(SEAT_RC).state == STATE_UNAVAILABLE
    assert hass.states.get(SEAT_RL).state == "off"
    assert hass.states.get(SEAT_RR).state == "off"


async def test_cop_level_not_settable_when_unsupported(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """No TARGET_TEMPERATURE feature unless cop_user_set_temp_supported."""
    await setup_on(hass, aioclient_mock, cop_user_set_temp_supported=False)
    cop = hass.states.get(COP)
    assert not cop.attributes[ATTR_SUPPORTED_FEATURES] & ClimateEntityFeature.TARGET_TEMPERATURE


# Online check ------------------------------------------------------------------

ASLEEP_CALLS = [
    (NUMBER_DOMAIN, SERVICE_SET_VALUE, {ATTR_ENTITY_ID: CURRENT, ATTR_VALUE: 20}),
    (NUMBER_DOMAIN, SERVICE_SET_VALUE, {ATTR_ENTITY_ID: LIMIT, ATTR_VALUE: 90}),
    (SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: DEFROST}),
    (SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: WHEEL}),
    (CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE, {ATTR_ENTITY_ID: COP, ATTR_HVAC_MODE: HVACMode.OFF}),
    (CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE, {ATTR_ENTITY_ID: COP, ATTR_TEMPERATURE: 35}),
    (SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: SEAT_FL, ATTR_OPTION: "low"}),
]


@pytest.mark.parametrize(("domain", "service", "data_"), ASLEEP_CALLS)
async def test_new_commands_refused_while_asleep(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, domain, service, data_
) -> None:
    """Asleep: refused, nothing POSTed (no wake, no fleet_status, no command)."""
    await setup_on(hass, aioclient_mock, state="asleep")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(domain, service, data_, blocking=True)
    assert calls_to(aioclient_mock, "", "post") == []


# Charge current / limit ---------------------------------------------------------


async def test_charge_current_proxy_path_and_body(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """set_charging_amps {charging_amps} through the proxy with the bearer token."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "set_charging_amps")
    await hass.services.async_call(
        NUMBER_DOMAIN, SERVICE_SET_VALUE, {ATTR_ENTITY_ID: CURRENT, ATTR_VALUE: 24}, blocking=True
    )
    p = posts(aioclient_mock, "set_charging_amps")
    assert len(p) == 1
    assert str(p[0][1]) == f"{CMD}/set_charging_amps"
    assert p[0][2] == {"charging_amps": 24}
    assert p[0][3]["Authorization"] == "Bearer example-access-token"
    assert len(calls_to(aioclient_mock, f"/vehicles/{VIN}")) >= 1  # online check
    assert_only_proxy_posts(aioclient_mock)
    assert hass.states.get(CURRENT).state == "24"


async def test_charge_limit_proxy_path_and_body(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """set_charge_limit {percent}."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "set_charge_limit")
    await hass.services.async_call(
        NUMBER_DOMAIN, SERVICE_SET_VALUE, {ATTR_ENTITY_ID: LIMIT, ATTR_VALUE: 90}, blocking=True
    )
    p = posts(aioclient_mock, "set_charge_limit")
    assert [c[2] for c in p] == [{"percent": 90}]
    assert hass.states.get(LIMIT).state == "90"


@pytest.mark.parametrize(
    "reason", ["already_set", "car could not execute command: already_set", " Already_Set "]
)
@pytest.mark.parametrize(
    ("entity_id", "command", "value"),
    [(CURRENT, "set_charging_amps", 16), (LIMIT, "set_charge_limit", 80)],
)
async def test_already_set_is_success(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, reason, entity_id, command, value
) -> None:
    """result=false with already_set (bare or proxy-wrapped) is success, not an error."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, command, reason=reason, result=False)
    await hass.services.async_call(
        NUMBER_DOMAIN, SERVICE_SET_VALUE, {ATTR_ENTITY_ID: entity_id, ATTR_VALUE: value}, blocking=True
    )
    assert len(posts(aioclient_mock, command)) == 1
    assert hass.states.get(entity_id).state == str(value)


async def test_other_refusal_is_an_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A reason not on the command's no-op list stays a failure; state unchanged."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "set_charging_amps", reason="car could not execute command: disconnected", result=False)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            NUMBER_DOMAIN, SERVICE_SET_VALUE, {ATTR_ENTITY_ID: CURRENT, ATTR_VALUE: 20}, blocking=True
        )
    assert hass.states.get(CURRENT).state == "16"


async def test_already_set_is_scoped_to_its_command(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """already_set on a command that cannot return it is still a failure."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "set_preconditioning_max", reason="already_set", result=False)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: DEFROST}, blocking=True
        )
    assert hass.states.get(DEFROST).state == "off"


async def test_charge_start_already_charging_is_success(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The plugin's charge_start no-op reasons also apply to the existing Charge switch."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "charge_start", reason="is_charging", result=False)
    await hass.services.async_call(
        SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: "switch.example_car_charge"}, blocking=True
    )
    assert hass.states.get("switch.example_car_charge").state == "on"


def test_normalize_reason() -> None:
    """Proxy prefix stripped, trimmed, lower-cased; non-strings are empty."""
    assert normalize_reason("Car could not execute command: Already_Set ") == "already_set"
    assert normalize_reason("vcsec could not execute command: x") == "vcsec could not execute command: x"
    assert normalize_reason(None) == ""


async def test_charge_current_max_follows_car_but_capped(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The car's reported max is used, capped at the plugin's 48 A."""
    d = data()
    d["charge_state"]["charge_current_request_max"] = 80
    mock_fleet(aioclient_mock, "online", d)
    await setup_entry(hass, make_entry(CMD_OPTS))
    assert hass.states.get(CURRENT).attributes["max"] == 48


# Defrost / steering wheel ---------------------------------------------------------


async def test_defrost_on_off(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """set_preconditioning_max {on} (the plugin's set_defrost_max body)."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "set_preconditioning_max")
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: DEFROST}, blocking=True)
    assert hass.states.get(DEFROST).state == "on"
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: DEFROST}, blocking=True)
    assert hass.states.get(DEFROST).state == "off"
    assert [c[2] for c in posts(aioclient_mock, "set_preconditioning_max")] == [{"on": True}, {"on": False}]
    assert_only_proxy_posts(aioclient_mock)


@pytest.mark.parametrize(("mode", "expected"), [(0, "off"), (1, "off"), (2, "on")])
async def test_defrost_state_from_mode(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mode: int, expected: str
) -> None:
    """defrost_mode 0 off, 1 normal (not max, so off), 2 max (on)."""
    d = data()
    d["climate_state"]["defrost_mode"] = mode
    mock_fleet(aioclient_mock, "online", d)
    await setup_entry(hass, make_entry(CMD_OPTS))
    assert hass.states.get(DEFROST).state == expected
    assert_only_proxy_posts(aioclient_mock)


async def test_steering_wheel_heater_on_off(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """remote_steering_wheel_heater_request {on}; never a heat-level command."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "remote_steering_wheel_heater_request")
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: WHEEL}, blocking=True)
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: WHEEL}, blocking=True)
    assert [c[2] for c in posts(aioclient_mock, "remote_steering_wheel_heater_request")] == [
        {"on": True},
        {"on": False},
    ]
    assert not [c for c in aioclient_mock.mock_calls if "heat_level" in str(c[1])]
    assert hass.states.get("select.example_car_steering_wheel_heater") is None


async def test_steering_wheel_heater_refused_with_climate_off(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Climate off: turning the wheel heater on is refused and climate is not started."""
    await setup_on(hass, aioclient_mock, climate_on=False)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: WHEEL}, blocking=True)
    assert calls_to(aioclient_mock, "", "post") == []
    # Off is still allowed.
    ok(aioclient_mock, "remote_steering_wheel_heater_request")
    await hass.services.async_call(SWITCH_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: WHEEL}, blocking=True)
    assert len(posts(aioclient_mock, "remote_steering_wheel_heater_request")) == 1
    assert posts(aioclient_mock, "auto_conditioning_start") == []


# Seat heaters ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("entity_id", "position"),
    [(SEAT_FL, 0), (SEAT_FR, 1), (SEAT_RL, 2), (SEAT_RC, 4), (SEAT_RR, 5)],
)
async def test_seat_heater_body(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_id, position
) -> None:
    """Exactly the plugin's seatHeaterBody: both key sets, plugin seat numbering."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "remote_seat_heater_request")
    await hass.services.async_call(
        SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: entity_id, ATTR_OPTION: "medium"}, blocking=True
    )
    p = posts(aioclient_mock, "remote_seat_heater_request")
    assert [c[2] for c in p] == [
        {"seat_position": position, "seat_heater_level": 2, "heater": position, "level": 2}
    ]
    assert hass.states.get(entity_id).state == "medium"
    assert_only_proxy_posts(aioclient_mock)


async def test_seat_heater_refused_with_climate_off_no_autostart(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Climate off: low/medium/high refused (nothing sent, climate not started); off allowed."""
    await setup_on(hass, aioclient_mock, climate_on=False)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: SEAT_FL, ATTR_OPTION: "high"}, blocking=True
        )
    assert calls_to(aioclient_mock, "", "post") == []
    ok(aioclient_mock, "remote_seat_heater_request")
    await hass.services.async_call(
        SELECT_DOMAIN, SERVICE_SELECT_OPTION, {ATTR_ENTITY_ID: SEAT_FR, ATTR_OPTION: "off"}, blocking=True
    )
    assert [c[2] for c in posts(aioclient_mock, "remote_seat_heater_request")] == [
        {"seat_position": 1, "seat_heater_level": 0, "heater": 1, "level": 0}
    ]
    assert posts(aioclient_mock, "auto_conditioning_start") == []


# Cabin overheat protection -----------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "body"),
    [
        (HVACMode.OFF, {"on": False, "fan_only": False}),
        (HVACMode.COOL, {"on": True, "fan_only": False}),
        (HVACMode.FAN_ONLY, {"on": True, "fan_only": True}),
    ],
)
async def test_cop_modes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mode, body
) -> None:
    """set_cabin_overheat_protection {on, fan_only} (plugin body)."""
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "set_cabin_overheat_protection")
    await hass.services.async_call(
        CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE, {ATTR_ENTITY_ID: COP, ATTR_HVAC_MODE: mode}, blocking=True
    )
    assert [c[2] for c in posts(aioclient_mock, "set_cabin_overheat_protection")] == [body]
    assert hass.states.get(COP).state == mode


def fleet_status(aioclient_mock: AiohttpClientMocker, required: Any) -> None:
    info = {} if required is None else {"vehicle_command_protocol_required": required}
    aioclient_mock.post(
        FLEET_STATUS_URL,
        json={"response": {"key_paired_vins": [VIN], "unpaired_vins": [], "vehicle_info": {VIN: info}}},
    )


@pytest.mark.parametrize(
    ("required", "temp", "cop_temp"),
    [
        (True, 30, 1),
        (True, 35, 2),
        (True, 40, 3),
        (False, 30, 0),
        (False, 40, 2),
    ],
)
async def test_cop_level_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, required, temp, cop_temp
) -> None:
    """30/35/40 C -> low/medium/high; signed car gets 1/2/3, unsigned 0/1/2 (plugin rule)."""
    await setup_on(hass, aioclient_mock)
    fleet_status(aioclient_mock, required)
    ok(aioclient_mock, "set_cop_temp")
    await hass.services.async_call(
        CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE, {ATTR_ENTITY_ID: COP, ATTR_TEMPERATURE: temp}, blocking=True
    )
    assert [c[2] for c in calls_to(aioclient_mock, "/fleet_status", "post")] == [{"vins": [VIN]}]
    assert [c[2] for c in posts(aioclient_mock, "set_cop_temp")] == [{"cop_temp": cop_temp}]
    assert hass.states.get(COP).attributes[ATTR_TEMPERATURE] == temp


async def test_cop_level_refused_when_transport_unknown(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """fleet_status without vehicle_command_protocol_required: nothing is sent."""
    await setup_on(hass, aioclient_mock)
    fleet_status(aioclient_mock, None)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE, {ATTR_ENTITY_ID: COP, ATTR_TEMPERATURE: 35}, blocking=True
        )
    assert posts(aioclient_mock, "set_cop_temp") == []


async def test_cop_invalid_temperature(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Only 30/35/40 are levels; anything else is refused before any call."""
    await setup_on(hass, aioclient_mock)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE, {ATTR_ENTITY_ID: COP, ATTR_TEMPERATURE: 35.5}, blocking=True
        )
    assert calls_to(aioclient_mock, "", "post") == []
