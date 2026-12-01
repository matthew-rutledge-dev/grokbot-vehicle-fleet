"""0.9.0 location pack: destination tracker, route sensors, gear, heading, attributes."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .conftest import VEHICLE_DATA, calls_to, make_entry, mock_fleet, setup_entry

TRACKER = "device_tracker.example_car_location"
DEST_TRACKER = "device_tracker.example_car_destination"
DESTINATION = "sensor.example_car_destination"
DELAY = "sensor.example_car_traffic_delay"
ARRIVAL_BATTERY = "sensor.example_car_battery_on_arrival"
GEAR = "sensor.example_car_gear"
HEADING = "sensor.example_car_heading"
NEW_ENTITIES = (DEST_TRACKER, DESTINATION, DELAY, ARRIVAL_BATTERY, GEAR, HEADING)


def _data(**drive: object) -> dict:
    data = deepcopy(VEHICLE_DATA)
    data["drive_state"].update(drive)
    return data


ON_ROUTE = {
    "heading": 95,
    "speed": 31,
    "shift_state": "D",
    "gps_as_of": 1_790_000_000,
    "active_route_destination": "Example Place",
    "active_route_latitude": 3.4567,
    "active_route_longitude": 4.5678,
    "active_route_miles_to_arrival": 12.5,
    "active_route_minutes_to_arrival": 18,
    "active_route_traffic_minutes_delay": 4.2,
    "active_route_energy_at_arrival": 58,
}


async def test_route_entities_and_tracker_attributes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Everything comes from the one vehicle_data read that already happens."""
    mock_fleet(aioclient_mock, "online", _data(**ON_ROUTE))
    await setup_entry(hass, make_entry())

    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 1

    dest = hass.states.get(DEST_TRACKER)
    assert dest.attributes["latitude"] == 3.4567
    assert dest.attributes["longitude"] == 4.5678
    assert dest.attributes["destination"] == "Example Place"
    assert dest.attributes["miles_to_arrival"] == 12.5
    assert dest.attributes["minutes_to_arrival"] == 18

    assert hass.states.get(DESTINATION).state == "Example Place"
    assert float(hass.states.get(DELAY).state) == 4.2
    assert float(hass.states.get(ARRIVAL_BATTERY).state) == 58
    assert hass.states.get(GEAR).state == "drive"
    heading = hass.states.get(HEADING)
    assert float(heading.state) == 95
    assert heading.attributes["compass"] == "E"

    car = hass.states.get(TRACKER)
    assert car.attributes["latitude"] == 1.2345
    assert car.attributes["heading"] == 95
    assert car.attributes["speed"] == 31
    assert car.attributes["gps_as_of"].startswith("2026-")


async def test_no_route_makes_route_entities_unavailable(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Parked, no route: route entities unavailable, gear parked, no fake values."""
    mock_fleet(
        aioclient_mock,
        "online",
        _data(heading=270, speed=None, shift_state=None, active_route_destination=None),
    )
    await setup_entry(hass, make_entry())

    for entity_id in (DEST_TRACKER, DESTINATION, DELAY, ARRIVAL_BATTERY):
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE, entity_id
    assert hass.states.get(GEAR).state == "parked"
    assert hass.states.get(HEADING).attributes["compass"] == "W"
    # No speed or gps fix reported: those attributes are simply absent.
    attrs = hass.states.get(TRACKER).attributes
    assert "speed" not in attrs
    assert "gps_as_of" not in attrs


async def test_missing_drive_fields_are_unavailable(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Tesla sent only coordinates: gear and heading have no value to show."""
    mock_fleet(aioclient_mock, "online")
    await setup_entry(hass, make_entry())

    assert hass.states.get(GEAR).state == STATE_UNAVAILABLE
    assert hass.states.get(HEADING).state == STATE_UNAVAILABLE
    assert hass.states.get(DEST_TRACKER).state == STATE_UNAVAILABLE


async def test_half_a_destination_is_unavailable(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A latitude without a longitude (or text) is not a place."""
    mock_fleet(
        aioclient_mock,
        "online",
        _data(active_route_latitude=3.4567, active_route_longitude="far"),
    )
    await setup_entry(hass, make_entry())
    assert hass.states.get(DEST_TRACKER).state == STATE_UNAVAILABLE


async def test_location_off_creates_none_of_them(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The Location option gates every new entity; arrival distance stays."""
    mock_fleet(aioclient_mock, "online", _data(**ON_ROUTE))
    await setup_entry(hass, make_entry({"location": False}))

    for entity_id in (TRACKER, *NEW_ENTITIES):
        assert hass.states.get(entity_id) is None, entity_id
    assert hass.states.get("sensor.example_car_distance_to_arrival") is not None
    assert hass.states.get("sensor.example_car_time_to_arrival") is not None


async def test_asleep_car_does_not_show_a_stale_route(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Values are kept while asleep, but route and gear entities go unavailable."""
    mock_fleet(aioclient_mock, "online", _data(**ON_ROUTE))
    await setup_entry(hass, make_entry())
    assert hass.states.get(DESTINATION).state == "Example Place"

    mock_fleet(aioclient_mock, "asleep")
    freezer.tick(timedelta(minutes=16))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert len(calls_to(aioclient_mock, "/vehicle_data")) == 0
    for entity_id in (DEST_TRACKER, DESTINATION, DELAY, ARRIVAL_BATTERY, GEAR):
        assert hass.states.get(entity_id).state == STATE_UNAVAILABLE, entity_id
    # Last known heading and car position stay.
    assert float(hass.states.get(HEADING).state) == 95
    assert hass.states.get(TRACKER).attributes["latitude"] == 1.2345
