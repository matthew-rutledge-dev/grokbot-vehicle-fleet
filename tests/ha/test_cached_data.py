"""vehicle_data_cached while the car is away. Placeholder identifiers only; no real calls."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet.const import DOMAIN

from .conftest import (
    VEHICLE_DATA,
    VEHICLE_DATA_CACHED_URL,
    VIN,
    calls_to,
    make_entry,
    mock_fleet,
    setup_entry,
)

BATTERY = "sensor.example_car_battery_level"
AS_OF = "sensor.example_car_data_as_of"
IS_CACHED = "binary_sensor.example_car_showing_cached_values"
DATA_AGE = "sensor.example_car_data_age"
CACHED = "/vehicle_data_cached"
# Tests that move the clock by hours need a token that stays valid that long.
LONG = 10 * 24 * 3600


def cached_payload(ts_ms: int, *, battery: int = 61, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """A vehicle_data_cached body: four blocks with per-block timestamps, no location."""
    body: dict[str, Any] = {
        "charge_state": {"timestamp": ts_ms, "battery_level": battery, "charge_limit_soc": 90},
        "climate_state": {"timestamp": ts_ms, "inside_temp": 18.5},
        "gui_settings": {"timestamp": ts_ms, "gui_distance_units": "mi/hr"},
        "vehicle_state": {"timestamp": ts_ms, "odometer": 12400.0, "locked": True},
    }
    if extra:
        body.update(extra)
    return body


def ms_ago(minutes: float) -> int:
    """A millisecond timestamp ``minutes`` before the (frozen) test clock (negative: after it)."""
    return int((dt_util.utcnow() - timedelta(minutes=minutes)).timestamp() * 1000)


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, minutes: float) -> None:
    """Advance the clock and let the poll run."""
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_asleep_reads_cached_once_and_shows_values(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Asleep at setup: one cached read, values shown, no live read, no wake."""
    stamp = ms_ago(90)
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(stamp))
    await setup_entry(hass, make_entry())

    assert len(calls_to(aioclient_mock, CACHED)) == 1
    assert calls_to(aioclient_mock, "/vehicle_data") == []
    assert calls_to(aioclient_mock, "/wake_up", "post") == []
    assert not any(c[0].lower() != "get" for c in aioclient_mock.mock_calls)
    assert hass.states.get(BATTERY).state == "61"
    assert hass.states.get("sensor.example_car_charge_limit").state == "90"
    assert hass.states.get("sensor.example_car_vehicle_state").state == "asleep"

    as_of = hass.states.get(AS_OF)
    assert dt_util.parse_datetime(as_of.state).timestamp() == pytest.approx(stamp / 1000, abs=1)
    assert as_of.attributes["is_cached"] is True
    assert as_of.attributes["data_source"] == "tesla_cache"
    assert as_of.attributes["cached_data_reads_since_start"] == 1
    flag = hass.states.get(IS_CACHED)
    assert flag.state == STATE_ON
    assert flag.attributes["data_source"] == "tesla_cache"
    # The live-read timestamp is untouched: no live read has happened.
    assert hass.states.get(DATA_AGE).state == STATE_UNKNOWN


async def test_cached_answer_never_changes_location_or_route(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    """Drive state, location and media in a cached answer are ignored; the last location stays."""
    entry = make_entry()
    key = f"{DOMAIN}.{entry.entry_id}.{VIN[-6:]}"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "charge_state_battery_level": 40,
            "drive_state_latitude": 1.0,
            "drive_state_longitude": 2.0,
            "drive_state_active_route_destination": "Example Place",
            "data_updated": "2026-01-01T00:00:00+00:00",
        },
    }
    poisoned = cached_payload(
        ms_ago(30),
        extra={
            "drive_state": {"latitude": 9.9, "longitude": 8.8, "timestamp": ms_ago(30)},
            "media_info": {"now_playing": "x"},
            "state": "online",
            "vin": "OTHER",
        },
    )
    mock_fleet(aioclient_mock, "asleep", cached=poisoned)
    await setup_entry(hass, entry)

    tracker = hass.states.get("device_tracker.example_car_location")
    assert tracker.attributes["latitude"] == 1.0
    assert tracker.attributes["longitude"] == 2.0
    assert hass.states.get(BATTERY).state == "61"
    # A cached "state: online" must not turn the car online.
    assert hass.states.get("sensor.example_car_vehicle_state").state == "asleep"
    assert hass.states.get(IS_CACHED).state == STATE_ON


