"""Charge port door and window cover entities (0.9.16). Mocked HTTP only; nothing real is contacted."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from homeassistant.components.cover import DOMAIN as COVER_DOMAIN, CoverEntityFeature
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    ATTR_ENTITY_ID,
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
    STATE_CLOSED,
    STATE_OPEN,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .conftest import PROXY, VEHICLE_DATA, VIN, calls_to, make_entry, mock_fleet, setup_entry
from .test_command_entities import CMD_OPTS, assert_only_proxy_posts, ok, posts

PORT = "cover.example_car_charge_port_door"
WINDOWS = "cover.example_car_windows"
CMD = f"{PROXY}/api/1/vehicles/{VIN}/command"
WINDOW_KEYS = ("fd_window", "fp_window", "rd_window", "rp_window")
_MISSING = object()


def data(
    port: Any = False,
    windows: dict[str, Any] | None = None,
    lat: Any = _MISSING,
    lon: Any = _MISSING,
) -> dict[str, Any]:
    """Vehicle data with a charge port door value and window values; None removes a key."""
    d = copy.deepcopy(VEHICLE_DATA)
    if port is None:
        d["charge_state"].pop("charge_port_door_open", None)
    else:
        d["charge_state"]["charge_port_door_open"] = port
    for key in WINDOW_KEYS:
        if windows is not None and key in windows:
            if windows[key] is None:
                d["vehicle_state"].pop(key, None)
            else:
                d["vehicle_state"][key] = windows[key]
    for key, value in (("latitude", lat), ("longitude", lon)):
        if value is _MISSING:
            continue
        if value is None:
            d["drive_state"].pop(key, None)
        else:
            d["drive_state"][key] = value
    return d


async def setup_on(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    state: str = "online",
    options: dict[str, Any] | None = None,
    **kw: Any,
) -> Any:
    mock_fleet(aioclient_mock, state, data(**kw))
    entry = make_entry(CMD_OPTS if options is None else options)
    await setup_entry(hass, entry)
    return entry


async def call(hass: HomeAssistant, service: str, entity_id: str) -> None:
    await hass.services.async_call(
        COVER_DOMAIN, service, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


# Gating ----------------------------------------------------------------------


async def test_commands_off_creates_no_charge_port_or_window_covers(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Read-only by default: neither new cover exists."""
    mock_fleet(aioclient_mock, "online", data())
    entry = make_entry()
    await setup_entry(hass, entry)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert not [e for e in entries if e.domain == COVER_DOMAIN]
    assert hass.states.get(PORT) is None
    assert hass.states.get(WINDOWS) is None
    assert calls_to(aioclient_mock, "", "post") == []


