"""Trunk and frunk cover entities (0.9.13). Mocked HTTP only; nothing real is contacted."""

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

TRUNK = "cover.example_car_trunk"
FRUNK = "cover.example_car_frunk"
CMD = f"{PROXY}/api/1/vehicles/{VIN}/command"


def data(ft: Any = 0, rt: Any = 0) -> dict[str, Any]:
    """Vehicle data with the given frunk (ft) and trunk (rt) values; None removes the key."""
    d = copy.deepcopy(VEHICLE_DATA)
    for key, value in (("ft", ft), ("rt", rt)):
        if value is None:
            d["vehicle_state"].pop(key, None)
        else:
            d["vehicle_state"][key] = value
    return d


async def setup_on(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, state: str = "online", **kw: Any
) -> None:
    mock_fleet(aioclient_mock, state, data(**kw))
    await setup_entry(hass, make_entry(CMD_OPTS))


async def call(hass: HomeAssistant, service: str, entity_id: str) -> None:
    await hass.services.async_call(
        COVER_DOMAIN, service, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


# Gating ----------------------------------------------------------------------


async def test_commands_off_creates_no_cover_entities(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Read-only by default: no cover platform entities at all."""
    mock_fleet(aioclient_mock, "online", data())
    entry = make_entry()
    await setup_entry(hass, entry)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert entries
    assert not [e for e in entries if e.domain == COVER_DOMAIN]
    assert hass.states.get(TRUNK) is None
    assert hass.states.get(FRUNK) is None
    assert calls_to(aioclient_mock, "", "post") == []


async def test_invalid_proxy_creates_no_cover_entities(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """commands_enabled without a valid proxy stays read-only (fail closed)."""
    mock_fleet(aioclient_mock, "online", data())
    entry = make_entry({"commands_enabled": True, "proxy_url": "http://proxy.example.com"})
    await setup_entry(hass, entry)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert not [e for e in entries if e.domain == COVER_DOMAIN]


async def test_covers_created_with_core_keys_and_names(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Commands on: the covers use tesla_fleet's keys; setup sends nothing."""
    await setup_on(hass, aioclient_mock)
    by_key = {
        e.unique_id.split("-", 1)[1]: e
        for e in entity_registry.entities.values()
        if e.domain == COVER_DOMAIN
    }
    assert set(by_key) == {
        "vehicle_state_rt",
        "vehicle_state_ft",
        "charge_state_charge_port_door_open",
        "windows",
    }
    assert by_key["vehicle_state_rt"].entity_id == TRUNK
    assert by_key["vehicle_state_ft"].entity_id == FRUNK
    for e in by_key.values():
        assert e.translation_key == e.unique_id.split("-", 1)[1]
    assert hass.states.get(TRUNK).attributes["friendly_name"].endswith("Trunk")
    assert hass.states.get(FRUNK).attributes["friendly_name"].endswith("Frunk")
    assert hass.states.get(TRUNK).attributes["device_class"] == "door"
    assert hass.states.get(FRUNK).attributes["device_class"] == "door"
    assert calls_to(aioclient_mock, "", "post") == []


# State mapping ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, STATE_CLOSED), (1, STATE_OPEN), (2, STATE_OPEN), (None, STATE_UNKNOWN)],
)
async def test_trunk_state_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, value: Any, expected: str
) -> None:
    """0 closed, non-zero open, missing unknown."""
    await setup_on(hass, aioclient_mock, rt=value)
    assert hass.states.get(TRUNK).state == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, STATE_CLOSED), (1, STATE_OPEN), (2, STATE_OPEN), (None, STATE_UNKNOWN)],
)
async def test_frunk_state_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, value: Any, expected: str
) -> None:
    """0 closed, non-zero open, missing unknown."""
    await setup_on(hass, aioclient_mock, ft=value)
    assert hass.states.get(FRUNK).state == expected


