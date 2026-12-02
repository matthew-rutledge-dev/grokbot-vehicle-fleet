"""Wall Connector charger_live_status, plain-words status and fault. Placeholder identifiers only."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet.const import (
    CHARGER_IDLE_INTERVAL,
    DOMAIN,
    WALL_CONNECTOR_STATE_OPTIONS,
    WALL_CONNECTOR_STATES,
)
from custom_components.vehicle_fleet.energy import (
    charger_overlay,
    fault_text,
    is_plugged,
    map_state,
    status_text,
)

from .conftest import calls_to, make_entry, setup_entry
from .test_wall_connector import DIN, DIN2, SITE, VIN, live_payload, mock_energy

CHARGER = "/charger_live_status"
LONG = 10 * 24 * 3600


def charger_payload(
    *, state: int = 1, power: float = 7200, fault: int = 2, vin: str | None = None, din: str = DIN
) -> dict[str, Any]:
    """A charger_live_status body (the ``response`` object) for one connector."""
    wc: dict[str, Any] = {
        "din": din,
        "wall_connector_state": state,
        "wall_connector_fault_state": fault,
        "wall_connector_power": power,
    }
    if vin:
        wc["vin"] = vin
    return {"wall_connectors": [wc]}


def unique_id(registry: er.EntityRegistry, platform: str, key: str, din: str = DIN) -> str:
    eid = registry.async_get_entity_id(platform, DOMAIN, f"{din}-{key}")
    assert eid is not None, key
    return eid


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, minutes: float) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


# ---- pure helpers ------------------------------------------------------------


def test_state_codes_and_plain_words() -> None:
    """Codes 1-4 map to words; any other code stays unknown but is still shown."""
    assert [map_state(c) for c in (1, 2, 3, 4)] == [
        "charging",
        "unplugged",
        "plugged_not_charging",
        "plugged_not_charging",
    ]
    assert map_state(9) is None
    assert WALL_CONNECTOR_STATE_OPTIONS == ["charging", "unplugged", "plugged_not_charging"]
    assert set(WALL_CONNECTOR_STATES.values()) == set(WALL_CONNECTOR_STATE_OPTIONS)
    assert is_plugged(3, None) is True
    assert is_plugged(2, None) is False

    assert status_text({}) is None
    assert status_text({"state": "unplugged", "wall_connector_state": 2}) == "Not plugged in"
    assert (
        status_text({"state": "plugged_not_charging", "wall_connector_state": 4})
        == "Plugged in, not charging"
    )
    assert (
        status_text({"state": "charging", "wall_connector_state": 1, "wall_connector_power": 7200})
        == "Charging at 7.2 kW"
    )
    assert status_text({"state": "charging", "wall_connector_state": 1}) == "Charging"
    assert status_text({"state": None, "wall_connector_state": 9}) == "Unknown status (code 9)"
    assert status_text({"state": None, "wall_connector_state": None}) is None
    assert (
        status_text({"state": "unplugged", "wall_connector_state": 2, "wall_connector_fault_state": 7})
        == "Not plugged in; Unknown fault (code 7), check the Tesla app"
    )


def test_fault_codes_zero_and_two_are_no_fault() -> None:
    """0 (documented) and 2 (seen on healthy connectors) mean no fault; others read 'Unknown fault (code N), check the Tesla app'."""
    assert fault_text(None) is None
    assert fault_text(0) is None
    assert fault_text(2) is None
    assert fault_text(5) == "Unknown fault (code 5), check the Tesla app"


def test_charger_overlay_is_defensive() -> None:
    """Only well-typed fields for a known din are taken; junk is dropped."""
    assert charger_overlay(None) == {}
    assert charger_overlay({"wall_connectors": "nope"}) == {}
    got = charger_overlay(
        {
            "wall_connectors": [
                {"din": DIN, "wall_connector_state": 1, "wall_connector_power": 7200, "vin": f" {VIN} "},
                {"din": DIN2, "wall_connector_state": "charging", "wall_connector_power": True},
                {"wall_connector_state": 1},
            ]
        }
    )
    assert got == {DIN: {"wall_connector_state": 1, "wall_connector_power": 7200.0, "vin": VIN}}
    keyed = charger_overlay({"wall_connectors": {DIN: {"din": DIN, "wall_connector_fault_state": 4}}})
    assert keyed == {DIN: {"wall_connector_fault_state": 4}}
    # Wall Boxes are not Wall Connectors: ignored.
    assert charger_overlay({"wall_boxes": [{"charger_state": "idle", "charger_power_watts": 0}]}) == {}


# ---- entities ----------------------------------------------------------------


async def test_charger_answer_wins_and_new_entities_show_plain_words(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """In use: charger_live_status is read, overrides live_status, and feeds the new entities."""
    mock_energy(
        aioclient_mock,
        live=live_payload(state=4, vin=VIN, power=0, fault=2),
        charger=charger_payload(state=1, power=7200, fault=2, vin=VIN),
    )
    entry = make_entry()
    await setup_entry(hass, entry)

    assert len(calls_to(aioclient_mock, CHARGER)) == 1
    status = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_status"))
    assert status.state == "Charging at 7.2 kW"
    assert status.attributes["source"] == "charger_live_status"
    assert status.attributes["wall_connector_state"] == 1
    assert status.attributes["wall_connector_fault_state"] == 2
    assert status.attributes["din"] == DIN

    # The existing entities keep their ids and now read the fresher answer.
    state = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_state"))
    assert state.state == "charging"
    assert state.attributes["wall_connector_state"] == 1
    power = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_power"))
    assert float(power.state) in {7200.0, 7.2}
    vin = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_vin"))
    assert vin.state == "XAMPLE"
    assert vin.attributes["vin"] == VIN

    fault = hass.states.get(unique_id(entity_registry, "binary_sensor", "wall_connector_fault"))
    assert fault.state == STATE_OFF
    assert fault.attributes["fault_code"] == 2
    assert fault.attributes["description"] == "No fault reported"
    raw_fault = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_fault_state"))
    assert raw_fault.state == "2"
    assert raw_fault.attributes["fault"] is None

    # No wake, no write, no vehicle data read.
    assert not any(c[0].lower() == "post" for c in aioclient_mock.mock_calls)
    assert calls_to(aioclient_mock, "/vehicle_data") == []


async def test_fault_code_turns_the_problem_sensor_on(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Any code other than 0 or 2 is a fault, shown as an unknown fault with its number."""
    mock_energy(
        aioclient_mock,
        live=live_payload(state=2, power=0, fault=2),
        charger=charger_payload(state=2, power=0, fault=11),
    )
    await setup_entry(hass, make_entry())
    fault = hass.states.get(unique_id(entity_registry, "binary_sensor", "wall_connector_fault"))
    assert fault.state == STATE_ON
    assert fault.attributes["fault_code"] == 11
    assert fault.attributes["description"] == "Unknown fault (code 11), check the Tesla app"
    status = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_status"))
    assert status.state == "Not plugged in; Unknown fault (code 11), check the Tesla app"
    assert hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_fault_state")).state == "11"


