"""Charging history sensor, schedule and error handling. Placeholder identifiers only; no real calls."""

from __future__ import annotations

import asyncio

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
    assert query["sortOrder"] == "DESC"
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
    assert caplog.text.count("Charging history was refused (HTTP 403)") == 1
    # The rest of the integration keeps working.
    assert hass.states.get("sensor.example_car_vehicle_state").state == "asleep"
    await tick(hass, freezer, 72)
    assert len(history_calls(aioclient_mock)) == 1

    # Reloading (what signing in again does) tries once more and recovers.
    mock_fleet(aioclient_mock, "asleep", history=[record(5)])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(history_calls(aioclient_mock)) == 1
    assert hass.states.get(LAST).state == "40.0"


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
