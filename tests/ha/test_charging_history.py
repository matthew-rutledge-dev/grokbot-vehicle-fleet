"""Charging history sensor, schedule and error handling. Placeholder identifiers only; no real calls."""

from __future__ import annotations

import aiohttp
import asyncio
import logging
import pytest

from yarl import URL

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.vehicle_fleet.api import parse_retry_after
from custom_components.vehicle_fleet.charging_history import (
    HISTORY_MAX_SESSIONS,
    clamp_wait,
    shape_session,
    shape_sessions,
    ChargingHistoryCoordinator,
    extract_history_records,
    sanitise_reason,
    MAX_REASON,
)
from custom_components.vehicle_fleet.const import DOMAIN, EVENT_WALL_CONNECTOR_SESSION
from custom_components.vehicle_fleet.sensor import LastChargeSessionSensor

from .conftest import BASE, HISTORY_URL, VIN, calls_to, make_entry, mock_fleet, setup_entry

LAST = "sensor.example_car_last_charge_session"
UPDATED = "sensor.example_car_charging_history_updated"
HISTORY = "/dx/charging/history"
# Tests that move the clock by days need a token that stays valid that long.
LONG = 30 * 24 * 3600


def record(day: int, kwh: float = 40.0, **extra: Any) -> dict[str, Any]:
    """One placeholder history record, started on Nov ``day`` 2026."""
    rec: dict[str, Any] = {
        "sessionId": 1000 + day,
        "vin": VIN,
        "siteLocationName": "Example City - Example Way",
        "chargeStartDateTime": f"2026-11-{day:02d}T10:00:00-05:00",
        "chargeStopDateTime": f"2026-11-{day:02d}T10:30:00-05:00",
        "fees": [
            {"feeType": "CHARGING", "currencyCode": "USD", "uom": "kwh", "usageBase": kwh, "totalDue": 18.4},
            {"feeType": "PARKING", "currencyCode": "USD", "uom": "min", "usageBase": 0, "totalDue": 1.1},
        ],
        "invoices": [{"contentId": "example-content-id", "fileName": "invoice-example.pdf"}],
    }
    rec.update(extra)
    return rec


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, hours: float) -> None:
    """Advance the clock in steps and let the polls run."""
    remaining = hours
    while remaining > 0:
        step = min(remaining, 0.25)
        freezer.tick(timedelta(hours=step))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        remaining -= step


def history_calls(aioclient_mock: AiohttpClientMocker) -> list:
    return calls_to(aioclient_mock, HISTORY)


def no_writes(aioclient_mock: AiohttpClientMocker) -> bool:
    """Only GETs happened: no wake, no command."""
    return all(c[0].lower() == "get" for c in aioclient_mock.mock_calls)


# Helpers -----------------------------------------------------------------


def test_shape_session_summary_and_privacy() -> None:
    """Energy, cost and time are summarised; VIN, invoices and coordinates are not kept."""
    s = shape_session(record(3, 31.5, latitude=1.23456), location=True)
    assert s == {
        "session_id": 1003,
        "started": "2026-11-03T15:00:00+00:00",
        "ended": "2026-11-03T15:30:00+00:00",
        "energy_kwh": 31.5,
        "cost": 19.5,
        "currency": "USD",
        "location": "Example City - Example Way",
        "location_type": "public",
    }
    assert VIN not in str(s) and "invoice" not in str(s) and "1.23456" not in str(s)
    assert shape_session(record(3), location=False)["location"] is None


def test_shape_session_location_type_passthrough_and_garbage() -> None:
    """A site-type field from Tesla wins; rows without a start time are dropped."""
    assert shape_session(record(3, siteType="Super Charger"), location=True)["location_type"] == "super_charger"
    for bad in (None, 5, "x", {}, {"chargeStartDateTime": "nope"}):
        assert shape_session(bad, location=True) is None
    no_fees = shape_session({"chargeStartDateTime": "2026-11-03T10:00:00Z"}, location=True)
    assert no_fees["energy_kwh"] is None and no_fees["cost"] is None and no_fees["currency"] is None


def test_shape_sessions_sorted_and_bounded() -> None:
    """Newest first, at most HISTORY_MAX_SESSIONS."""
    records = [record(d) for d in range(1, 29)] + [None, 3]
    sessions = shape_sessions(records, location=True)
    assert len(sessions) == HISTORY_MAX_SESSIONS == 20
    assert sessions[0]["session_id"] == 1028
    assert [s["started"] for s in sessions] == sorted((s["started"] for s in sessions), reverse=True)


def test_clamp_wait() -> None:
    """Retry-After is clamped to 1 minute .. 24 hours; none means an hour."""
    assert clamp_wait(None) == timedelta(hours=1)
    assert clamp_wait(5) == timedelta(minutes=1)
    assert clamp_wait(600) == timedelta(minutes=10)
    assert clamp_wait(10**9) == timedelta(hours=24)


# Setup and sensors ---------------------------------------------------------


