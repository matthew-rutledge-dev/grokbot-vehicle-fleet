"""0.8.5 local API usage report: categories, billable split, rollover, persistence, cost."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from aiohttp import ClientConnectionError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_UNLOCK
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet.api import (
    FleetAuthError,
    FleetClient,
    FleetError,
    FleetRateLimited,
    FleetVehicleOffline,
)
from custom_components.vehicle_fleet.const import DOMAIN, REGION_BASE_URLS, TOKEN_URL
from custom_components.vehicle_fleet.usage import (
    CATEGORIES,
    UsageTracker,
    after_discount_usd,
    bucket_from_raw,
    empty_bucket,
    gross_usd,
    other_as_data_usd,
)
from custom_components.vehicle_fleet.usage_sensor import USAGE_KEYS

from .conftest import (
    BASE,
    LIST_URL,
    PROXY,
    VEHICLE_DATA_URL,
    VEHICLE_URL,
    VIN,
    make_entry,
    mock_fleet,
    setup_entry,
)

CMD_OPTS = {"commands_enabled": True, "proxy_url": PROXY}
PREFIX = "sensor.fleet_api_usage_"


def _tracker(hass: HomeAssistant, entry) -> UsageTracker:
    return entry.runtime_data.usage


def _counts(bucket) -> dict[str, tuple[int, int, int]]:
    return {
        c: (bucket[c].billable, bucket[c].not_billed, bucket[c].no_response)
        for c in CATEGORIES
        if (bucket[c].billable, bucket[c].not_billed, bucket[c].no_response) != (0, 0, 0)
    }


def _state(hass: HomeAssistant, suffix: str):
    state = hass.states.get(PREFIX + suffix)
    assert state is not None, suffix
    return state


# 1. Categories through the single HTTP layer ------------------------------------


async def test_polling_counts_state_check_as_other_and_read_as_data(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Asleep: vehicle list + products + summary are "other", no data call. Online: one data read."""
    mock_fleet(aioclient_mock, "asleep")
    entry = make_entry({"cached_data": False, "charging_history": False})
    await setup_entry(hass, entry)
    tracker = _tracker(hass, entry)
    assert _counts(tracker.today()) == {"other": (3, 0, 0)}

    mock_fleet(aioclient_mock, "online")
    await entry.runtime_data.vehicles[0].coordinator.async_refresh()
    assert _counts(tracker.today()) == {"other": (4, 0, 0), "data": (1, 0, 0)}
    assert _counts(tracker.month()) == _counts(tracker.today())
    assert _state(hass, "data_calls_today").state == "1"
    assert _state(hass, "other_calls_today_unpriced").state == "4"
    assert _state(hass, "wake_calls_today").state == "0"