async def test_option_off_never_reads_cached(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """With the option off there is no cached call, ever; values stay as stored."""
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(10)))
    await setup_entry(hass, make_entry({"cached_data": False}, LONG))
    await tick(hass, freezer, 16)
    await tick(hass, freezer, 60 * 7)
    assert calls_to(aioclient_mock, CACHED) == []
    assert hass.states.get(BATTERY).state == STATE_UNKNOWN
    # The flag still says the car is not online.
    assert hass.states.get(IS_CACHED).state == STATE_ON


async def test_cached_read_is_once_per_sleep_with_no_timed_repeats(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """One read at the start of a sleep; none for days after; one more only after a live read."""
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(10)))
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(calls_to(aioclient_mock, CACHED)) == 1

    # 15-minute polls for three days: no further cached reads (no 6-hour repeat).
    for _ in range(3 * 96):
        await tick(hass, freezer, 15)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    assert calls_to(aioclient_mock, "/vehicle_data") == []

    # Seen awake (live) again, then away again: exactly one more.
    mock_fleet(aioclient_mock, "online")
    await tick(hass, freezer, 15)
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(-1)))
    await tick(hass, freezer, 15)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    for _ in range(8 * 4):
        await tick(hass, freezer, 15)
    assert len(calls_to(aioclient_mock, CACHED)) == 1


async def test_restart_while_asleep_does_not_read_again(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    """The marker is saved: a restart in the same sleep makes no second paid read."""
    entry = make_entry()
    key = f"{DOMAIN}.{entry.entry_id}.{VIN[-6:]}"
    now = dt_util.utcnow()
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "charge_state_battery_level": 55,
            "data_updated": (now - timedelta(hours=9)).isoformat(),
            "cached_fetched_at": (now - timedelta(hours=8)).isoformat(),
        },
    }
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(10)))
    await setup_entry(hass, entry)
    assert calls_to(aioclient_mock, CACHED) == []
    assert hass.states.get(BATTERY).state == "55"


async def test_free_mode_shows_asleep_values_from_the_last_live_read(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Option off: no paid read ever, yet as-of and the cached flag work from live data."""
    mock_fleet(aioclient_mock, "online")
    await setup_entry(hass, make_entry({"cached_data": False}, LONG))
    live_as_of = hass.states.get(AS_OF).state
    assert hass.states.get(IS_CACHED).state == STATE_OFF

    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(-5), battery=1))
    await tick(hass, freezer, 16)
    await tick(hass, freezer, 60 * 7)
    assert calls_to(aioclient_mock, CACHED) == []
    assert calls_to(aioclient_mock, "/vehicle_data") == []
    assert hass.states.get("sensor.example_car_vehicle_state").state == "asleep"
    assert hass.states.get(BATTERY).state == "77"
    flag = hass.states.get(IS_CACHED)
    assert flag.state == STATE_ON
    assert flag.attributes["data_source"] == "stored"
    as_of = hass.states.get(AS_OF)
    assert as_of.state == live_as_of
    assert as_of.attributes["is_cached"] is True
    assert as_of.attributes["cached_data_reads_since_start"] == 0


async def test_cached_read_after_a_live_read_once_the_car_goes_away(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Online: live read, no cached read. Going to sleep: one cached read, not one per poll."""
    mock_fleet(aioclient_mock, "online")
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert calls_to(aioclient_mock, CACHED) == []
    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1
    live = hass.states.get(AS_OF)
    assert live.attributes["data_source"] == "live"
    assert live.attributes["is_cached"] is False
    assert hass.states.get(IS_CACHED).state == STATE_OFF
    assert live.state == hass.states.get(DATA_AGE).state

    # Goes to sleep; Tesla's copy is newer than nothing, but not newer than our live read.
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(20), battery=50))
    await tick(hass, freezer, 16)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    assert calls_to(aioclient_mock, "/vehicle_data") == []
    # The copy is older than the live read, so the live values (77 %) stay.
    assert hass.states.get(BATTERY).state == "77"
    assert hass.states.get(IS_CACHED).state == STATE_ON
    assert hass.states.get(AS_OF).attributes["data_source"] == "stored"
    assert hass.states.get(AS_OF).state == live.state

    # Further polls while asleep: no more reads.
    await tick(hass, freezer, 16)
    await tick(hass, freezer, 16)
    assert len(calls_to(aioclient_mock, CACHED)) == 1

    # Online again, then away again: one more read.
    mock_fleet(aioclient_mock, "online")
    await tick(hass, freezer, 16)
    assert hass.states.get(IS_CACHED).state == STATE_OFF
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(-10), battery=33))
    await tick(hass, freezer, 16)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    assert hass.states.get(BATTERY).state == "33"
    assert hass.states.get(AS_OF).attributes["data_source"] == "tesla_cache"


