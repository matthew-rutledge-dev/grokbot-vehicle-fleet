"""0.9.19: climate keeper and Bioweapon Defense Mode.

Mocked HTTP only; nothing real is contacted. Placeholder identifiers only.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import entity_platform, translation
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .conftest import (
    PROXY,
    VIN,
    calls_to,
    make_entry,
    mock_fleet,
    setup_entry,
)
from .test_climate_active_polling import advance
from .test_command_entities import (
    CMD_OPTS,
    DEFROST,
    assert_only_proxy_posts,
    data,
    ok,
    posts,
)

KEEPER = "select.example_car_climate_keeper_mode"
BIO = "switch.example_car_bioweapon_mode"
CLIMATE = "climate.example_car_climate"
KEEPER_CMD = "set_climate_keeper_mode"
BIO_CMD = "set_bioweapon_mode"
MISSING = object()


def payload(climate_on: bool = False, keeper: Any = "off", bio: Any = False) -> dict[str, Any]:
    d = data(climate_on=climate_on)
    for key, value in (("climate_keeper_mode", keeper), ("bioweapon_mode", bio)):
        if value is not MISSING:
            d["climate_state"][key] = value
    return d


async def setup(hass: HomeAssistant, mock: AiohttpClientMocker, d=None, options=None, state="online"):
    mock_fleet(mock, state, d if d is not None else payload())
    entry = make_entry({**CMD_OPTS, "scan_interval_minutes": 30} if options is None else options)
    await setup_entry(hass, entry)
    ok(mock, KEEPER_CMD)
    ok(mock, BIO_CMD)
    return entry


def coord(entry):
    return entry.runtime_data.vehicles[0].coordinator


async def choose(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        "select", "select_option", {"entity_id": KEEPER, "option": option}, blocking=True
    )


async def switch(hass: HomeAssistant, on: bool) -> None:
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": BIO}, blocking=True
    )


def assert_clean(mock: AiohttpClientMocker) -> None:
    assert_only_proxy_posts(mock)
    assert calls_to(mock, "/wake_up", "post") == []
    assert posts(mock, "auto_conditioning_start") == []
    assert posts(mock, "auto_conditioning_stop") == []


async def test_entities_ids_device_icons_and_translations(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    await setup(hass, aioclient_mock)
    state = hass.states.get(KEEPER)
    assert state.attributes["options"] == ["off", "keep", "dog", "camp"]
    assert state.attributes["icon"] == "mdi:dog"
    assert hass.states.get(BIO).attributes["icon"] == "mdi:biohazard"
    device = entity_registry.async_get(DEFROST).device_id
    for entity_id, key in (
        (KEEPER, "climate_state_climate_keeper_mode"),
        (BIO, "climate_state_bioweapon_mode"),
    ):
        registered = entity_registry.async_get(entity_id)
        assert registered.unique_id == f"{VIN}-{key}"
        assert registered.translation_key == key
        assert registered.device_id == device
        assert registered.disabled_by is None
    strings = await translation.async_get_translations(hass, "en", "entity", {"vehicle_fleet"})
    prefix = "component.vehicle_fleet.entity.select.climate_state_climate_keeper_mode.state."
    assert {k.removeprefix(prefix): v for k, v in strings.items() if k.startswith(prefix)} == {
        "off": "Off",
        "keep": "Keep climate on",
        "dog": "Dog mode",
        "camp": "Camp mode",
    }


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("off", "off"),
        ("on", "keep"),
        ("dog", "dog"),
        ("camp", "camp"),
        (None, "unknown"),
        (MISSING, "unknown"),
        ("SNA", "unknown"),
        (2, "unknown"),
    ],
)
async def test_keeper_state_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, reported: Any, expected: str
) -> None:
    await setup(hass, aioclient_mock, payload(keeper=reported))
    assert hass.states.get(KEEPER).state == expected
    assert posts(aioclient_mock, KEEPER_CMD) == []


@pytest.mark.parametrize(
    ("option", "number", "stored"),
    [("keep", 1, "on"), ("dog", 2, "dog"), ("camp", 3, "camp")],
)
async def test_keeper_active_modes_send_command_and_reschedule(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer,
    option: str,
    number: int,
    stored: str,
) -> None:
    entry = await setup(hass, aioclient_mock, payload(climate_on=False))
    c = coord(entry)
    assert c.update_interval == timedelta(minutes=30)
    await advance(hass, freezer, timedelta(minutes=10))

    await choose(hass, option)

    sent = posts(aioclient_mock, KEEPER_CMD)
    assert [call[2] for call in sent] == [{"climate_keeper_mode": number}]
    assert type(sent[0][2]["climate_keeper_mode"]) is int
    assert str(sent[0][1]).startswith(PROXY)
    assert hass.states.get(KEEPER).state == option
    assert c.data["climate_state_climate_keeper_mode"] == stored
    assert c.data["climate_state_is_climate_on"] is True
    assert hass.states.get(CLIMATE).state == "heat_cool"
    assert c.update_interval == timedelta(minutes=2)
    # No extra billed read right after the command.
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1
    assert_clean(aioclient_mock)

    mock_fleet(aioclient_mock, "online", payload(climate_on=False, keeper="off"))
    await advance(hass, freezer, timedelta(seconds=110))
    assert calls_to(aioclient_mock, "/vehicle_data") == []
    await advance(hass, freezer, timedelta(seconds=15))
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1
    # The next poll replaces optimistic values with what the car reports.
    assert hass.states.get(KEEPER).state == "off"
    assert c.update_interval == timedelta(minutes=30)


@pytest.mark.parametrize("climate_on", [False, True])
async def test_keeper_off_leaves_climate_unchanged(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, climate_on: bool
) -> None:
    entry = await setup(hass, aioclient_mock, payload(climate_on=climate_on, keeper="dog"))
    await choose(hass, "off")
    assert [call[2] for call in posts(aioclient_mock, KEEPER_CMD)] == [{"climate_keeper_mode": 0}]
    assert hass.states.get(KEEPER).state == "off"
    c = coord(entry)
    assert c.data["climate_state_is_climate_on"] is climate_on
    assert c.update_interval == timedelta(minutes=2 if climate_on else 30)
    assert_clean(aioclient_mock)


async def test_keeper_invalid_option_sends_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await setup(hass, aioclient_mock)
    entity = next(
        p.entities[KEEPER]
        for p in entity_platform.async_get_platforms(hass, "vehicle_fleet")
        if KEEPER in p.entities
    )
    with pytest.raises(HomeAssistantError):
        await choose(hass, "on")
    with pytest.raises(ServiceValidationError):
        await entity.async_select_option("on")
    assert posts(aioclient_mock, KEEPER_CMD) == []
    assert coord(entry).data["climate_state_climate_keeper_mode"] == "off"


@pytest.mark.parametrize(("reported", "expected"), [(True, "on"), (False, "off")])
async def test_bioweapon_state_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, reported: bool, expected: str
) -> None:
    await setup(hass, aioclient_mock, payload(bio=reported))
    assert hass.states.get(BIO).state == expected


@pytest.mark.parametrize("reported", [MISSING, None])
async def test_bioweapon_absent_is_unavailable_until_reported(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, reported: Any
) -> None:
    entry = await setup(hass, aioclient_mock, payload(bio=reported))
    assert hass.states.get(BIO).state == "unavailable"
    assert hass.states.get(KEEPER).state == "off"
    assert hass.states.get(DEFROST).state == "off"
    await switch(hass, True)
    await switch(hass, False)
    assert posts(aioclient_mock, BIO_CMD) == []
    assert coord(entry).data["climate_state_is_climate_on"] is False

    mock_fleet(aioclient_mock, "online", payload(bio=False))
    await coord(entry).async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BIO).state == "off"

    mock_fleet(aioclient_mock, "asleep")
    await coord(entry).async_refresh()
    await hass.async_block_till_done()
    # Sleeping keeps the last known value.
    assert hass.states.get(BIO).state == "off"

    mock_fleet(aioclient_mock, "online", payload(bio=MISSING))
    await coord(entry).async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(BIO).state == "unavailable"
    assert_clean(aioclient_mock)


async def test_bioweapon_on_and_off(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer
) -> None:
    entry = await setup(hass, aioclient_mock, payload(climate_on=False, bio=False))
    c = coord(entry)
    await switch(hass, True)
    assert [call[2] for call in posts(aioclient_mock, BIO_CMD)] == [
        {"on": True, "manual_override": True}
    ]
    assert str(posts(aioclient_mock, BIO_CMD)[0][1]).startswith(PROXY)
    assert hass.states.get(BIO).state == "on"
    assert c.data["climate_state_is_climate_on"] is True
    assert hass.states.get(CLIMATE).state == "heat_cool"
    assert c.update_interval == timedelta(minutes=2)
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1

    await switch(hass, False)
    assert [call[2] for call in posts(aioclient_mock, BIO_CMD)] == [
        {"on": True, "manual_override": True},
        {"on": False, "manual_override": True},
    ]
    assert hass.states.get(BIO).state == "off"
    assert c.data["climate_state_is_climate_on"] is True
    assert_clean(aioclient_mock)

    mock_fleet(aioclient_mock, "online", payload(climate_on=True, bio=False))
    await advance(hass, freezer, timedelta(seconds=125))
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1


async def test_bioweapon_off_does_not_force_climate_on(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await setup(hass, aioclient_mock, payload(climate_on=False, bio=True))
    await switch(hass, False)
    assert hass.states.get(BIO).state == "off"
    assert coord(entry).data["climate_state_is_climate_on"] is False
    assert coord(entry).update_interval == timedelta(minutes=30)
    assert_clean(aioclient_mock)


async def activate(hass: HomeAssistant, feature: str) -> None:
    if feature == "keeper":
        await choose(hass, "dog")
    else:
        await switch(hass, True)


@pytest.mark.parametrize("feature", ["keeper", "bioweapon"])
@pytest.mark.parametrize("failure", ["asleep", "offline", "rejected"])
async def test_refused_commands_change_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, feature: str, failure: str
) -> None:
    entry = await setup(hass, aioclient_mock)
    command = KEEPER_CMD if feature == "keeper" else BIO_CMD
    mock_fleet(
        aioclient_mock,
        failure if failure in ("asleep", "offline") else "online",
        payload(),
    )
    ok(aioclient_mock, command, reason="could_not_execute", result=False)
    with pytest.raises(HomeAssistantError):
        await activate(hass, feature)
    assert len(posts(aioclient_mock, command)) == (1 if failure == "rejected" else 0)
    assert hass.states.get(KEEPER).state == "off"
    assert hass.states.get(BIO).state == "off"
    c = coord(entry)
    assert c.data["climate_state_is_climate_on"] is False
    assert c.update_interval == timedelta(minutes=30)
    assert calls_to(aioclient_mock, "/wake_up", "post") == []
    assert_clean(aioclient_mock)


@pytest.mark.parametrize("feature", ["keeper", "bioweapon"])
async def test_car_woke_since_last_poll(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, feature: str
) -> None:
    entry = await setup(hass, aioclient_mock, state="asleep", d=payload())
    # Restore known values from an online poll, then mark the last state asleep.
    mock_fleet(aioclient_mock, "online", payload())
    c = coord(entry)
    await c.async_refresh()
    mock_fleet(aioclient_mock, "asleep")
    await c.async_refresh()
    assert c.update_interval == timedelta(minutes=30)

    mock_fleet(aioclient_mock, "online", payload())
    ok(aioclient_mock, KEEPER_CMD)
    ok(aioclient_mock, BIO_CMD)
    await hass.async_block_till_done()
    await activate(hass, feature)
    assert c.data["climate_state_is_climate_on"] is True
    assert c.update_interval == timedelta(minutes=2)
    assert_clean(aioclient_mock)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"commands_enabled": False, "proxy_url": PROXY},
        {"commands_enabled": True, "proxy_url": "http://proxy.example.com"},
        {"commands_enabled": "true", "proxy_url": PROXY},
    ],
)
async def test_read_only_creates_neither_entity(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
    options: dict[str, Any],
) -> None:
    entry = await setup(hass, aioclient_mock, payload(keeper="dog", bio=True), options=options)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    assert entries
    assert hass.states.get(KEEPER) is None
    assert hass.states.get(BIO) is None
    assert not [
        e
        for e in entries
        if e.unique_id
        in (f"{VIN}-climate_state_climate_keeper_mode", f"{VIN}-climate_state_bioweapon_mode")
    ]
    assert calls_to(aioclient_mock, "", "post") == []