async def test_wake_and_command_categories(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Wake button -> wake; proxy command -> command (plus the "other" state check)."""
    mock_fleet(aioclient_mock, "online")
    entry = make_entry(CMD_OPTS)
    await setup_entry(hass, entry)
    tracker = _tracker(hass, entry)
    before_other = tracker.today()["other"].billable

    aioclient_mock.post(f"{BASE}/api/1/vehicles/{VIN}/wake_up", json={"response": {"state": "online"}})
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: "button.example_car_wake"}, blocking=True
    )
    assert tracker.today()["wake"].billable == 1

    aioclient_mock.post(
        f"{PROXY}/api/1/vehicles/{VIN}/command/door_unlock",
        json={"response": {"result": True, "reason": ""}},
    )
    await hass.services.async_call(
        LOCK_DOMAIN, SERVICE_UNLOCK, {ATTR_ENTITY_ID: "lock.example_car_lock"}, blocking=True
    )
    assert tracker.today()["command"].billable == 1
    assert tracker.today()["other"].billable == before_other + 1  # the online check
    assert _state(hass, "wake_calls_today").state == "1"
    assert _state(hass, "command_calls_today").state == "1"


async def test_region_lookup_counts_as_other(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """detect_base_url uses the same layer; an optional recorder counts it as other."""
    from custom_components.vehicle_fleet.api import detect_base_url

    calls: list[tuple[str, int | None]] = []

    async def token() -> str:
        return "example-access-token"

    aioclient_mock.get(
        f"{REGION_BASE_URLS['na']}/api/1/users/region",
        json={"response": {"region": "na", "fleet_api_base_url": REGION_BASE_URLS["na"]}},
    )
    region, _ = await detect_base_url(
        async_get_clientsession(hass), token, lambda c, s: calls.append((c, s))
    )
    assert region == "na"
    assert calls == [("other", 200)]


# 2. Billable / not billed / no response -------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "exc_type", "expected"),
    [
        ({"json": {"response": []}}, None, ("data", 200)),
        ({"status": 401}, FleetAuthError, ("data", 401)),
        ({"status": 404}, FleetError, ("data", 404)),
        ({"status": 408}, FleetVehicleOffline, ("data", 408)),
        ({"status": 429}, FleetRateLimited, ("data", 429)),
        ({"status": 500}, FleetError, ("data", 500)),
        ({"status": 503}, FleetError, ("data", 503)),
        ({"exc": ClientConnectionError()}, FleetError, ("data", None)),
        ({"exc": TimeoutError()}, FleetError, ("data", None)),
    ],
)
async def test_every_response_is_recorded_once_with_its_status(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, kwargs, exc_type, expected
) -> None:
    """Any status is recorded (also errors); no response is recorded as None."""
    seen: list[tuple[str, int | None]] = []

    async def token() -> str:
        return "example-access-token"

    aioclient_mock.get(VEHICLE_DATA_URL, **kwargs)
    client = FleetClient(
        async_get_clientsession(hass), token, BASE, usage=lambda c, s: seen.append((c, s))
    )
    if exc_type is None:
        await client.vehicle_data(VIN, ["charge_state"])
    else:
        with pytest.raises(exc_type):
            await client.vehicle_data(VIN, ["charge_state"])
    assert seen == [expected]


async def test_unparsable_body_is_still_one_counted_response(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A 200 with a body that is not JSON counts once."""
    seen: list[tuple[str, int | None]] = []

    async def token() -> str:
        return "example-access-token"

    aioclient_mock.get(VEHICLE_URL, text="not json")
    client = FleetClient(
        async_get_clientsession(hass), token, BASE, usage=lambda c, s: seen.append((c, s))
    )
    assert await client.vehicle(VIN) == {}
    assert seen == [("other", 200)]


async def test_billable_split_in_tracker(hass: HomeAssistant) -> None:
    """< 500 billable (incl. 4xx), >= 500 not billed, None = no response; separate fields."""
    tracker = UsageTracker(hass, "entry-split")
    for status in (200, 204, 401, 429, 499, 500, 502, None, None, None):
        tracker.record("data", status)
    c = tracker.today()["data"]
    assert (c.billable, c.not_billed, c.no_response) == (5, 2, 3)
    # Only billable ones are priced: 5 data calls at 500 per USD.
    assert gross_usd(tracker.today()) == pytest.approx(5 / 500)
    # Unknown categories are ignored and never raise.
    tracker.record("bogus", 200)
    assert tracker.month()["data"].billable == 5


async def test_recorder_failure_never_breaks_the_call(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A broken counter does not affect the API call result."""
    tracker = UsageTracker(hass, "entry-broken")
    tracker._record = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]

    async def token() -> str:
        return "example-access-token"

    aioclient_mock.get(LIST_URL, json={"response": [{"vin": VIN}]})
    client = FleetClient(async_get_clientsession(hass), token, BASE, usage=tracker.record)
    assert await client.vehicles() == [{"vin": VIN}]


# 3. OAuth token refresh -------------------------------------------------------------


def _expire(hass: HomeAssistant, entry) -> None:
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "token": {**entry.data["token"], "expires_at": 0}}
    )


async def test_token_refresh_is_counted_as_auth(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """A real refresh (HA's OAuth2Session) is counted once as auth, and not priced."""
    mock_fleet(aioclient_mock, "asleep")
    entry = make_entry({"cached_data": False, "charging_history": False})
    entry.add_to_hass(hass)
    _expire(hass, entry)
    aioclient_mock.post(
        TOKEN_URL,
        json={
            "access_token": "example-new-access-token",
            "refresh_token": "example-new-refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    tracker = _tracker(hass, entry)
    assert tracker.today()["auth"].billable == 1
    assert gross_usd(tracker.today()) == 0  # auth and other are not priced
    assert _state(hass, "token_refreshes_today").state == "1"

    # No refresh needed on the next poll: still one.
    await entry.runtime_data.vehicles[0].coordinator.async_refresh()
    assert tracker.today()["auth"].billable == 1


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"status": 400, "json": {"error": "invalid_grant"}}, (1, 0, 0)),
        ({"status": 503}, (0, 1, 0)),
        ({"exc": ClientConnectionError()}, (0, 0, 1)),
        ({"exc": TimeoutError()}, (0, 0, 1)),
    ],
)
async def test_failed_token_refresh_is_counted(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, kwargs, expected
) -> None:
    """Rejected / 5xx / no response from the token endpoint are counted as auth."""
    entry = make_entry({"charging_history": False})
    entry.add_to_hass(hass)
    _expire(hass, entry)
    aioclient_mock.post(TOKEN_URL, **kwargs)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # Setup failed before runtime_data existed; the totals were flushed to storage.
    tracker = UsageTracker(hass, entry.entry_id)
    await tracker.async_load()
    c = tracker.today()["auth"]
    assert (c.billable, c.not_billed, c.no_response) == expected


# 4. Day and month rollover ---------------------------------------------------------


async def test_day_rolls_at_local_midnight_and_month_at_utc_month(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Local day and UTC month have different boundaries; each follows its own rule."""
    await hass.config.async_set_time_zone("America/New_York")
    # 2026-03-31 22:00 UTC = 18:00 local (EDT): March UTC month.
    freezer.move_to("2026-03-31T22:00:00+00:00")
    tracker2 = UsageTracker(hass, "entry-roll")
    tracker2.record("wake", 200)
    freezer.move_to("2026-04-01T00:10:00+00:00")  # 20:10 EDT: same local day, April UTC
    tracker2.record("wake", 200)
    assert tracker2.today()["wake"].billable == 2
    assert tracker2.month()["wake"].billable == 1  # only the April one
    assert tracker2._months["2026-03"]["wake"].billable == 1

    # Local midnight (04:00 UTC on 2026-04-01): a new day bucket, the month keeps counting.
    freezer.move_to("2026-04-01T04:00:01+00:00")
    assert tracker2.today()["wake"].billable == 0
    assert tracker2.month()["wake"].billable == 1
    assert tracker2.today_start() == datetime.fromisoformat("2026-04-01T00:00:00-04:00")
    tracker2.record("wake", 200)
    assert tracker2.today()["wake"].billable == 1
    assert tracker2.month()["wake"].billable == 2
    assert tracker2.month_start() == datetime.fromisoformat("2026-04-01T00:00:00+00:00")


async def test_sensors_reset_at_local_midnight_without_calls(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """The daily sensors drop to 0 with a new last_reset at midnight; monthly keep counting."""
    await hass.config.async_set_time_zone("America/New_York")
    freezer.move_to("2026-04-10T23:50:00-04:00")
    mock_fleet(aioclient_mock, "online")
    await setup_entry(hass, make_entry({"charging_history": False}))
    assert _state(hass, "data_calls_today").state == "1"
    assert _state(hass, "data_calls_this_month").state == "1"
    first_reset = _state(hass, "data_calls_today").attributes["last_reset"]
    assert dt_util.parse_datetime(first_reset) == datetime.fromisoformat("2026-04-10T00:00:00-04:00")

    freezer.move_to("2026-04-11T00:00:01-04:00")
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    today = _state(hass, "data_calls_today")
    assert today.state == "0"
    assert dt_util.parse_datetime(today.attributes["last_reset"]) == datetime.fromisoformat(
        "2026-04-11T00:00:00-04:00"
    )
    assert _state(hass, "data_calls_this_month").state == "1"
    assert _state(hass, "other_calls_today_unpriced").state == "0"


# 5. Persistence -------------------------------------------------------------------


async def test_totals_survive_reload_and_hold_no_secrets(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """Unload flushes to storage, a new tracker loads the same totals; only counts are stored."""
    mock_fleet(aioclient_mock, "online")
    entry = make_entry({"charging_history": False})
    await setup_entry(hass, entry)
    before_today = _counts(_tracker(hass, entry).today())
    before_month = _counts(_tracker(hass, entry).month())
    assert before_today

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    key = f"{DOMAIN}.{entry.entry_id}.usage"
    assert key in hass_storage
    blob = json.dumps(hass_storage[key])
    for secret in (VIN, "example-access-token", "example-refresh-token", "http", "example-client"):
        assert secret not in blob
    assert set(hass_storage[key]["data"]) == {"day", "months"}

    fresh = UsageTracker(hass, entry.entry_id)
    await fresh.async_load()
    assert _counts(fresh.today()) == before_today
    assert _counts(fresh.month()) == before_month

    # Reloading the entry keeps counting on top of the saved totals.
    mock_fleet(aioclient_mock, "online")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker(hass, entry).today()["data"].billable == before_today["data"][0] + 1


async def test_delayed_save_writes_storage(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, hass_storage: dict
) -> None:
    """Counting schedules a delayed save without any explicit flush."""
    tracker = UsageTracker(hass, "entry-delay")
    tracker.record("command", 200)
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    data = hass_storage[f"{DOMAIN}.entry-delay.usage"]["data"]
    assert data["day"]["counts"]["command"]["billable"] == 1


async def test_stale_or_corrupt_storage_is_ignored(
    hass: HomeAssistant, hass_storage: dict, freezer: FrozenDateTimeFactory
) -> None:
    """Garbage is zeroed; a stored day from the past is not shown as today."""
    freezer.move_to("2026-06-15T12:00:00+00:00")
    hass_storage[f"{DOMAIN}.entry-bad.usage"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.entry-bad.usage",
        "data": {
            "day": {
                "date": "2026-06-14",
                "counts": {"data": {"billable": 7, "not_billed": -3, "no_response": "x"}},
            },
            "months": {
                "2026-06": {"data": {"billable": 7}, "wake": "oops"},
                "bad": {"data": {"billable": 1}},
            },
        },
    }
    tracker = UsageTracker(hass, "entry-bad")
    await tracker.async_load()
    assert _counts(tracker.today()) == {}  # stored day was yesterday
    assert tracker.month()["data"].billable == 7
    assert tracker.month()["data"].not_billed == 0
    assert tracker.month()["wake"].billable == 0
    assert "bad" not in tracker._months

    hass_storage[f"{DOMAIN}.entry-junk.usage"] = {
        "version": 1,
        "minor_version": 1,
        "key": f"{DOMAIN}.entry-junk.usage",
        "data": ["not", "a", "dict"],
    }
    junk = UsageTracker(hass, "entry-junk")
    await junk.async_load()
    assert _counts(junk.month()) == {}


# 6. Cost math ---------------------------------------------------------------------


def test_cost_math_uses_published_rates() -> None:
    """500 data, 1000 command, 50 wake per USD; other/auth unpriced; 5xx not billed."""
    b = empty_bucket()
    b["data"].billable = 500
    b["command"].billable = 1000
    b["wake"].billable = 50
    b["data"].not_billed = 999  # not billed
    b["other"].billable = 250
    b["auth"].billable = 40
    assert gross_usd(b) == pytest.approx(3.0)
    assert other_as_data_usd(b) == pytest.approx(0.5)
    assert after_discount_usd(gross_usd(b)) == 0.0  # $3 < $10 monthly discount
    assert after_discount_usd(25.0) == pytest.approx(15.0)
    assert after_discount_usd(10.0) == 0.0


async def test_daily_after_discount_is_the_days_share_of_the_bill(hass: HomeAssistant) -> None:
    """The $10 monthly discount is used up first; later days add their full cost."""
    tracker = UsageTracker(hass, "entry-cost")
    for _ in range(505):  # 505 wakes = $10.10 gross
        tracker.record("wake", 200)
    assert gross_usd(tracker.month()) == pytest.approx(10.10)
    assert after_discount_usd(gross_usd(tracker.month())) == pytest.approx(0.10)
    assert tracker.today_after_discount_usd() == pytest.approx(0.10)

    tracker._day = "2000-01-01"  # force the next record onto a new local day
    for _ in range(50):  # 50 more wakes = $1.00
        tracker.record("wake", 200)
    assert gross_usd(tracker.today()) == pytest.approx(1.0)
    assert tracker.today_after_discount_usd() == pytest.approx(1.0)
    assert after_discount_usd(gross_usd(tracker.month())) == pytest.approx(1.10)


# 7. Entities ----------------------------------------------------------------------


async def test_entities_devices_and_state_classes(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """One account-level service device, total sensors with last_reset, stable ids."""
    mock_fleet(aioclient_mock, "online")
    entry = make_entry({"charging_history": False})
    await setup_entry(hass, entry)

    assert len(USAGE_KEYS) == len(set(USAGE_KEYS)) == 14
    entries = [
        e
        for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        if e.unique_id.startswith(f"{entry.entry_id}-usage_")
    ]
    assert sorted(e.unique_id.removeprefix(f"{entry.entry_id}-") for e in entries) == sorted(USAGE_KEYS)
    device_ids = {e.device_id for e in entries}
    assert len(device_ids) == 1
    device = device_registry.async_get(device_ids.pop())
    assert device is not None
    assert device.entry_type is dr.DeviceEntryType.SERVICE
    assert not any(VIN in part for _, part in device.identifiers)

    for e in entries:
        state = hass.states.get(e.entity_id)
        assert state is not None
        assert state.attributes["state_class"] == "total"
        assert "last_reset" in state.attributes
    cost = _state(hass, "estimated_cost_this_month")
    assert cost.attributes["device_class"] == "monetary"
    assert cost.attributes["unit_of_measurement"] == "USD"
    assert cost.attributes["monthly_discount_usd"] == 10.0
    assert float(cost.state) == pytest.approx(1 / 500)  # one data read
    assert float(_state(hass, "estimated_cost_this_month_after_discount").state) == 0
    assert float(_state(hass, "estimated_cost_today").state) == pytest.approx(1 / 500)
    assert float(cost.attributes["if_other_billed_as_data_usd"]) == pytest.approx(3 / 500, abs=1e-4)
    data = _state(hass, "data_calls_today")
    assert data.attributes["not_billed_5xx"] == 0
    assert data.attributes["no_response"] == 0
    assert "unit_of_measurement" in data.attributes

    # Existing vehicle entities keep their unique_ids.
    assert entity_registry.async_get("sensor.example_car_battery_level").unique_id == (
        f"{VIN}-charge_state_battery_level"
    )
    # Diagnostic: unpriced and auth counters. Regular: data, command, wake and the cost sensors.
    by_key = {e.unique_id.removeprefix(f"{entry.entry_id}-"): e for e in entries}
    assert by_key["usage_other_today"].entity_category is er.EntityCategory.DIAGNOSTIC
    assert by_key["usage_auth_month"].entity_category is er.EntityCategory.DIAGNOSTIC
    assert by_key["usage_data_today"].entity_category is None
    assert by_key["usage_cost_month"].entity_category is None


async def test_usage_report_makes_no_extra_api_calls(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory
) -> None:
    """Midnight roll-over and saving make no HTTP request and send no POST."""
    mock_fleet(aioclient_mock, "asleep")
    await setup_entry(hass, make_entry({"charging_history": False}))
    calls_before = len(aioclient_mock.mock_calls)
    freezer.tick(timedelta(days=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(aioclient_mock.mock_calls) == calls_before
    assert not [c for c in aioclient_mock.mock_calls if c[0].lower() == "post"]


def test_bucket_from_raw_rejects_garbage() -> None:
    """Non-numeric, negative, bool and non-dict values count as zero."""
    b = bucket_from_raw({"data": {"billable": True, "not_billed": float("nan"), "no_response": 3.9}})
    assert (b["data"].billable, b["data"].not_billed, b["data"].no_response) == (0, 0, 3)
    assert _counts(bucket_from_raw("nope")) == {}