async def test_flapping_is_held_to_the_minimum_gap(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A car that flips online and away every poll costs at most one cached read per hour."""
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(5)))
    await setup_entry(hass, make_entry(token_ttl=LONG))
    reads = len(calls_to(aioclient_mock, CACHED))
    assert reads == 1
    for _ in range(3):
        # Re-registering clears the call history, so count before each change.
        mock_fleet(aioclient_mock, "online")
        await tick(hass, freezer, 7)
        reads += len(calls_to(aioclient_mock, CACHED))
        mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(-1)))
        await tick(hass, freezer, 7)
        reads += len(calls_to(aioclient_mock, CACHED))
    # 42 minutes in: still inside the one-hour gap, so only the first read happened.
    assert reads == 1
    # Past the gap while still asleep, after a live read: the one deferred read, once.
    await tick(hass, freezer, 30)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    await tick(hass, freezer, 30)
    assert len(calls_to(aioclient_mock, CACHED)) == 1


async def test_older_cached_copy_does_not_replace_newer_values(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    """Stored values read live after Tesla's copy was made are kept."""
    entry = make_entry()
    key = f"{DOMAIN}.{entry.entry_id}.{VIN[-6:]}"
    live_at = dt_util.utcnow() - timedelta(minutes=5)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"charge_state_battery_level": 70, "data_updated": live_at.isoformat()},
    }
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(120), battery=10))
    await setup_entry(hass, entry)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    assert hass.states.get(BATTERY).state == "70"
    assert dt_util.parse_datetime(hass.states.get(AS_OF).state) == live_at.replace(microsecond=0)


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_cached_errors_are_quiet_and_not_retried_every_poll(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory, status: int
) -> None:
    """No cached copy (404) or a server error: the poll still succeeds, values are kept."""
    mock_fleet(aioclient_mock, "asleep", cached_status=status)
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.example_car_vehicle_state").state == "asleep"
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    await tick(hass, freezer, 16)
    await tick(hass, freezer, 16)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    assert hass.states.get(AS_OF).state == STATE_UNKNOWN
    assert hass.states.get(IS_CACHED).state == STATE_ON


async def test_unsupported_vehicle_is_never_asked_again(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A 412 (cached data not supported for this car) stops all further cached reads."""
    mock_fleet(aioclient_mock, "asleep", cached_status=412)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    await tick(hass, freezer, 60 * 8)
    await tick(hass, freezer, 60 * 8)
    assert len(calls_to(aioclient_mock, CACHED)) == 1


async def test_cached_answer_without_a_timestamp_is_ignored(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Without a block timestamp the age is unknown, so nothing is shown from it."""
    mock_fleet(aioclient_mock, "asleep", cached={"charge_state": {"battery_level": 12}})
    await setup_entry(hass, make_entry())
    assert hass.states.get(BATTERY).state == STATE_UNKNOWN
    assert hass.states.get(AS_OF).state == STATE_UNKNOWN


async def test_rejected_token_on_cached_read_starts_reauth(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 401 from the cached endpoint is a reauth, like any other read."""
    mock_fleet(aioclient_mock, "asleep", cached_status=401)
    entry = make_entry()
    await setup_entry_allow_failure(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert any(f["context"]["source"] == "reauth" for f in hass.config_entries.flow.async_progress())


async def setup_entry_allow_failure(hass: HomeAssistant, entry) -> None:
    """Set up an entry that is expected not to load."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_cached_read_is_counted_as_data_usage(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The cached read goes in the billable data bucket of the local usage report."""
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(10)))
    entry = make_entry({"charging_history": False})
    await setup_entry(hass, entry)
    today = entry.runtime_data.usage.today()
    assert today["data"].billable == 1
    assert today["other"].billable == 3