async def test_invalid_proxy_creates_no_charge_port_or_window_covers(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """commands_enabled without a valid proxy stays read-only (fail closed)."""
    mock_fleet(aioclient_mock, "online", data())
    entry = make_entry({"commands_enabled": True, "proxy_url": "http://proxy.example.com"})
    await setup_entry(hass, entry)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert not [e for e in entries if e.domain == COVER_DOMAIN]
    assert hass.states.get(PORT) is None
    assert hass.states.get(WINDOWS) is None


async def test_new_covers_use_core_keys_names_and_features(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Commands on: core tesla_fleet keys and names; both open and close; setup sends nothing."""
    await setup_on(hass, aioclient_mock)
    by_key = {
        e.unique_id.split("-", 1)[1]: e
        for e in entity_registry.entities.values()
        if e.domain == COVER_DOMAIN
    }
    assert by_key["charge_state_charge_port_door_open"].entity_id == PORT
    assert by_key["windows"].entity_id == WINDOWS
    for key in ("charge_state_charge_port_door_open", "windows"):
        assert by_key[key].translation_key == key
    assert hass.states.get(PORT).attributes["friendly_name"].endswith("Charge port door")
    assert hass.states.get(WINDOWS).attributes["friendly_name"].endswith("Windows")
    assert hass.states.get(PORT).attributes["device_class"] == "door"
    assert hass.states.get(WINDOWS).attributes["device_class"] == "window"
    for entity_id in (PORT, WINDOWS):
        assert (
            hass.states.get(entity_id).attributes[ATTR_SUPPORTED_FEATURES]
            == CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
        )
    assert calls_to(aioclient_mock, "", "post") == []


# Charge port door state ------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(False, STATE_CLOSED), (True, STATE_OPEN), (None, STATE_UNKNOWN)],
)
async def test_charge_port_state_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, value: Any, expected: str
) -> None:
    await setup_on(hass, aioclient_mock, port=value)
    assert hass.states.get(PORT).state == expected


# Charge port door commands ---------------------------------------------------


@pytest.mark.parametrize(
    ("service", "command", "before", "after"),
    [
        (SERVICE_OPEN_COVER, "charge_port_door_open", False, STATE_OPEN),
        (SERVICE_CLOSE_COVER, "charge_port_door_close", True, STATE_CLOSED),
        (SERVICE_OPEN_COVER, "charge_port_door_open", None, STATE_OPEN),
        (SERVICE_CLOSE_COVER, "charge_port_door_close", None, STATE_CLOSED),
    ],
)
async def test_charge_port_open_and_close_send_through_proxy(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    service: str,
    command: str,
    before: Any,
    after: str,
) -> None:
    await setup_on(hass, aioclient_mock, port=before)
    ok(aioclient_mock, command)
    await call(hass, service, PORT)
    p = posts(aioclient_mock, command)
    assert len(p) == 1
    assert str(p[0][1]) == f"{CMD}/{command}"
    assert p[0][2] in ({}, None)
    assert p[0][3]["Authorization"] == "Bearer example-access-token"
    assert_only_proxy_posts(aioclient_mock)
    assert hass.states.get(PORT).state == after


@pytest.mark.parametrize(
    ("service", "before"),
    [(SERVICE_OPEN_COVER, False), (SERVICE_CLOSE_COVER, True)],
)
async def test_charge_port_failed_command_keeps_state(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, service: str, before: bool
) -> None:
    """A refused command raises and does not change the shown state."""
    await setup_on(hass, aioclient_mock, port=before)
    command = "charge_port_door_open" if service == SERVICE_OPEN_COVER else "charge_port_door_close"
    ok(aioclient_mock, command, reason="not allowed", result=False)
    with pytest.raises(HomeAssistantError):
        await call(hass, service, PORT)
    assert hass.states.get(PORT).state == (STATE_CLOSED if before is False else STATE_OPEN)


# Windows state ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("windows", "expected"),
    [
        ({}, STATE_CLOSED),
        ({"fd_window": 1}, STATE_OPEN),
        ({"rp_window": 2}, STATE_OPEN),
        ({k: None for k in WINDOW_KEYS}, STATE_UNKNOWN),
        ({"fd_window": None, "fp_window": None, "rd_window": None, "rp_window": 0}, STATE_CLOSED),
        ({"fd_window": None, "fp_window": 1, "rd_window": None, "rp_window": None}, STATE_OPEN),
        ({"fd_window": 0, "fp_window": None, "rd_window": 1, "rp_window": None}, STATE_OPEN),
    ],
)
async def test_windows_state_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, windows: dict[str, Any], expected: str
) -> None:
    """All present closed -> closed; any open -> open; none reported -> unknown."""
    await setup_on(hass, aioclient_mock, windows=windows)
    assert hass.states.get(WINDOWS).state == expected


# Windows commands ------------------------------------------------------------


async def test_windows_vent_sends_window_control_with_car_coordinates(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "window_control")
    await call(hass, SERVICE_OPEN_COVER, WINDOWS)
    p = posts(aioclient_mock, "window_control")
    assert len(p) == 1
    assert str(p[0][1]) == f"{CMD}/window_control"
    assert p[0][2] == {"command": "vent", "lat": 1.2345, "lon": 2.3456}
    assert_only_proxy_posts(aioclient_mock)
    assert hass.states.get(WINDOWS).state == STATE_OPEN
    # The per-window binary sensors follow the optimistic update.
    assert hass.states.get("binary_sensor.example_car_front_driver_window").state == "on"


async def test_windows_close_sends_window_control_close(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup_on(hass, aioclient_mock, windows={"fd_window": 1, "rp_window": 1})
    assert hass.states.get(WINDOWS).state == STATE_OPEN
    ok(aioclient_mock, "window_control")
    await call(hass, SERVICE_CLOSE_COVER, WINDOWS)
    p = posts(aioclient_mock, "window_control")
    assert len(p) == 1
    assert p[0][2] == {"command": "close", "lat": 1.2345, "lon": 2.3456}
    assert_only_proxy_posts(aioclient_mock)
    assert hass.states.get(WINDOWS).state == STATE_CLOSED


@pytest.mark.parametrize(
    ("lat", "lon"),
    [(None, None), (None, 2.3456), (1.2345, None), ("x", 2.0), (True, 2.0), (91, 2.0), (1.0, 181)],
)
async def test_windows_without_usable_coordinates_send_zero_zero(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, lat: Any, lon: Any
) -> None:
    """No (valid) coordinates in the last data: lat/lon 0/0, and no extra read."""
    await setup_on(hass, aioclient_mock, lat=lat, lon=lon)
    ok(aioclient_mock, "window_control")
    data_reads_before = len(calls_to(aioclient_mock, "/vehicle_data", "get"))
    await call(hass, SERVICE_CLOSE_COVER, WINDOWS)
    p = posts(aioclient_mock, "window_control")
    assert len(p) == 1
    assert p[0][2] == {"command": "close", "lat": 0, "lon": 0}
    # Only the online check (vehicle summary) ran; no extra vehicle_data read.
    assert len(calls_to(aioclient_mock, "/vehicle_data", "get")) == data_reads_before


async def test_windows_location_off_sends_zero_zero(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Location turned off: coordinates are not kept, so 0/0 is sent."""
    await setup_on(hass, aioclient_mock, options={**CMD_OPTS, "location": False})
    ok(aioclient_mock, "window_control")
    await call(hass, SERVICE_OPEN_COVER, WINDOWS)
    p = posts(aioclient_mock, "window_control")
    assert len(p) == 1
    assert p[0][2] == {"command": "vent", "lat": 0, "lon": 0}


@pytest.mark.parametrize("service", [SERVICE_OPEN_COVER, SERVICE_CLOSE_COVER])
async def test_windows_failed_command_keeps_state(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, service: str
) -> None:
    await setup_on(hass, aioclient_mock)
    ok(aioclient_mock, "window_control", reason="not_parked", result=False)
    with pytest.raises(HomeAssistantError):
        await call(hass, service, WINDOWS)
    assert hass.states.get(WINDOWS).state == STATE_CLOSED


# Safety ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("service", "entity_id"),
    [
        (SERVICE_OPEN_COVER, PORT),
        (SERVICE_CLOSE_COVER, PORT),
        (SERVICE_OPEN_COVER, WINDOWS),
        (SERVICE_CLOSE_COVER, WINDOWS),
    ],
)
async def test_new_covers_refused_while_asleep_no_wake(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, service: str, entity_id: str
) -> None:
    """Asleep: refused, nothing POSTed (no wake, no command)."""
    await setup_on(hass, aioclient_mock, state="asleep")
    with pytest.raises(HomeAssistantError):
        await call(hass, service, entity_id)
    assert calls_to(aioclient_mock, "", "post") == []


async def test_new_covers_unavailable_when_updates_fail(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await setup_on(hass, aioclient_mock)
    assert hass.states.get(PORT).state == STATE_CLOSED
    assert hass.states.get(WINDOWS).state == STATE_CLOSED
    coordinator = entry.runtime_data.vehicles[0].coordinator
    coordinator.async_set_update_error(HomeAssistantError("poll failed"))
    await hass.async_block_till_done()
    assert hass.states.get(PORT).state == STATE_UNAVAILABLE
    assert hass.states.get(WINDOWS).state == STATE_UNAVAILABLE