async def test_supported_features(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Trunk opens and closes; frunk opens only."""
    await setup_on(hass, aioclient_mock)
    trunk = hass.states.get(TRUNK).attributes[ATTR_SUPPORTED_FEATURES]
    frunk = hass.states.get(FRUNK).attributes[ATTR_SUPPORTED_FEATURES]
    assert trunk == CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE
    assert frunk == CoverEntityFeature.OPEN
    assert not frunk & CoverEntityFeature.CLOSE


# Rear trunk commands ---------------------------------------------------------


async def test_trunk_open_when_closed_sends_rear(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup_on(hass, aioclient_mock, rt=0)
    ok(aioclient_mock, "actuate_trunk")
    await call(hass, SERVICE_OPEN_COVER, TRUNK)
    p = posts(aioclient_mock, "actuate_trunk")
    assert len(p) == 1
    assert str(p[0][1]) == f"{CMD}/actuate_trunk"
    assert p[0][2] == {"which_trunk": "rear"}
    assert p[0][3]["Authorization"] == "Bearer example-access-token"
    assert_only_proxy_posts(aioclient_mock)
    assert hass.states.get(TRUNK).state == STATE_OPEN


async def test_trunk_open_when_open_is_noop(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Already open: nothing sent, so the toggle cannot close it."""
    await setup_on(hass, aioclient_mock, rt=1)
    await call(hass, SERVICE_OPEN_COVER, TRUNK)
    assert calls_to(aioclient_mock, "", "post") == []
    assert hass.states.get(TRUNK).state == STATE_OPEN


async def test_trunk_close_when_open_sends_rear(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup_on(hass, aioclient_mock, rt=1)
    ok(aioclient_mock, "actuate_trunk")
    await call(hass, SERVICE_CLOSE_COVER, TRUNK)
    p = posts(aioclient_mock, "actuate_trunk")
    assert len(p) == 1
    assert p[0][2] == {"which_trunk": "rear"}
    assert_only_proxy_posts(aioclient_mock)
    assert hass.states.get(TRUNK).state == STATE_CLOSED


async def test_trunk_close_when_closed_is_noop(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Already closed: nothing sent, so the toggle cannot open it."""
    await setup_on(hass, aioclient_mock, rt=0)
    await call(hass, SERVICE_CLOSE_COVER, TRUNK)
    assert calls_to(aioclient_mock, "", "post") == []
    assert hass.states.get(TRUNK).state == STATE_CLOSED


@pytest.mark.parametrize(
    ("service", "expected"),
    [(SERVICE_OPEN_COVER, STATE_OPEN), (SERVICE_CLOSE_COVER, STATE_CLOSED)],
)
async def test_trunk_unknown_state_sends(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, service: str, expected: str
) -> None:
    """Unknown state: send, as core tesla_fleet does."""
    await setup_on(hass, aioclient_mock, rt=None)
    ok(aioclient_mock, "actuate_trunk")
    await call(hass, service, TRUNK)
    p = posts(aioclient_mock, "actuate_trunk")
    assert len(p) == 1
    assert p[0][2] == {"which_trunk": "rear"}
    assert hass.states.get(TRUNK).state == expected


async def test_trunk_failed_command_keeps_state(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A refused command raises and does not change the shown state."""
    await setup_on(hass, aioclient_mock, rt=0)
    ok(aioclient_mock, "actuate_trunk", reason="not allowed", result=False)
    with pytest.raises(HomeAssistantError):
        await call(hass, SERVICE_OPEN_COVER, TRUNK)
    assert hass.states.get(TRUNK).state == STATE_CLOSED


# Frunk commands --------------------------------------------------------------


async def test_frunk_open_when_closed_sends_front(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup_on(hass, aioclient_mock, ft=0)
    ok(aioclient_mock, "actuate_trunk")
    await call(hass, SERVICE_OPEN_COVER, FRUNK)
    p = posts(aioclient_mock, "actuate_trunk")
    assert len(p) == 1
    assert str(p[0][1]) == f"{CMD}/actuate_trunk"
    assert p[0][2] == {"which_trunk": "front"}
    assert_only_proxy_posts(aioclient_mock)
    assert hass.states.get(FRUNK).state == STATE_OPEN


async def test_frunk_open_when_open_is_noop(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup_on(hass, aioclient_mock, ft=1)
    await call(hass, SERVICE_OPEN_COVER, FRUNK)
    assert calls_to(aioclient_mock, "", "post") == []
    assert hass.states.get(FRUNK).state == STATE_OPEN


async def test_frunk_unknown_state_sends_front(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await setup_on(hass, aioclient_mock, ft=None)
    ok(aioclient_mock, "actuate_trunk")
    await call(hass, SERVICE_OPEN_COVER, FRUNK)
    p = posts(aioclient_mock, "actuate_trunk")
    assert len(p) == 1
    assert p[0][2] == {"which_trunk": "front"}


async def test_frunk_close_not_supported_sends_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """No close feature: close_cover never reaches the car."""
    await setup_on(hass, aioclient_mock, ft=1)
    try:
        await call(hass, SERVICE_CLOSE_COVER, FRUNK)
    except HomeAssistantError:
        pass
    assert calls_to(aioclient_mock, "", "post") == []


# Safety ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("service", "entity_id", "kw"),
    [
        (SERVICE_OPEN_COVER, TRUNK, {"rt": 0}),
        (SERVICE_CLOSE_COVER, TRUNK, {"rt": 1}),
        (SERVICE_OPEN_COVER, FRUNK, {"ft": 0}),
    ],
)
async def test_covers_refused_while_asleep_no_wake(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, service, entity_id, kw
) -> None:
    """Asleep: refused, nothing POSTed (no wake, no command)."""
    await setup_on(hass, aioclient_mock, state="asleep", **kw)
    with pytest.raises(HomeAssistantError):
        await call(hass, service, entity_id)
    assert calls_to(aioclient_mock, "", "post") == []


async def test_covers_unavailable_when_updates_fail(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """When the coordinator update fails, both covers go unavailable."""
    mock_fleet(aioclient_mock, "online", data())
    entry = make_entry(CMD_OPTS)
    await setup_entry(hass, entry)
    assert hass.states.get(TRUNK).state == STATE_CLOSED
    assert hass.states.get(FRUNK).state == STATE_CLOSED
    coordinator = entry.runtime_data.vehicles[0].coordinator
    coordinator.async_set_update_error(HomeAssistantError("poll failed"))
    await hass.async_block_till_done()
    assert hass.states.get(TRUNK).state == STATE_UNAVAILABLE
    assert hass.states.get(FRUNK).state == STATE_UNAVAILABLE