async def test_read_marker_survives_a_reload(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A reload while the car sleeps does not ask for the cached copy again."""
    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(10)))
    entry = make_entry()
    await setup_entry(hass, entry)
    assert len(calls_to(aioclient_mock, CACHED)) == 1
    assert hass.states.get(BATTERY).state == "61"

    mock_fleet(aioclient_mock, "asleep", cached=cached_payload(ms_ago(1), battery=5))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert calls_to(aioclient_mock, CACHED) == []
    # The stored values, source and as-of time came back with it.
    assert hass.states.get(BATTERY).state == "61"
    assert hass.states.get(AS_OF).attributes["data_source"] == "tesla_cache"


async def test_options_flow_has_the_new_switches_default_on(hass: HomeAssistant) -> None:
    """Both new options are on by default and can be turned off."""
    entry = make_entry()
    entry.add_to_hass(hass)
    assert entry.options["cached_data"] is True
    assert entry.options["charger_live_status"] is True
    result = await hass.config_entries.options.async_init(entry.entry_id)
    keys = {str(k) for k in result["data_schema"].schema}
    assert {"cached_data", "charger_live_status"} <= keys
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "scan_interval_minutes": 15,
            "location": True,
            "cached_data": False,
            "charger_live_status": False,
            "commands_enabled": False,
        },
    )
    assert result["type"] == "create_entry"
    assert entry.options["cached_data"] is False
    assert entry.options["charger_live_status"] is False


SERVICE = "binary_sensor.example_car_service_mode"


def with_service_mode(payload: dict[str, Any], mode: bool, plus: bool | None = None) -> dict[str, Any]:
    """Add service_mode (and service_mode_plus) to the vehicle_state block."""
    block = dict(payload["vehicle_state"], service_mode=mode)
    if plus is not None:
        block["service_mode_plus"] = plus
    return {**payload, "vehicle_state": block}


async def test_service_mode_from_the_cached_read_without_waking_the_car(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Asleep in the workshop: the flag comes from the one cached read; nothing wakes the car."""
    mock_fleet(
        aioclient_mock,
        "asleep",
        cached=with_service_mode(cached_payload(ms_ago(30)), True, plus=False),
    )
    await setup_entry(hass, make_entry())
    state = hass.states.get(SERVICE)
    assert state.state == STATE_ON
    assert state.attributes["service_mode_plus"] is False
    assert calls_to(aioclient_mock, "/vehicle_data") == []
    assert calls_to(aioclient_mock, "/wake_up", "post") == []
    assert not any(c[0].lower() != "get" for c in aioclient_mock.mock_calls)


async def test_service_mode_from_live_data_and_off_without_plus(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Live read: the flag follows vehicle_state.service_mode; no plus attribute when absent."""
    data = {**VEHICLE_DATA, "vehicle_state": {**VEHICLE_DATA["vehicle_state"], "service_mode": False}}
    mock_fleet(aioclient_mock, "online", data=data)
    await setup_entry(hass, make_entry())
    state = hass.states.get(SERVICE)
    assert state.state == STATE_OFF
    assert "service_mode_plus" not in state.attributes


async def test_service_mode_unknown_when_the_car_never_reports_it(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """No field, no guess."""
    mock_fleet(aioclient_mock, "online")
    await setup_entry(hass, make_entry())
    assert hass.states.get(SERVICE).state == STATE_UNKNOWN