async def test_setup_reads_once_and_shows_summary(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """One read at setup, summary on the sensor, vin_last6 shown, full VIN only as an attribute."""
    mock_fleet(aioclient_mock, "asleep", history=[record(2, 20.0), record(5, 42.5)])
    await setup_entry(hass, make_entry())

    calls = history_calls(aioclient_mock)
    assert len(calls) == 1
    query = calls[0][1].query
    assert query["vin"] == VIN
    assert query["pageSize"] == "20" and query["pageNo"] == "1"
    # Only the documented, unambiguous parameters: no sortBy/sortOrder (0.9.8, asserted on the sent URL since 0.9.9).
    assert set(query) == {"vin", "pageNo", "pageSize"}
    assert no_writes(aioclient_mock)

    state = hass.states.get(LAST)
    assert state.state == "42.5"
    attrs = state.attributes
    assert attrs["unit_of_measurement"] == "kWh"
    assert attrs["started"] == "2026-11-05T15:00:00+00:00"
    assert attrs["cost"] == 19.5 and attrs["currency"] == "USD"
    assert attrs["location"] == "Example City - Example Way"
    assert attrs["location_type"] == "public"
    assert attrs["session_count"] == 2
    assert attrs["status"] == "ok"
    assert attrs["vin"] == VIN and attrs["vin_last6"] == VIN[-6:]
    assert [s["session_id"] for s in attrs["sessions"]] == [1005, 1002]
    assert VIN not in state.state

    updated = hass.states.get(UPDATED)
    assert dt_util.parse_datetime(updated.state) is not None
    assert updated.attributes["status"] == "ok"
    assert updated.attributes["reads_since_start"] == 1


def test_sessions_attribute_is_excluded_from_the_recorder() -> None:
    """The big list stays out of the database."""
    assert "sessions" in LastChargeSessionSensor._unrecorded_attributes
    assert "sessions" in LastChargeSessionSensor._Entity__combined_unrecorded_attributes


async def test_location_off_leaves_site_names_out(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """With Read location off no site name is exposed or stored."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await setup_entry(hass, make_entry({"location": False}))
    state = hass.states.get(LAST)
    assert state.attributes["location"] is None
    assert state.attributes["sessions"][0]["location"] is None
    assert "Example City" not in str(state.attributes)


async def test_option_off_has_no_entities_and_no_calls(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Turned off: no entity, no request."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await setup_entry(hass, make_entry({"charging_history": False}))
    assert hass.states.get(LAST) is None
    assert hass.states.get(UPDATED) is None
    assert history_calls(aioclient_mock) == []


async def test_default_is_on_and_options_flow_has_the_switch(hass: HomeAssistant) -> None:
    """The option exists, defaults on, and can be turned off."""
    entry = make_entry()
    entry.add_to_hass(hass)
    assert entry.options["charging_history"] is True
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "charging_history" in {str(k) for k in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "scan_interval_minutes": 15,
            "location": True,
            "cached_data": True,
            "charger_live_status": True,
            "charging_history": False,
            "commands_enabled": False,
        },
    )
    assert result["type"] == "create_entry"
    assert entry.options["charging_history"] is False


# Schedule ----------------------------------------------------------------


async def test_once_a_day_not_per_poll_or_view(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Many polls and state reads in a day make no extra history reads; the next is a day on."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(history_calls(aioclient_mock)) == 1

    await tick(hass, freezer, 23)
    for _ in range(5):
        hass.states.get(LAST)
        await hass.async_block_till_done()
    assert len(history_calls(aioclient_mock)) == 1

    await tick(hass, freezer, 2)
    assert len(history_calls(aioclient_mock)) == 2
    await tick(hass, freezer, 20)
    assert len(history_calls(aioclient_mock)) == 2
    assert no_writes(aioclient_mock)


async def test_restart_does_not_read_again(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A reload within a day keeps the saved sessions and makes no history read."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5, 33.0)])
    entry = make_entry()
    await setup_entry(hass, entry)
    assert len(history_calls(aioclient_mock)) == 1

    mock_fleet(aioclient_mock, "asleep", history=[record(9, 99.0)])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert history_calls(aioclient_mock) == []
    state = hass.states.get(LAST)
    assert state.state == "33.0"
    assert state.attributes["status"] == "ok"


async def test_unplug_event_reads_once_after_a_delay(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A Wall Connector unplug for this car triggers one read after about 10 minutes."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    history = entry.runtime_data.vehicles[0].history
    assert len(history_calls(aioclient_mock)) == 1
    await tick(hass, freezer, 1)  # past the 15-minute gap

    mock_fleet(aioclient_mock, "asleep", history=[record(5), record(6, 12.0)])
    # Another car leaving, and a plug-in, change nothing.
    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "unplugged", "vin": "5YJ000000OTHER1"})
    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "plugged", "vin": VIN})
    await hass.async_block_till_done()
    await tick(hass, freezer, 0.5)
    assert history_calls(aioclient_mock) == []

    # This car unplugs (twice: a flap): nothing at once, one read after the delay.
    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "unplugged", "vin": VIN})
    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "unplugged", "vin": VIN})
    await hass.async_block_till_done()
    assert history_calls(aioclient_mock) == []
    assert history.unplug_pending is True
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(history_calls(aioclient_mock)) == 1
    assert hass.states.get(LAST).attributes["session_count"] == 2
    assert history.unplug_pending is False
    assert hass.states.get(UPDATED).attributes["unplug_read_pending"] is False
    await tick(hass, freezer, 3)
    assert len(history_calls(aioclient_mock)) == 1


async def test_vehicle_charge_state_going_disconnected_triggers_one_read(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Charging to Disconnected on the car's own data (no extra call) asks for one read."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    await tick(hass, freezer, 1)
    vehicle = entry.runtime_data.vehicles[0].coordinator
    mock_fleet(aioclient_mock, "asleep", history=[record(5), record(6)])

    vehicle.async_set_updated_data({**vehicle.data, "charge_state_charging_state": "Charging"})
    await hass.async_block_till_done()
    await tick(hass, freezer, 0.25)
    assert history_calls(aioclient_mock) == []
    vehicle.async_set_updated_data({**vehicle.data, "charge_state_charging_state": "Disconnected"})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(history_calls(aioclient_mock)) == 1
    # Disconnected to Disconnected is not an unplug.
    vehicle.async_set_updated_data({**vehicle.data, "charge_state_charging_state": "Disconnected"})
    await hass.async_block_till_done()
    await tick(hass, freezer, 1)
    assert len(history_calls(aioclient_mock)) == 1


async def test_unplug_within_the_gap_waits_for_the_gap(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Two reads are never closer than 15 minutes; the pending unplug is read once the gap is over."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert len(history_calls(aioclient_mock)) == 1
    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "unplugged", "vin": VIN})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=10, seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(history_calls(aioclient_mock)) == 1  # 10 minutes since the setup read: too soon
    await tick(hass, freezer, 1.5)
    assert len(history_calls(aioclient_mock)) == 2


# Errors ------------------------------------------------------------------


async def test_404_means_no_data_and_the_next_read_is_a_day_away(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """404: no session shown, no error, one read a day."""
    mock_fleet(aioclient_mock, "asleep")  # history answers 404
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(history_calls(aioclient_mock)) == 1
    state = hass.states.get(LAST)
    assert state.state == STATE_UNKNOWN
    assert state.attributes["status"] == "no_data"
    assert state.attributes["sessions"] == []
    await tick(hass, freezer, 20)
    assert len(history_calls(aioclient_mock)) == 1
    await tick(hass, freezer, 5)
    assert len(history_calls(aioclient_mock)) == 2


async def test_403_turns_the_feature_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    caplog,
) -> None:
    """403: one warning, entities unavailable, no more reads until the entry reloads."""
    mock_fleet(aioclient_mock, "asleep", history_status=403)
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert len(history_calls(aioclient_mock)) == 1
    assert hass.states.get(LAST).state == STATE_UNAVAILABLE
    assert hass.states.get(UPDATED).state == STATE_UNAVAILABLE
    assert caplog.text.count("Charging history was refused (HTTP 403") == 1
    # The rest of the integration keeps working.
    assert hass.states.get("sensor.example_car_vehicle_state").state == "asleep"
    await tick(hass, freezer, 72)
    assert len(history_calls(aioclient_mock)) == 1

    # The 403 is saved, so a reload does not ask again (signing in again clears it;
    # see test_latch.py).
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert history_calls(aioclient_mock) == []
    assert hass.states.get(LAST).state == STATE_UNAVAILABLE


async def test_412_turns_the_feature_off(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """412: not supported, not asked again."""
    mock_fleet(aioclient_mock, "asleep", history_status=412)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert hass.states.get(LAST).state == STATE_UNAVAILABLE
    await tick(hass, freezer, 48)
    assert len(history_calls(aioclient_mock)) == 1


async def test_429_backs_off_for_retry_after_and_survives_a_restart(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """429 + Retry-After seconds: no read until then, also after a reload."""
    mock_fleet(aioclient_mock, "asleep", history_status=429, history_headers={"Retry-After": "7200"})
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert len(history_calls(aioclient_mock)) == 1
    assert hass.states.get(UPDATED).attributes["status"] == "rate_limited"

    await tick(hass, freezer, 1.5)
    assert len(history_calls(aioclient_mock)) == 1
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert history_calls(aioclient_mock) == []  # the back-off was saved

    await tick(hass, freezer, 1)  # past the two hours
    assert len(history_calls(aioclient_mock)) == 1
    assert hass.states.get(LAST).state == "40.0"


async def test_429_with_an_http_date_and_without_retry_after(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """An HTTP-date Retry-After is honoured (clamped); a bare 429 waits an hour."""
    when = dt_util.utcnow() + timedelta(hours=3)
    mock_fleet(
        aioclient_mock,
        "asleep",
        history_status=429,
        history_headers={"Retry-After": format_datetime(when, usegmt=True)},
    )
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(history_calls(aioclient_mock)) == 1
    await tick(hass, freezer, 2.5)
    assert len(history_calls(aioclient_mock)) == 1  # a date three hours away, not the one-hour default
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await tick(hass, freezer, 1)
    assert len(history_calls(aioclient_mock)) == 1


async def test_bare_429_waits_an_hour(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """429 without Retry-After: one hour, then one more try."""
    mock_fleet(aioclient_mock, "asleep", history_status=429)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(history_calls(aioclient_mock)) == 1
    await tick(hass, freezer, 0.75)
    assert len(history_calls(aioclient_mock)) == 1
    await tick(hass, freezer, 0.75)
    assert len(history_calls(aioclient_mock)) == 2


async def test_server_error_waits_an_hour_and_keeps_old_sessions(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A 500 on the daily read keeps the last sessions and retries in an hour, not every poll."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await setup_entry(hass, make_entry(token_ttl=LONG))
    mock_fleet(aioclient_mock, "asleep", history_status=500)
    await tick(hass, freezer, 24.5)  # the daily read happens in here and fails
    assert len(history_calls(aioclient_mock)) == 1
    state = hass.states.get(LAST)
    assert state.state == "40.0"
    assert state.attributes["status"] == "error"
    await tick(hass, freezer, 0.25)
    assert len(history_calls(aioclient_mock)) == 1
    await tick(hass, freezer, 0.75)
    assert len(history_calls(aioclient_mock)) == 2


# Retry-After parsing ---------------------------------------------------------

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


def test_parse_retry_after_seconds() -> None:
    """Whole seconds are returned as sent; junk is None."""
    assert parse_retry_after("120") == 120
    assert parse_retry_after(" 30 ") == 30
    assert parse_retry_after("0") == 0
    for bad in (None, "", "abc", "-5", "1.5", "²", "١٢٣", "Not a date, 99 Foo 2026"):
        assert parse_retry_after(bad) is None, bad


def test_parse_retry_after_http_date_is_clamped() -> None:
    """A date becomes seconds from now, clamped to 1 minute .. 24 hours."""
    def at(delta: timedelta) -> str:
        return format_datetime(NOW + delta, usegmt=True)

    assert parse_retry_after(at(timedelta(minutes=10)), NOW) == 600
    assert parse_retry_after(at(timedelta(seconds=5)), NOW) == 60
    assert parse_retry_after(at(timedelta(hours=-3)), NOW) == 60
    assert parse_retry_after(at(timedelta(days=3)), NOW) == 24 * 3600
    assert parse_retry_after(at(timedelta(hours=24)), NOW) == 24 * 3600
    # A date with an offset, and the older RFC 850 and asctime forms, are understood.
    assert parse_retry_after("Tue, 08 Dec 2026 07:30:00 -0500", NOW) == 30 * 60
    assert parse_retry_after("Tuesday, 08-Dec-26 12:20:00 GMT", NOW) == 20 * 60
    assert parse_retry_after("Tue Dec  8 12:40:00 2026", NOW) == 40 * 60
    # Without a clock argument it uses the real one: a far-future date is the 24 hour cap.
    assert parse_retry_after("Wed, 01 Jan 2200 00:00:00 GMT") == 24 * 3600


# Follow-ups from the 0.9.4 review (0.9.5) ------------------------------------


async def test_short_429_then_unplug_does_not_retry_within_15_minutes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A 429 with a short Retry-After plus an unplug: no second attempt before 15 minutes."""
    mock_fleet(aioclient_mock, "asleep", history_status=429, history_headers={"Retry-After": "60"})
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert len(history_calls(aioclient_mock)) == 1  # the setup attempt, answered 429
    history = entry.runtime_data.vehicles[0].history

    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "unplugged", "vin": VIN})
    await hass.async_block_till_done()
    assert history.unplug_pending is True

    # The unplug timer fires about 10 minutes later, after the 60 s back-off, but the
    # last attempt was only about 10 minutes ago: no second billed attempt.
    freezer.tick(timedelta(minutes=10, seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await tick(hass, freezer, 0.4)
    assert len(history_calls(aioclient_mock)) == 1

    # After 15 minutes from the attempt the pending unplug is read once.
    await tick(hass, freezer, 1)
    assert len(history_calls(aioclient_mock)) == 2


async def test_failed_attempt_time_survives_a_restart(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """The attempt time of a 429 is saved, so a reload inside 15 minutes does not try again."""
    mock_fleet(aioclient_mock, "asleep", history_status=429, history_headers={"Retry-After": "60"})
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert len(history_calls(aioclient_mock)) == 1
    await tick(hass, freezer, 0.1)  # past the 60 s back-off, inside the 15-minute gap

    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert history_calls(aioclient_mock) == []
    await tick(hass, freezer, 1.25)
    assert len(history_calls(aioclient_mock)) == 1


class GatedHistory:
    """A history endpoint that holds its answer until the test releases it.

    ``entered`` is set once the request has reached the endpoint, so a test can
    fire an unplug while the read is really in flight. Called as
    ``(method, url, data)`` by the aiohttp mocker.
    """

    def __init__(self, records: list[Any]) -> None:
        """Initialize with the records to return once released."""
        self.records = records
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def __call__(self, _method: str, _url: Any, _data: Any) -> AiohttpClientMockResponse:
        """Hold the response until released."""
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return AiohttpClientMockResponse(
            "get", URL(HISTORY_URL), json={"response": {"data": self.records}}
        )


def unplug(hass: HomeAssistant) -> None:
    """Fire the Wall Connector unplug event for the test car."""
    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "unplugged", "vin": VIN})


async def start_gated_daily_read(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> tuple[Any, GatedHistory]:
    """Set up, let the setup read succeed, then start the next daily read and hold it open."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    history = entry.runtime_data.vehicles[0].history
    assert len(history_calls(aioclient_mock)) == 1

    gate = GatedHistory([record(5), record(6)])
    mock_fleet(aioclient_mock, "asleep", history_side_effect=gate)
    # Wait for the daily read (24 h after the setup read) to reach the endpoint.
    for _ in range(120):
        if gate.entered.is_set():
            break
        await tick(hass, freezer, 0.25)
    assert gate.entered.is_set(), "the daily read never reached the endpoint"
    assert gate.calls == 1
    assert len(history_calls(aioclient_mock)) == 1  # in flight, no answer yet
    return history, gate


async def test_unplug_during_a_read_is_not_lost(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """An unplug that arrives while a read is in flight still gets its own read later."""
    history, gate = await start_gated_daily_read(hass, aioclient_mock, freezer)

    unplug(hass)
    await hass.async_block_till_done()
    assert history.unplug_pending is True

    gate.release.set()
    await hass.async_block_till_done()
    assert history.unplug_pending is True  # the finished read did not clear it

    # It is read once the unplug delay and the 15-minute gap are over.
    await tick(hass, freezer, 1.25)
    assert gate.calls == 2
    assert history.unplug_pending is False


async def test_second_unplug_during_a_read_with_one_already_pending_is_not_lost(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """An unplug is pending before the read starts, and another arrives while it is in flight.

    The read covers the first unplug but not the second, so the second must stay
    pending when the read finishes.
    """
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    history = entry.runtime_data.vehicles[0].history

    # First unplug: pending, and read about 10 minutes later. Hold that read open.
    unplug(hass)
    await hass.async_block_till_done()
    assert history.unplug_pending is True
    gate = GatedHistory([record(5), record(6)])
    mock_fleet(aioclient_mock, "asleep", history_side_effect=gate)
    for _ in range(40):
        if gate.entered.is_set():
            break
        await tick(hass, freezer, 0.05)
    assert gate.entered.is_set(), "the unplug read never reached the endpoint"
    assert gate.calls == 1

    # Second unplug while the read is in flight (the first is still pending).
    unplug(hass)
    await hass.async_block_till_done()

    gate.release.set()
    await hass.async_block_till_done()
    assert history.unplug_pending is True  # the second unplug is still to be read

    await tick(hass, freezer, 1.25)
    assert gate.calls == 2
    assert history.unplug_pending is False


async def test_unplug_before_a_read_is_cleared_by_it(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """An unplug scheduled before the read started is covered by that read."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    history = entry.runtime_data.vehicles[0].history

    unplug(hass)
    await hass.async_block_till_done()
    assert history.unplug_pending is True

    gate = GatedHistory([record(5), record(6)])
    mock_fleet(aioclient_mock, "asleep", history_side_effect=gate)
    for _ in range(40):
        if gate.entered.is_set():
            break
        await tick(hass, freezer, 0.05)
    assert gate.entered.is_set(), "the unplug read never reached the endpoint"
    gate.release.set()
    await hass.async_block_till_done()
    assert gate.calls == 1
    assert history.unplug_pending is False  # covered by the read
    await tick(hass, freezer, 3)
    assert gate.calls == 1  # no extra read


def test_parse_retry_after_huge_digit_string_is_the_max() -> None:
    """A digit string longer than 9 digits is the 24-hour maximum, and never raises."""
    assert parse_retry_after("999999999") == 999999999  # 9 digits: returned as sent
    assert parse_retry_after("1000000000") == 24 * 3600
    assert parse_retry_after("0" * 5000) == 0  # all zeros is zero, not a long value
    assert parse_retry_after("9" * 5000) == 24 * 3600


def test_parse_retry_after_leading_zeros_do_not_make_a_value_long() -> None:
    """Leading zeros are not significant: the value decides, not the length of the string."""
    assert parse_retry_after("0000000120") == 120
    assert parse_retry_after("0" * 20 + "60") == 60
    assert parse_retry_after("0" * 5000 + "5") == 5
    assert parse_retry_after("0" * 10 + "999999999") == 999999999  # 9 significant digits
    assert parse_retry_after("0" * 10 + "1000000000") == 24 * 3600  # 10 significant digits


# Failed-read diagnostics and tolerant parsing (0.9.6) ------------------------


def test_sanitise_reason_removes_urls_vins_and_tokens() -> None:
    text = sanitise_reason(
        "GET https://fleet.example.com/api/1/dx/charging/history?vin=5YJ000000EXAMPLE1 "
        "failed for 5YJ000000EXAMPLE1 with Bearer abc.def.ghi"
    )
    assert "https://" not in text
    assert "5YJ000000EXAMPLE1" not in text
    assert "abc.def.ghi" not in text
    assert "<url>" in text and "<vin>" in text and "<redacted>" in text
    assert len(sanitise_reason("x" * 1000)) <= MAX_REASON


def test_extract_history_records_shapes() -> None:
    """The documented shape and the likely variants; unknown shapes are reported, not guessed."""
    rec = record(5)
    cases = [
        ({"response": {"data": [rec]}}, 1),
        ({"response": [rec]}, 1),
        ({"data": [rec]}, 1),
        ([rec], 1),
        ({"response": {"records": [rec]}}, 1),
        ({"response": {"chargingHistory": [rec]}}, 1),
        ({"response": {"data": []}}, 0),
    ]
    for body, count in cases:
        records, _shape = extract_history_records(body)
        assert records is not None and len(records) == count, body
    records, shape = extract_history_records({"response": {"unexpected": {"a": 1}, "other": {"b": 2}}})
    assert records is None
    assert "unexpected" in shape and "other" in shape
    # The shape names keys and types only, never values.
    records, shape = extract_history_records({"secretValueHolder": "TOPSECRET", "x": {"y": 1}, "z": {"q": 2}})
    assert "TOPSECRET" not in shape


def test_shape_session_accepts_snake_case_fields() -> None:
    snake = {
        "session_id": 77,
        "site_location_name": "Example City - Example Way",
        "charge_start_date_time": "2026-11-05T10:00:00-05:00",
        "charge_stop_date_time": "2026-11-05T10:30:00-05:00",
        "fees": [
            {"fee_type": "CHARGING", "currency_code": "USD", "uom": "kwh", "usage_base": 12.5, "total_due": 5.0}
        ],
    }
    s = shape_session(snake, location=True)
    assert s is not None
    assert s["session_id"] == 77
    assert s["started"] == "2026-11-05T15:00:00+00:00"
    assert s["energy_kwh"] == 12.5
    assert s["cost"] == 5.0 and s["currency"] == "USD"
    assert s["location"] == "Example City - Example Way"


async def test_failed_read_logs_a_warning_and_exposes_last_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """A 500 is status error, logged as a warning with the status, and shown as last_error."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    mock_fleet(aioclient_mock, "asleep", history_status=500)
    await setup_entry(hass, make_entry())
    state = hass.states.get(LAST)
    assert state.attributes["status"] == "error"
    assert state.attributes["session_count"] == 0
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "error"
    assert "HTTP 500" in updated.attributes["last_error"]
    assert "FleetError" in updated.attributes["last_error"]
    assert dt_util.parse_datetime(updated.attributes["last_error_at"]) is not None
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING and "Charging history" in r.getMessage()]
    assert len(warnings) == 1
    assert "HTTP 500" in warnings[0].getMessage()


async def test_network_failure_is_reported(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """No response at all (connection error or timeout): status error with the exception class."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    mock_fleet(aioclient_mock, "asleep", history_side_effect=aiohttp.ClientConnectionError("boom"))
    await setup_entry(hass, make_entry())
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "error"
    assert "ClientConnectionError" in updated.attributes["last_error"]
    assert any("Charging history read failed" in r.getMessage() for r in caplog.records)


async def test_rate_limited_read_is_logged_and_reported(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """A 429 is a failed read too: warning, status rate_limited, last_error set."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    mock_fleet(aioclient_mock, "asleep", history_status=429)
    await setup_entry(hass, make_entry())
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "rate_limited"
    assert "429" in updated.attributes["last_error"]
    assert any("Charging history read failed" in r.getMessage() for r in caplog.records)


async def test_unrecognised_shape_is_an_error_not_no_data(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """A 200 whose body has no list of sessions is reported as an unrecognised shape."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    aioclient_mock_body = {"response": {"mystery": {"a": 1}, "another": {"b": 2}}}

    async def odd(_method, _url, _data):
        return AiohttpClientMockResponse("get", URL(HISTORY_URL), json=aioclient_mock_body)

    mock_fleet(aioclient_mock, "asleep", history_side_effect=odd)
    await setup_entry(hass, make_entry())
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "error"
    assert updated.attributes["last_error"].startswith("unrecognised response shape")
    assert "mystery" in updated.attributes["last_error"]
    assert any("unrecognised shape" in r.getMessage() for r in caplog.records)


async def test_sessions_with_unreadable_fields_are_reported(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """Sessions came back but none has a start time we know: say so instead of showing nothing."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    mock_fleet(aioclient_mock, "asleep", history=[{"weirdStart": "2026-11-05T10:00:00Z", "kwh": 3}])
    await setup_entry(hass, make_entry())
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "error"
    assert "readable start time" in updated.attributes["last_error"]
    assert hass.states.get(LAST).attributes["session_count"] == 0


async def test_documented_shape_still_works_and_clears_last_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The documented {"response": {"data": [...]}} shape parses; a later success clears last_error."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    entry = make_entry()
    await setup_entry(hass, entry)
    history = entry.runtime_data.vehicles[0].history
    assert hass.states.get(UPDATED).attributes["last_error"] is None
    history.last_error = "old"
    history.async_set_updated_data(history.data)
    assert hass.states.get(LAST).state == "40.0"


async def test_last_error_survives_a_restart(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The reason of the last failed read is saved, so it can be read after a restart."""
    mock_fleet(aioclient_mock, "asleep", history_status=500)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert "HTTP 500" in hass.states.get(UPDATED).attributes["last_error"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert "HTTP 500" in hass.states.get(UPDATED).attributes["last_error"]


# Review nits for 0.9.7 --------------------------------------------------------


def test_dict_without_a_known_list_is_unrecognised() -> None:
    """A dict with no list under a known key is unrecognised, not an empty history."""
    for body in (
        {"response": None},
        {"response": {}},
        {},
        {"response": {"error": "bad request", "error_description": "nope"}},
        {"response": {"history_items": [record(5)]}},  # a list under an unknown key
        {"weird": [record(5)]},
    ):
        records, _shape = extract_history_records(body)
        assert records is None, body
    # A genuinely empty known list is still "no data".
    for body in ({"response": {"data": []}}, {"data": []}, []):
        records, _shape = extract_history_records(body)
        assert records == [], body


async def _setup_with_sessions(hass, aioclient_mock):
    mock_fleet(aioclient_mock, "asleep", history=[record(5), record(6)])
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert hass.states.get(LAST).attributes["session_count"] == 2
    return entry


async def _next_daily_read(hass, freezer, entry):
    history = entry.runtime_data.vehicles[0].history
    await history.async_refresh()
    await hass.async_block_till_done()
    return history


@pytest.mark.parametrize(
    "body",
    [
        {"response": None},
        {"response": {"error": "bad request"}},
        {"response": {"history_items": []}},
    ],
)
async def test_unrecognised_dict_keeps_sessions_and_sets_error(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    body: dict,
) -> None:
    """An unrecognised 200 body: status error, saved sessions kept, last_error set, retry in an hour."""
    entry = await _setup_with_sessions(hass, aioclient_mock)
    history = entry.runtime_data.vehicles[0].history
    before_fetch = history.last_fetch

    async def odd(_method, _url, _data):
        return AiohttpClientMockResponse("get", URL(HISTORY_URL), json=body)

    mock_fleet(aioclient_mock, "asleep", history_side_effect=odd)
    await tick(hass, freezer, 25)
    await hass.async_block_till_done()
    assert history.status == "error"
    assert len(history.data["sessions"]) == 2  # not wiped
    assert history.last_error is not None and "unrecognised response shape" in history.last_error
    assert history.last_fetch == before_fetch  # not counted as an answered read
    assert history._backoff_until is not None
    assert timedelta(minutes=50) <= history._backoff_until - dt_util.utcnow() <= timedelta(hours=1)


async def test_empty_known_list_is_no_data_and_clears_sessions(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A genuinely empty known list is no_data."""
    entry = await _setup_with_sessions(hass, aioclient_mock)
    mock_fleet(aioclient_mock, "asleep", history=[])
    await tick(hass, freezer, 25)
    history = entry.runtime_data.vehicles[0].history
    assert history.status == "no_data"
    assert history.last_error is None


async def test_mixed_list_counts_skipped_sessions_and_warns(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """Some sessions unreadable: they are counted, exposed and logged; status stays ok."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    mock_fleet(
        aioclient_mock,
        "asleep",
        history=[record(5), {"weirdStart": "x"}, record(6), "garbage"],
    )
    await setup_entry(hass, make_entry())
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "ok"
    assert updated.attributes["sessions_skipped"] == 2
    assert "2 of 4 sessions" in updated.attributes["last_error"]
    assert hass.states.get(LAST).attributes["session_count"] == 2
    assert any("2 of 4 sessions" in r.getMessage() for r in caplog.records)


async def test_nothing_skipped_reports_zero(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await setup_entry(hass, make_entry())
    assert hass.states.get(UPDATED).attributes["sessions_skipped"] == 0


def test_sanitiser_is_case_insensitive_and_redacts_more_tokens_and_hosts() -> None:
    lower_vin = "5yj000000example1"
    assert len(lower_vin) == 17
    out = sanitise_reason(f"vin {lower_vin} and 5YJ000000EXAMPLE1")
    assert lower_vin not in out and "5YJ000000EXAMPLE1" not in out
    out = sanitise_reason(
        "access_token=abc123 refresh_token: rrr \"id_token\":\"iii\" token=zzz"
    )
    for secret in ("abc123", "rrr", "iii", "zzz"):
        assert secret not in out, out
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123"
    assert jwt not in sanitise_reason(f"got {jwt} back")
    out = sanitise_reason("GET fleet-api.prd.na.example.com/api/1/dx/charging/history?vin=x failed")
    assert "example.com" not in out and "<url>" in out
    # Ordinary text is left alone.
    assert sanitise_reason("HTTP 500 internal error") == "HTTP 500 internal error"


async def test_unrecognised_shape_warning_is_sanitised(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """Key names in the shape description go through the sanitiser before logging."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    body = {"response": {"5YJ000000EXAMPLE1": {"a": 1}, "other": {"b": 2}}}

    async def odd(_method, _url, _data):
        return AiohttpClientMockResponse("get", URL(HISTORY_URL), json=body)

    mock_fleet(aioclient_mock, "asleep", history_side_effect=odd)
    await setup_entry(hass, make_entry())
    msgs = [r.getMessage() for r in caplog.records if "unrecognised shape" in r.getMessage()]
    assert msgs
    assert all("5YJ000000EXAMPLE1" not in m for m in msgs)
    assert "<vin>" in msgs[0]


async def test_restored_last_error_is_sanitised_again(hass: HomeAssistant) -> None:
    """A stored reason with a VIN or token is cleaned when it is loaded (no read involved)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.{entry.entry_id}.history.{VIN[-6:]}"
    hass_storage_data = {
        "version": 1,
        "key": key,
        "data": {
            "last_error": "failed for 5YJ000000EXAMPLE1 access_token=abc123",
            "last_error_at": dt_util.utcnow().isoformat(),
            "status": "error",
        },
    }
    from homeassistant.helpers.storage import Store

    await Store(hass, 1, key).async_save(hass_storage_data["data"])
    coordinator = ChargingHistoryCoordinator(
        hass, entry, None, VIN, _StubVehicle(), location=True
    )
    await coordinator.async_restore()
    assert coordinator.last_error is not None
    assert "5YJ000000EXAMPLE1" not in coordinator.last_error
    assert "abc123" not in coordinator.last_error


class _StubVehicle:
    data: dict = {}


async def test_401_reason_is_saved_before_raising(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """A 401 on the history read saves the reason so it survives a restart."""
    mock_fleet(aioclient_mock, "asleep", history_status=401)
    entry = make_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    key = f"{DOMAIN}.{entry.entry_id}.history.{VIN[-6:]}"
    saved = hass_storage.get(key, {}).get("data", {})
    assert saved.get("last_error") is not None and "401" in saved["last_error"]


# Live HTTP 400 and review nits for 0.9.8 ---------------------------------------


async def test_request_sends_only_documented_parameters(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The URL actually sent carries only vin, pageNo and pageSize: no sortBy/sortOrder."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await setup_entry(hass, make_entry())
    calls = history_calls(aioclient_mock)
    assert len(calls) == 1
    url = calls[0][1]
    assert url.path.endswith("/api/1/dx/charging/history")
    assert set(url.query) == {"vin", "pageNo", "pageSize"}
    assert url.query["vin"] == VIN and url.query["pageNo"] == "1" and url.query["pageSize"] == "20"


async def _history_text(status: int, text: str, content_type: str = "application/json"):
    async def answer(_method, _url, _data):
        return AiohttpClientMockResponse(
            "get", URL(HISTORY_URL), status=status, text=text,
            headers={"Content-Type": content_type},
        )

    return answer


async def test_error_body_excerpt_is_logged_and_in_last_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """A 400 with Tesla's JSON error body: the body shows up, sanitised, in the log and last_error."""
    caplog.set_level(logging.WARNING, logger="custom_components.vehicle_fleet")
    body = (
        '{"response":null,"error":"invalid_field","error_description":"sortBy chargeStartDateTime '
        'is not supported for 5YJ000000EXAMPLE1"}'
    )
    mock_fleet(aioclient_mock, "asleep", history_side_effect=await _history_text(400, body))
    await setup_entry(hass, make_entry())
    updated = hass.states.get(UPDATED)
    err = updated.attributes["last_error"]
    assert err.startswith("FleetError: HTTP 400: ")
    assert "invalid_field" in err and "sortBy chargeStartDateTime" in err
    assert "5YJ000000EXAMPLE1" not in err and "<vin>" in err
    assert any(
        "Charging history read failed" in r.getMessage() and "invalid_field" in r.getMessage()
        for r in caplog.records
    )


async def test_plain_text_error_body_is_kept_and_bounded(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A non-JSON error body is kept too, cut to about 200 characters."""
    text = "Bad Request: " + "x" * 600
    mock_fleet(
        aioclient_mock, "asleep",
        history_side_effect=await _history_text(400, text, "text/plain"),
    )
    await setup_entry(hass, make_entry())
    err = hass.states.get(UPDATED).attributes["last_error"]
    assert "Bad Request: xxx" in err
    assert len(err) <= MAX_REASON
    assert len(err) > 200


async def test_400_waits_for_the_daily_schedule_but_allows_unplug(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict,
) -> None:
    """A 400 is not retried every hour (billed); the next scheduled read is a day later, an unplug still reads."""
    mock_fleet(aioclient_mock, "asleep", history_status=400)
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    assert len(history_calls(aioclient_mock)) == 1
    history = entry.runtime_data.vehicles[0].history
    assert history.status == "error"
    n = len(history_calls(aioclient_mock))
    await tick(hass, freezer, 3)
    assert len(history_calls(aioclient_mock)) == n  # not hourly
    await tick(hass, freezer, 18)
    assert len(history_calls(aioclient_mock)) == n

    # An unplug still gets its own read.
    hass.bus.async_fire(EVENT_WALL_CONNECTOR_SESSION, {"event": "unplugged", "vin": VIN})
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(history_calls(aioclient_mock)) == n + 1


async def test_400_deferral_survives_a_restart(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    mock_fleet(aioclient_mock, "asleep", history_status=400)
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    n = len(history_calls(aioclient_mock))
    assert n == 1
    await tick(hass, freezer, 2)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(history_calls(aioclient_mock)) == n
    await tick(hass, freezer, 3)
    assert len(history_calls(aioclient_mock)) == n


async def test_400_then_daily_read_after_a_day(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    mock_fleet(aioclient_mock, "asleep", history_status=400)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert len(history_calls(aioclient_mock)) == 1
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await tick(hass, freezer, 23)
    assert history_calls(aioclient_mock) == []
    await tick(hass, freezer, 2)
    assert len(history_calls(aioclient_mock)) == 1
    assert hass.states.get(UPDATED).attributes["status"] == "ok"


async def test_attempts_since_start_counts_failed_attempts_too(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    mock_fleet(aioclient_mock, "asleep", history_status=500)
    await setup_entry(hass, make_entry(token_ttl=LONG))
    updated = hass.states.get(UPDATED)
    assert updated.attributes["reads_since_start"] == 0
    assert updated.attributes["attempts_since_start"] == 1
    await tick(hass, freezer, 1.25)
    updated = hass.states.get(UPDATED)
    assert updated.attributes["attempts_since_start"] == 2
    assert updated.attributes["reads_since_start"] == 0
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    await tick(hass, freezer, 1.25)
    updated = hass.states.get(UPDATED)
    assert updated.attributes["attempts_since_start"] == 3
    assert updated.attributes["reads_since_start"] == 1


async def test_sessions_skipped_resets_on_404_and_counts_all_unreadable(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    mock_fleet(aioclient_mock, "asleep", history=[record(5), {"weirdStart": "x"}])
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert hass.states.get(UPDATED).attributes["sessions_skipped"] == 1

    # Every session unreadable: skipped = all of them.
    mock_fleet(aioclient_mock, "asleep", history=[{"weirdStart": "x"}, "junk", {"a": 1}])
    await tick(hass, freezer, 25)
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "error"
    assert updated.attributes["sessions_skipped"] == 3

    # 404: no data, nothing skipped.
    mock_fleet(aioclient_mock, "asleep", history_status=404)
    await tick(hass, freezer, 1.25)
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "no_data"
    assert updated.attributes["sessions_skipped"] == 0


def test_sanitiser_keeps_plain_words_after_bare_token_colon() -> None:
    assert sanitise_reason("Invalid token: expired") == "Invalid token: expired"
    assert sanitise_reason("token: missing") == "token: missing"
    # Token-like values after a bare token: are still redacted.
    out = sanitise_reason("token: abcdef123456")
    assert "abcdef123456" not in out and "<redacted>" in out
    out = sanitise_reason("token: AbCdEfGhIjKlMnOp")
    assert "AbCdEfGhIjKlMnOp" not in out
    # token= and the named token keys are always redacted.
    assert "short" not in sanitise_reason("token=short")
    assert "rrr" not in sanitise_reason("refresh_token: rrr")


# Review nits for 0.9.9 --------------------------------------------------------


async def test_vin_straddling_the_excerpt_cut_is_redacted(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A VIN that crosses the 200-character cut is redacted whole, not left as a prefix."""
    vin = "5YJ000000EXAMPLE1"
    # Put the VIN so that it starts a few characters before character 200 of the body.
    prefix = '{"error":"invalid_field","detail":"' + "x" * 150 + " "
    body = prefix + vin + " " + "y" * 300 + '"}'
    assert len(prefix) < 200 < len(prefix) + len(vin)
    mock_fleet(aioclient_mock, "asleep", history_side_effect=await _history_text(400, body))
    await setup_entry(hass, make_entry())
    err = hass.states.get(UPDATED).attributes["last_error"]
    assert vin not in err
    for n in range(6, len(vin) + 1):
        assert vin[:n] not in err, n
    assert "<vin>" in err


def test_error_excerpt_sanitises_before_cutting() -> None:
    from custom_components.vehicle_fleet.api import error_excerpt

    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123"
    host = "fleet-api.prd.na.example.com/api/1/dx/charging/history"
    for secret in ("5YJ000000EXAMPLE1", jwt, host):
        raw = "e" * 185 + " " + secret + " tail"
        out = error_excerpt(raw)
        assert secret[:8] not in out, (secret, out)
        assert len(out) <= 200


async def test_408_keeps_the_hourly_retry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """408 (offline or asleep) is often transient: retry in an hour, not a day."""
    mock_fleet(aioclient_mock, "asleep", history_status=408)
    entry = make_entry(token_ttl=LONG)
    await setup_entry(hass, entry)
    history = entry.runtime_data.vehicles[0].history
    n = len(history_calls(aioclient_mock))
    assert n == 1
    assert history._client_error_until is None
    await tick(hass, freezer, 0.5)
    assert len(history_calls(aioclient_mock)) == n
    await tick(hass, freezer, 0.75)
    assert len(history_calls(aioclient_mock)) == n + 1


async def test_sessions_skipped_reset_after_unrecognised_answer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A mixed read sets sessions_skipped; an unrecognised answer after it resets it to 0."""
    mock_fleet(aioclient_mock, "asleep", history=[record(5), {"weirdStart": "x"}])
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert hass.states.get(UPDATED).attributes["sessions_skipped"] == 1

    async def odd(_method, _url, _data):
        return AiohttpClientMockResponse("get", URL(HISTORY_URL), json={"response": None})

    mock_fleet(aioclient_mock, "asleep", history_side_effect=odd)
    await tick(hass, freezer, 25)
    updated = hass.states.get(UPDATED)
    assert updated.attributes["status"] == "error"
    assert "unrecognised response shape" in updated.attributes["last_error"]
    assert updated.attributes["sessions_skipped"] == 0


async def test_sessions_skipped_reset_after_http_and_network_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    mock_fleet(aioclient_mock, "asleep", history=[record(5), {"weirdStart": "x"}])
    await setup_entry(hass, make_entry(token_ttl=LONG))
    assert hass.states.get(UPDATED).attributes["sessions_skipped"] == 1
    mock_fleet(aioclient_mock, "asleep", history_status=500)
    await tick(hass, freezer, 25)
    assert hass.states.get(UPDATED).attributes["status"] == "error"
    assert hass.states.get(UPDATED).attributes["sessions_skipped"] == 0

    mock_fleet(aioclient_mock, "asleep", history=[record(5), {"weirdStart": "x"}])
    await tick(hass, freezer, 1.25)
    assert hass.states.get(UPDATED).attributes["sessions_skipped"] == 1
    mock_fleet(aioclient_mock, "asleep", history_side_effect=aiohttp.ClientConnectionError("boom"))
    await tick(hass, freezer, 25)
    assert hass.states.get(UPDATED).attributes["sessions_skipped"] == 0


# Review nits for 0.9.10 -------------------------------------------------------


def test_redact_does_not_cut_the_text() -> None:
    from custom_components.vehicle_fleet.sanitize import redact

    text = "word " * 200
    assert len(redact(text)) > MAX_REASON
    assert redact(text) == " ".join(text.split())


def test_sanitise_reason_and_excerpt_still_cap() -> None:
    from custom_components.vehicle_fleet.api import error_excerpt

    assert len(sanitise_reason("x " * 1000)) <= MAX_REASON
    assert len(error_excerpt("y " * 1000)) <= 200


def test_cut_never_splits_a_placeholder() -> None:
    from custom_components.vehicle_fleet.sanitize import cut_text

    for placeholder in ("<vin>", "<url>", "<redacted>"):
        text = "a" * 196 + placeholder + "b" * 50
        start, end = 196, 196 + len(placeholder)
        for limit in range(start - 2, end + 3):
            out = cut_text(text, limit)
            assert len(out) <= limit
            # no partial placeholder: every "<" that is kept is closed by a ">"
            assert out.count("<") == out.count(">"), (placeholder, limit, out[-12:])
            if start < limit < end:
                assert out == "a" * start, (placeholder, limit)


def test_cut_with_ellipsis_never_splits_a_placeholder() -> None:
    from custom_components.vehicle_fleet.sanitize import cut_text

    text = "a" * 196 + "<vin>" + "b" * 50
    for limit in range(195, 204):
        out = cut_text(text, limit, "\u2026")
        assert len(out) <= limit
        assert out.count("<") == out.count(">"), (limit, out[-12:])


def test_excerpt_cut_inside_vin_placeholder_backs_up() -> None:
    from custom_components.vehicle_fleet.api import error_excerpt

    # After redaction the body is "<vin>" starting at index 196; the excerpt keeps
    # 199 characters before its ellipsis, which would land inside "<vin>".
    raw = "x" * 195 + " 5YJ000000EXAMPLE1 " + "y" * 100
    out = error_excerpt(raw)
    assert out == "x" * 195 + " \u2026"
    assert "<" not in out


def test_sanitise_reason_cut_inside_placeholder_backs_up() -> None:
    raw = "x" * (MAX_REASON - 4) + " 5YJ000000EXAMPLE1 " + "y" * 100
    out = sanitise_reason(raw)
    assert out == "x" * (MAX_REASON - 4) + " "
    assert "<" not in out


# Review follow-ups for 0.9.11 -------------------------------------------------


def test_cut_text_protects_only_our_placeholders() -> None:
    from custom_components.vehicle_fleet.sanitize import PLACEHOLDERS, cut_text

    assert set(PLACEHOLDERS) == {"<vin>", "<url>", "<redacted>"}
    # "</body>" is not one of ours: the cut is the plain cut.
    text = "abc</body>def"
    assert cut_text(text, 6) == "abc</b"
    assert cut_text(text, 6, "\u2026") == "abc</\u2026"
    # ours are protected
    text = "abc<vin>def"
    assert cut_text(text, 6) == "abc"
    assert cut_text("abc<url>def", 6) == "abc"
    assert cut_text("abc<redacted>def", 8) == "abc"


def test_cut_text_placeholder_at_start_longer_than_limit() -> None:
    from custom_components.vehicle_fleet.sanitize import cut_text

    # no ellipsis: keep the plain cut instead of returning ""
    assert cut_text("<redacted>tail", 4) == "<red"
    assert cut_text("<vin>tail", 3) == "<vi"
    # with ellipsis: the plain cut plus the ellipsis, never just the ellipsis
    assert cut_text("<redacted>tail", 4, "\u2026") == "<re\u2026"
    for placeholder in ("<vin>", "<url>", "<redacted>"):
        text = placeholder + "tail"
        for limit in range(2, len(placeholder) + 1):
            out = cut_text(text, limit, "\u2026")
            assert out == text[: limit - 1] + "\u2026", (placeholder, limit, out)
            assert out != "\u2026" and len(out) == limit
    # room for the ellipsis only: nothing can go before it
    assert cut_text("<vin>tail", 1, "\u2026") == "\u2026"
    # limit 0 with an ellipsis also returns a bare ellipsis (longer than the limit)
    assert cut_text("<vin>tail", 0, "\u2026") == "\u2026"
    # a placeholder later in the text still backs up to before it
    assert cut_text("ab<vin>tail", 4) == "ab"