async def test_without_a_charger_answer_live_status_is_used(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """A 404 from charger_live_status leaves every entity working from live_status."""
    mock_energy(aioclient_mock, live=live_payload(state=4, vin=VIN, power=0, fault=2))
    await setup_entry(hass, make_entry())
    status = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_status"))
    assert status.state == "Plugged in, not charging"
    assert status.attributes["source"] == "live_status"
    assert hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_state")).state == "plugged_not_charging"


async def test_unusable_charger_answer_falls_back_field_by_field(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Strings or booleans where numbers are expected are ignored; live_status fills in."""
    junk = {
        "wall_connectors": [
            {"din": DIN, "wall_connector_state": "charging", "wall_connector_power": 5000, "wall_connector_fault_state": None}
        ]
    }
    mock_energy(aioclient_mock, live=live_payload(state=4, vin=VIN, power=0, fault=2), charger=junk)
    await setup_entry(hass, make_entry())
    status = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_status"))
    # State came from live_status (4), power from the charger answer (5000 W, only shown while charging).
    assert status.state == "Plugged in, not charging"
    assert status.attributes["source"] == "charger_live_status"
    assert status.attributes["wall_connector_state"] == 4


async def test_idle_connector_is_read_at_most_hourly(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Unplugged and fault-free: one read, then not again until the idle interval has passed."""
    mock_energy(aioclient_mock, live=live_payload(state=2, power=0, fault=2), charger=charger_payload(state=2, power=0))
    await setup_entry(hass, make_entry(token_ttl=LONG))
    reads = len(calls_to(aioclient_mock, CHARGER))
    assert reads == 1
    # Three more 15-minute polls (45 minutes in): no charger read.
    for _ in range(3):
        mock_energy(aioclient_mock, live=live_payload(state=2, power=0, fault=2), charger=charger_payload(state=2, power=0))
        await tick(hass, freezer, 15)
        reads += len(calls_to(aioclient_mock, CHARGER))
    assert reads == 1
    assert CHARGER_IDLE_INTERVAL == timedelta(hours=1)
    mock_energy(aioclient_mock, live=live_payload(state=2, power=0, fault=2), charger=charger_payload(state=2, power=0))
    await tick(hass, freezer, 15)
    await tick(hass, freezer, 15)
    assert len(calls_to(aioclient_mock, CHARGER)) == 1


async def test_in_use_connector_is_read_every_poll(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Plugged in (or faulted): charger_live_status is read on every energy poll."""
    live = live_payload(state=1, vin=VIN, power=7200, fault=2)
    mock_energy(aioclient_mock, live=live, charger=charger_payload())
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(calls_to(aioclient_mock, CHARGER)) == 1
    for _ in range(2):
        mock_energy(aioclient_mock, live=live, charger=charger_payload())
        await tick(hass, freezer, 15)
        assert len(calls_to(aioclient_mock, CHARGER)) == 1
    # A fault on an unplugged connector also counts as in use.
    faulted = live_payload(state=2, power=0, fault=9)
    mock_energy(aioclient_mock, live=faulted, charger=charger_payload(state=2, power=0, fault=9))
    await tick(hass, freezer, 15)
    assert len(calls_to(aioclient_mock, CHARGER)) == 1


async def test_option_off_never_reads_charger_status(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, entity_registry: er.EntityRegistry
) -> None:
    """Off: live_status only, entities still work."""
    mock_energy(
        aioclient_mock,
        live=live_payload(state=1, vin=VIN, power=7200),
        charger=charger_payload(state=2, power=0),
    )
    await setup_entry(hass, make_entry({"charger_live_status": False}))
    assert calls_to(aioclient_mock, CHARGER) == []
    assert hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_state")).state == "charging"
    assert hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_status")).state == "Charging at 7.2 kW"


async def test_forbidden_charger_answer_is_latched(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory, entity_registry: er.EntityRegistry
) -> None:
    """A 403 stops further charger reads; live_status keeps the entities current."""
    live = live_payload(state=1, vin=VIN, power=7200)
    mock_energy(aioclient_mock, live=live, charger_status=403)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(calls_to(aioclient_mock, CHARGER)) == 1
    mock_energy(aioclient_mock, live=live, charger_status=403)
    await tick(hass, freezer, 15)
    await tick(hass, freezer, 15)
    assert calls_to(aioclient_mock, CHARGER) == []
    assert hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_status")).state == "Charging at 7.2 kW"


async def test_charger_error_backs_off_for_the_idle_interval(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A 500 on an in-use connector is not retried every poll."""
    live = live_payload(state=1, vin=VIN, power=7200)
    mock_energy(aioclient_mock, live=live, charger_status=500)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(calls_to(aioclient_mock, CHARGER)) == 1
    reads = 0
    for _ in range(3):
        mock_energy(aioclient_mock, live=live, charger_status=500)
        await tick(hass, freezer, 15)
        reads += len(calls_to(aioclient_mock, CHARGER))
    assert reads == 0
    mock_energy(aioclient_mock, live=live, charger_status=500)
    await tick(hass, freezer, 15)
    assert len(calls_to(aioclient_mock, CHARGER)) == 1


async def test_no_connectors_means_no_charger_read(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A site without Wall Connectors never asks for charger_live_status."""
    mock_energy(aioclient_mock, live=live_payload(connectors=[]), charger=charger_payload())
    await setup_entry(hass, make_entry())
    assert calls_to(aioclient_mock, CHARGER) == []


async def test_session_energy_uses_the_charger_power(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory, entity_registry: er.EntityRegistry
) -> None:
    """Session energy integrates the power that is shown, from whichever endpoint answered."""
    mock_energy(
        aioclient_mock,
        live=live_payload(state=1, vin=VIN, power=0, timestamp="2026-12-02T10:00:00-05:00"),
        charger=charger_payload(power=6000, vin=VIN),
    )
    await setup_entry(hass, make_entry(token_ttl=LONG))
    mock_energy(
        aioclient_mock,
        live=live_payload(state=1, vin=VIN, power=0, timestamp="2026-12-02T10:15:00-05:00"),
        charger=charger_payload(power=6000, vin=VIN),
    )
    await tick(hass, freezer, 15)
    energy = hass.states.get(unique_id(entity_registry, "sensor", "wall_connector_session_energy"))
    # 6 kW for 15 minutes is 1.5 kWh.
    assert float(energy.state) == pytest.approx(1.5, abs=0.01)


async def test_rate_limited_charger_honours_retry_after(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A 429 with Retry-After pauses charger reads for that long, not for one poll."""
    live = live_payload(state=1, vin=VIN, power=7200)
    mock_energy(aioclient_mock, live=live, charger_status=429, charger_headers={"Retry-After": "7200"})
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(calls_to(aioclient_mock, CHARGER)) == 1
    reads = 0
    for _ in range(7):  # 105 minutes: still inside the two hours Tesla asked for
        mock_energy(aioclient_mock, live=live, charger=charger_payload())
        await tick(hass, freezer, 15)
        reads += len(calls_to(aioclient_mock, CHARGER))
    assert reads == 0
    mock_energy(aioclient_mock, live=live, charger=charger_payload())
    await tick(hass, freezer, 15)
    await tick(hass, freezer, 15)
    # Back-off over: an in-use connector is read on each poll again.
    assert len(calls_to(aioclient_mock, CHARGER)) == 2


async def test_rate_limited_charger_without_retry_after_waits_an_hour(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A bare 429 on an in-use connector is not retried on every poll."""
    live = live_payload(state=1, vin=VIN, power=7200)
    mock_energy(aioclient_mock, live=live, charger_status=429)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(calls_to(aioclient_mock, CHARGER)) == 1
    reads = 0
    for _ in range(3):  # 45 minutes
        mock_energy(aioclient_mock, live=live, charger=charger_payload())
        await tick(hass, freezer, 15)
        reads += len(calls_to(aioclient_mock, CHARGER))
    assert reads == 0
    mock_energy(aioclient_mock, live=live, charger=charger_payload())
    await tick(hass, freezer, 15)
    await tick(hass, freezer, 15)
    assert len(calls_to(aioclient_mock, CHARGER)) == 2


async def test_charger_backoff_survives_a_restart(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    """A saved back-off still in force is honoured after a restart; an expired one is not."""
    for delta, expected in ((timedelta(minutes=40), 0), (timedelta(minutes=-5), 1)):
        entry = make_entry()
        key = f"{DOMAIN}.{entry.entry_id}.energy.{SITE}"
        hass_storage[key] = {
            "version": 1,
            "key": key,
            "data": {"wall_connectors": {}, "charger_retry_after": (dt_util.utcnow() + delta).isoformat()},
        }
        mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=7200), charger=charger_payload())
        await setup_entry(hass, entry)
        assert len(calls_to(aioclient_mock, CHARGER)) == expected
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_charger_backoff_is_saved(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    """The back-off from a 429 is written to the energy store."""
    entry = make_entry()
    mock_energy(
        aioclient_mock,
        live=live_payload(state=1, vin=VIN, power=7200),
        charger_status=429,
        charger_headers={"Retry-After": "600"},
    )
    await setup_entry(hass, entry)
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}.energy.{SITE}"]["data"]
    until = dt_util.parse_datetime(saved["charger_retry_after"])
    assert timedelta(minutes=9) < until - dt_util.utcnow() <= timedelta(minutes=10)
