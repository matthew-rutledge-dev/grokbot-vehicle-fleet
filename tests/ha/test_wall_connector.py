"""Wall Connector live_status entities, session events and session energy. Placeholder identifiers only."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet.const import (
    DOMAIN,
    EVENT_WALL_CONNECTOR_SESSION,
    WALL_CONNECTOR_STATES,
)
from custom_components.vehicle_fleet.energy import (
    apply_session_energy,
    extra_ids,
    map_state,
    max_integration_seconds,
    normalize_vin,
    parse_wall_connectors,
    reported_energy_kwh,
    site_id_from_product,
    trapezoid_kwh,
    vin_last6,
)

from .conftest import (
    BASE,
    LIST_URL,
    PRODUCTS_URL,
    VEHICLE_DATA_CACHED_URL,
    VEHICLE_DATA_URL,
    VEHICLE_URL,
    VIN,
    make_entry,
    product,
    setup_entry,
)

SITE = "1234567890"
DIN = "WC-EXAMPLE-0001"
DIN2 = "WC-EXAMPLE-0002"
VIN2 = "5YJ000000EXAMPL2"
LIVE_URL = f"{BASE}/api/1/energy_sites/{SITE}/live_status"
CHARGER_URL = f"{BASE}/api/1/energy_sites/{SITE}/charger_live_status"


def energy_product() -> dict[str, Any]:
    """An energy site product with a placeholder Wall Connector din."""
    return {
        "energy_site_id": int(SITE),
        "site_name": "Example Site",
        "resource_type": "battery",
        "components": {"battery": True, "wall_connectors": [{"din": DIN}]},
    }


def live_payload(
    *,
    state: int = 2,
    vin: str | None = None,
    power: float = 0,
    fault: int = 2,
    extra: dict[str, Any] | None = None,
    connectors: list[dict[str, Any]] | None = None,
    timestamp: str = "2026-11-30T13:47:00-05:00",
) -> dict[str, Any]:
    """A live_status response body (the ``response`` object)."""
    if connectors is None:
        wc: dict[str, Any] = {
            "din": DIN,
            "wall_connector_state": state,
            "wall_connector_fault_state": fault,
            "wall_connector_power": power,
        }
        if vin:
            wc["vin"] = vin
        if extra:
            wc.update(extra)
        connectors = [wc]
    return {
        "solar_power": 0,
        "load_power": 0,
        "timestamp": timestamp,
        "wall_connectors": connectors,
    }


def mock_energy(
    aioclient_mock: AiohttpClientMocker,
    *,
    vehicle_state: str = "asleep",
    live: dict[str, Any] | None = None,
    products: list | None = None,
    live_status: int = 200,
    products_status: int = 200,
    charger: dict[str, Any] | None = None,
    charger_status: int = 404,
    charger_headers: dict[str, str] | None = None,
) -> None:
    """Vehicle list plus one energy site and a live_status payload."""
    aioclient_mock.clear_requests()
    aioclient_mock.get(LIST_URL, json={"response": [product(vehicle_state)], "count": 1})
    if products_status != 200:
        aioclient_mock.get(PRODUCTS_URL, status=products_status, json={"error": "unauthorized_missing_scopes"})
    else:
        aioclient_mock.get(
            PRODUCTS_URL,
            json={"response": products if products is not None else [product(vehicle_state), energy_product()]},
        )
    aioclient_mock.get(VEHICLE_URL, json={"response": product(vehicle_state)})
    aioclient_mock.get(VEHICLE_DATA_URL, json={"response": {"vin": VIN, "state": vehicle_state}})
    aioclient_mock.get(VEHICLE_DATA_CACHED_URL, status=404, json={"error": "no cached data"})
    # charger_live_status is not available unless a test passes an answer.
    if charger is not None:
        aioclient_mock.get(CHARGER_URL, json={"response": charger})
    else:
        aioclient_mock.get(
            CHARGER_URL, status=charger_status, json={"error": "not found"}, headers=charger_headers
        )
    if live_status != 200:
        aioclient_mock.get(
            LIVE_URL, status=live_status, json={"error": "unauthorized_missing_scopes"}
        )
    else:
        aioclient_mock.get(LIVE_URL, json={"response": live if live is not None else live_payload()})


def entity_id(entity_registry: er.EntityRegistry, unique: str) -> str:
    entry = entity_registry.async_get_entity_id("sensor", DOMAIN, unique)
    assert entry is not None, unique
    return entry


# ---- helpers (no I/O) --------------------------------------------------------


def test_parse_wall_connectors_list_dict_and_missing() -> None:
    """A missing list is empty; list and din-keyed dict forms both work."""
    assert parse_wall_connectors({}) == []
    assert parse_wall_connectors({"wall_connectors": None}) == []
    assert parse_wall_connectors("nope") == []
    listed = parse_wall_connectors({"wall_connectors": [{"din": DIN, "vin": VIN}, {"din": 1}, "x"]})
    assert [w["din"] for w in listed] == [DIN]
    keyed = parse_wall_connectors({"wall_connectors": {DIN: {"din": DIN, "vin": VIN}}})
    assert keyed[0]["vin"] == VIN


def test_site_id_and_vin_helpers() -> None:
    """Only safe digit site ids and non-empty VINs are kept."""
    assert site_id_from_product({"energy_site_id": int(SITE)}) == SITE
    assert site_id_from_product({"energy_site_id": SITE}) == SITE
    assert site_id_from_product({"vin": VIN}) is None
    assert site_id_from_product({"energy_site_id": True}) is None
    assert site_id_from_product({"energy_site_id": "not-digits"}) is None
    assert normalize_vin("  " + VIN + "  ") == VIN
    assert normalize_vin("") is None
    assert normalize_vin(None) is None
    assert vin_last6(VIN) == "XAMPLE"
    assert map_state(2) == "unplugged"
    assert map_state(4) == "plugged_not_charging"
    assert map_state(1) == "charging"
    assert map_state(99) is None
    assert extra_ids({"sid": "SID-EXAMPLE-1", "din": DIN}) == {"sid": "SID-EXAMPLE-1"}


def test_trapezoid_and_reported_energy_helpers() -> None:
    """Power in watts, energy in kWh; known field names only."""
    # Constant 11370 W for 15 minutes = 2.8425 kWh.
    assert trapezoid_kwh(11370, 11370, 15 * 60) == 2.8425
    assert trapezoid_kwh(11370, 0, 15 * 60) == 1.42125
    assert trapezoid_kwh(None, 1000, 0) == 0
    assert trapezoid_kwh(-100, 100, 3600) == 0.05  # negative sample floored to 0
    assert reported_energy_kwh({"energy_added_kwh": 4.5}) == 4.5
    assert reported_energy_kwh({"energy_added_wh": 2500}) == 2.5
    assert reported_energy_kwh({"energy_kwh": 1.25}) == 1.25
    assert reported_energy_kwh({"wall_connector_power": 11370}) is None
    assert reported_energy_kwh({"energy_left": 8000}) is None
    assert max_integration_seconds(__import__("datetime").timedelta(minutes=15)) == 30 * 60
    assert max_integration_seconds(__import__("datetime").timedelta(minutes=5)) == 30 * 60
    assert max_integration_seconds(__import__("datetime").timedelta(minutes=20)) == 40 * 60


# ---- setup and entities ------------------------------------------------------


async def test_charging_session_exposes_vin_state_power_and_fault(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """A charging capture (state 1, power > 0, VIN present) fills the entities."""
    mock_energy(
        aioclient_mock,
        live=live_payload(state=1, vin=VIN, power=11370, fault=2, extra={"sid": "SID-EXAMPLE-1"}),
    )
    entry = make_entry()
    await setup_entry(hass, entry)

    vin_eid = entity_id(entity_registry, f"{DIN}-wall_connector_vin")
    state = hass.states.get(vin_eid)
    assert state is not None
    assert state.state == "XAMPLE"
    assert state.attributes["vin"] == VIN
    assert state.attributes["din"] == DIN
    assert state.attributes["sid"] == "SID-EXAMPLE-1"

    status = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_state"))
    assert status is not None
    assert status.state == "charging"
    assert status.attributes["wall_connector_state"] == 1

    power = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_power"))
    assert power is not None
    # Native unit is W; HA may display kW. The numeric value is 11370 W.
    assert float(power.state) in {11370.0, 11.37} or float(power.state) == 11370

    fault = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_fault_state"))
    assert fault is not None
    assert fault.state == "2"

    last = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_last_session_vin"))
    assert last is not None
    assert last.state == "XAMPLE"
    assert last.attributes["vin"] == VIN

    # Same scan interval as the vehicle coordinators; no vehicle wake.
    site = entry.runtime_data.energy_sites[0]
    vehicle = entry.runtime_data.vehicles[0]
    assert site.coordinator.update_interval == vehicle.coordinator.update_interval
    assert site.coordinator.update_interval == timedelta(minutes=15)
    assert not any(c[0].lower() == "post" for c in aioclient_mock.mock_calls)
    assert not any(str(c[1]).endswith("/wake_up") for c in aioclient_mock.mock_calls)


async def test_unplugged_clears_vin_and_keeps_last_session(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """After unplug, the VIN sensor is unknown and last-session VIN remains."""
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370))
    entry = make_entry()
    await setup_entry(hass, entry)

    mock_energy(aioclient_mock, live=live_payload(state=2, vin=None, power=0))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()

    vin_state = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_vin"))
    assert vin_state is not None
    assert vin_state.state in {"unknown", "unavailable"}
    assert vin_state.attributes.get("vin") is None

    last = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_last_session_vin"))
    assert last is not None
    assert last.state == "XAMPLE"
    assert last.attributes["vin"] == VIN

    status = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_state"))
    assert status is not None
    assert status.state == "unplugged"
    assert status.attributes["wall_connector_state"] == 2


async def test_session_events_on_plug_unplug_and_vin_change(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The integration fires vehicle_fleet_wall_connector_session on transitions."""
    events: list[dict[str, Any]] = []

    @callback
    def _capture(event) -> None:
        events.append(dict(event.data))

    hass.bus.async_listen(EVENT_WALL_CONNECTOR_SESSION, _capture)

    mock_energy(aioclient_mock, live=live_payload(state=2))
    entry = make_entry()
    await setup_entry(hass, entry)
    # First poll is unplugged and has no previous VIN: no event.
    assert events == []

    mock_energy(aioclient_mock, live=live_payload(state=4, vin=VIN, power=0))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[-1]["event"] == "plugged"
    assert events[-1]["vin"] == VIN
    assert events[-1]["vin_last6"] == "XAMPLE"
    assert events[-1]["din"] == DIN
    assert events[-1]["energy_site_id"] == SITE
    assert "timestamp" in events[-1]

    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN2, power=7000))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    assert events[-1]["event"] == "vin_changed"
    assert events[-1]["vin"] == VIN2
    assert events[-1]["previous_vin"] == VIN

    mock_energy(aioclient_mock, live=live_payload(state=2))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    assert events[-1]["event"] == "unplugged"
    assert events[-1]["vin"] == VIN2
    assert events[-1]["vin_last6"] == "XAMPL2"
    assert events[-1]["previous_vin"] == VIN2
    assert "energy_kwh" in events[-1]
    assert "started" in events[-1]
    assert "ended" in events[-1]


async def test_missing_wall_connectors_does_not_crash(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """No wall_connectors key: setup succeeds and no WC entities are created."""
    payload = {"solar_power": 0, "timestamp": "2026-11-30T13:47:00-05:00"}
    mock_energy(aioclient_mock, live=payload)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.runtime_data.vehicles
    assert entry.runtime_data.energy_sites
    assert entity_registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}-wall_connector_vin") is None
    # Vehicle sensors still exist.
    assert hass.states.get("sensor.example_car_vehicle") is not None or any(
        e.unique_id.startswith(VIN) for e in entity_registry.entities.values()
    )


async def test_missing_scope_on_products_leaves_vehicles_working(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog,
) -> None:
    """A 403 listing products is logged once and does not fail setup."""
    mock_energy(aioclient_mock, products_status=403)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.runtime_data.vehicles
    assert entry.runtime_data.energy_sites == []
    assert "energy_device_data" in caplog.text


async def test_missing_scope_on_live_status_leaves_vehicles_working(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog,
) -> None:
    """A 403 on live_status is logged once and does not fail setup."""
    mock_energy(aioclient_mock, live_status=403)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.runtime_data.vehicles
    # Coordinator is kept but reports missing scope; no crash.
    assert entry.runtime_data.energy_sites
    assert entry.runtime_data.energy_sites[0].coordinator.missing_scope is True
    assert caplog.text.count("energy_device_data") >= 1

    # A second refresh must not log the warning again.
    before = caplog.text.count("energy_device_data")
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    assert caplog.text.count("energy_device_data") == before


async def test_energy_poll_does_not_touch_vehicles(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Refreshing live_status never calls a vehicle path or sends a POST."""
    mock_energy(aioclient_mock, vehicle_state="asleep", live=live_payload(state=2))
    entry = make_entry()
    await setup_entry(hass, entry)

    mock_energy(aioclient_mock, vehicle_state="asleep", live=live_payload(state=4, vin=VIN))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    vehicle_paths = [
        c
        for c in aioclient_mock.mock_calls
        if "/vehicles/" in str(c[1]) or str(c[1]).endswith("/vehicles")
    ]
    # The refresh itself must not have hit /vehicles/{vin} or vehicle_data.
    # clear_requests in mock_energy dropped history, so only post-refresh calls remain
    # plus the remocked list/products if something re-fetched them. The energy
    # coordinator only calls live_status.
    live_calls = [c for c in aioclient_mock.mock_calls if str(c[1]).endswith("/live_status")]
    assert live_calls
    assert not any("/vehicle_data" in str(c[1]) for c in aioclient_mock.mock_calls)
    assert not any(c[0].lower() == "post" for c in aioclient_mock.mock_calls)
    # The energy coordinator does not request the vehicle summary.
    assert not any(str(c[1]).endswith(f"/vehicles/{VIN}") for c in aioclient_mock.mock_calls)
    del vehicle_paths  # documented above; not asserted as a unit


async def test_new_connector_din_adds_entities(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """A din that appears on a later poll gets entities without a reload."""
    mock_energy(aioclient_mock, live=live_payload(state=2))
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entity_registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}-wall_connector_vin")
    assert entity_registry.async_get_entity_id("sensor", DOMAIN, f"{DIN2}-wall_connector_vin") is None

    two = [
        {"din": DIN, "wall_connector_state": 2, "wall_connector_fault_state": 2, "wall_connector_power": 0},
        {
            "din": DIN2,
            "vin": VIN,
            "wall_connector_state": 4,
            "wall_connector_fault_state": 2,
            "wall_connector_power": 0,
        },
    ]
    mock_energy(aioclient_mock, live=live_payload(connectors=two))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    assert entity_registry.async_get_entity_id("sensor", DOMAIN, f"{DIN2}-wall_connector_vin")
    state = hass.states.get(entity_id(entity_registry, f"{DIN2}-wall_connector_vin"))
    assert state is not None
    assert state.state == "XAMPLE"
    assert state.attributes["vin"] == VIN


async def test_dict_shaped_wall_connectors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """Some live_status captures return wall_connectors as a din-keyed object."""
    payload = live_payload(state=4, vin=VIN, power=0)
    payload["wall_connectors"] = {DIN: payload["wall_connectors"][0]}
    mock_energy(aioclient_mock, live=payload)
    await setup_entry(hass, make_entry())
    state = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_vin"))
    assert state is not None
    assert state.state == "XAMPLE"
    assert state.attributes["vin"] == VIN


async def test_mapped_states_cover_captured_codes() -> None:
    """Captured codes used in tests have a stable enum string."""
    assert WALL_CONNECTOR_STATES[1] == "charging"
    assert WALL_CONNECTOR_STATES[2] == "unplugged"
    assert WALL_CONNECTOR_STATES[4] == "plugged_not_charging"


# ---- session energy ----------------------------------------------------------

T0 = "2026-11-30T13:47:00-05:00"
T1 = "2026-11-30T14:02:00-05:00"  # +15 min
T2 = "2026-11-30T14:17:00-05:00"  # +30 min
T_LONG = "2026-11-30T16:17:00-05:00"  # +2.5 h from T1, beyond the integration cap


async def test_session_energy_integrates_power_and_resets_at_plugin(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """Trapezoid of wall_connector_power between polls; session_energy resets at plug-in."""
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T0))
    entry = make_entry()
    await setup_entry(hass, entry)

    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 0.0
    assert energy.attributes["vin"] == VIN
    assert energy.attributes["vin_last6"] == "XAMPLE"
    assert energy.attributes["device_class"] == "energy"
    assert energy.attributes["state_class"] == "total_increasing"
    assert energy.attributes["unit_of_measurement"] == "kWh"

    last_e = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_last_session_energy"))
    assert last_e is not None
    assert last_e.state in {"unknown", "unavailable"}

    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T1))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 2.8425

    mock_energy(aioclient_mock, live=live_payload(state=2, vin=None, power=0, timestamp=T2))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    # Final interval is a triangle from 11370 W to 0 over 15 minutes = +1.42125.
    expected = 2.8425 + 1.42125
    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == expected
    last_e = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_last_session_energy"))
    assert last_e is not None
    assert float(last_e.state) == expected
    assert last_e.attributes["vin"] == VIN
    assert last_e.attributes["vin_last6"] == "XAMPLE"
    assert last_e.attributes["started"]
    assert last_e.attributes["ended"]

    events: list[dict[str, Any]] = []

    @callback
    def _capture(event) -> None:
        events.append(dict(event.data))

    hass.bus.async_listen(EVENT_WALL_CONNECTOR_SESSION, _capture)

    # A new plug-in resets session_energy; last_session_energy stays.
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN2, power=7000, timestamp=T2))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 0.0
    assert energy.attributes["vin"] == VIN2
    last_e = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_last_session_energy"))
    assert last_e is not None
    assert float(last_e.state) == expected
    assert last_e.attributes["vin"] == VIN
    assert events[-1]["event"] == "plugged"
    assert events[-1]["vin"] == VIN2


async def test_reported_energy_field_is_preferred_over_integral(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
) -> None:
    """If live_status includes a session energy field, use it instead of the trapezoid."""
    mock_energy(
        aioclient_mock,
        live=live_payload(
            state=1, vin=VIN, power=11370, timestamp=T0, extra={"energy_added_kwh": 1.25}
        ),
    )
    entry = make_entry()
    await setup_entry(hass, entry)
    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 1.25
    assert energy.attributes["energy_source"] == "reported"

    mock_energy(
        aioclient_mock,
        live=live_payload(
            state=1, vin=VIN, power=11370, timestamp=T1, extra={"energy_added_kwh": 4.0}
        ),
    )
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 4.0

    mock_energy(
        aioclient_mock,
        live=live_payload(
            state=2, vin=None, power=0, timestamp=T2, extra={"energy_added_kwh": 4.5}
        ),
    )
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    last_e = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_last_session_energy"))
    assert last_e is not None
    assert float(last_e.state) == 4.5
    assert last_e.attributes["vin"] == VIN


async def test_unplug_event_includes_energy_and_session_vin(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The unplug event carries energy_kwh, started, ended and the session VIN."""
    events: list[dict[str, Any]] = []

    @callback
    def _capture(event) -> None:
        events.append(dict(event.data))

    hass.bus.async_listen(EVENT_WALL_CONNECTOR_SESSION, _capture)
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T0))
    entry = make_entry()
    await setup_entry(hass, entry)
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T1))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()
    mock_energy(aioclient_mock, live=live_payload(state=2, timestamp=T2))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()

    unplug = [e for e in events if e["event"] == "unplugged"]
    assert len(unplug) == 1
    payload = unplug[0]
    assert payload["vin"] == VIN
    assert payload["vin_last6"] == "XAMPLE"
    assert payload["energy_kwh"] == 2.8425 + 1.42125
    assert payload["started"]
    assert payload["ended"]
    assert payload["din"] == DIN


async def test_session_energy_survives_reload_and_skips_long_gaps(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entity_registry: er.EntityRegistry,
    hass_storage: dict,
) -> None:
    """Session energy is persisted in .storage with the full VIN; long gaps are not filled in."""
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T0))
    entry = make_entry()
    await setup_entry(hass, entry)
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T1))
    await entry.runtime_data.energy_sites[0].coordinator.async_refresh()
    await hass.async_block_till_done()

    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 2.8425

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    key = f"{DOMAIN}.{entry.entry_id}.energy.{SITE}"
    assert key in hass_storage
    stored = hass_storage[key]["data"]["wall_connectors"][DIN]
    assert stored["vin"] == VIN
    assert stored["session_energy"] == 2.8425
    assert stored["session_started"]

    # Still charging after a 15-minute gap: integration continues from storage.
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T2))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 5.685

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # A multi-hour gap after restart is not filled in at the last power.
    mock_energy(aioclient_mock, live=live_payload(state=1, vin=VIN, power=11370, timestamp=T_LONG))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    energy = hass.states.get(entity_id(entity_registry, f"{DIN}-wall_connector_session_energy"))
    assert energy is not None
    assert float(energy.state) == 5.685


async def test_lifetime_energy_field_is_differenced_from_plugin_reading() -> None:
    """A lifetime-scale energy reading is a meter: session energy is the delta since plug-in."""
    from datetime import datetime, timezone

    now = datetime(2026, 11, 30, 18, 47, tzinfo=timezone.utc)
    prev: dict[str, Any] = {}
    start = {
        "vin": VIN,
        "wall_connector_state": 1,
        "wall_connector_power": 11370,
    }
    ended = apply_session_energy(prev, start, {"energy_kwh": 12500.0}, now, 30 * 60)
    assert ended is None
    assert start["session_energy"] == 0.0
    assert start["energy_baseline"] == 12500.0
    assert start["energy_baseline_set"] is True
    assert start["energy_source"] == "reported"

    later = {
        "vin": VIN,
        "wall_connector_state": 1,
        "wall_connector_power": 11370,
    }
    later_now = datetime(2026, 11, 30, 19, 2, tzinfo=timezone.utc)
    apply_session_energy(start, later, {"energy_kwh": 12504.5}, later_now, 30 * 60)
    assert later["session_energy"] == 4.5


def _energy_now(minutes: int = 0):
    from datetime import datetime, timedelta, timezone

    return datetime(2026, 11, 30, 18, 47, tzinfo=timezone.utc) + timedelta(minutes=minutes)


def _energy_snap(*, state: int = 1, power: float = 11370, vin: str | None = VIN) -> dict[str, Any]:
    return {"vin": vin, "wall_connector_state": state, "wall_connector_power": power}


def test_lifetime_check_runs_whenever_baseline_is_missing() -> None:
    """Baselining is not limited to plug-in, and works for meters under 1000 kWh."""
    # A new charger under the 1000 kWh cutoff is still a lifetime meter.
    start: dict[str, Any] = _energy_snap()
    apply_session_energy({}, start, {"energy_kwh": 250.0}, _energy_now(), 30 * 60)
    assert start["session_energy"] == 0.0
    assert start["energy_baseline"] == 250.0
    assert start["energy_baseline_set"] is True

    later: dict[str, Any] = _energy_snap()
    apply_session_energy(start, later, {"energy_kwh": 254.5}, _energy_now(15), 30 * 60)
    assert later["session_energy"] == 4.5

    # The field first appears mid-session (upgrade, or Tesla starts sending it).
    first: dict[str, Any] = _energy_snap()
    apply_session_energy({}, first, {}, _energy_now(), 30 * 60)
    assert first["session_energy"] == 0.0
    assert first.get("energy_baseline_set") is False

    mid: dict[str, Any] = _energy_snap()
    apply_session_energy(first, mid, {}, _energy_now(15), 30 * 60)
    assert mid["session_energy"] == 2.8425
    assert mid.get("energy_baseline_set") is False

    appeared: dict[str, Any] = _energy_snap()
    apply_session_energy(mid, appeared, {"energy_kwh": 250.0}, _energy_now(30), 30 * 60)
    assert appeared["session_energy"] == 2.8425
    assert appeared["energy_baseline"] == 250.0
    assert appeared["session_energy"] != 250.0

    after: dict[str, Any] = _energy_snap()
    apply_session_energy(appeared, after, {"energy_kwh": 254.5}, _energy_now(45), 30 * 60)
    assert after["session_energy"] == 7.3425


def test_unplug_keeps_energy_when_reported_counter_resets() -> None:
    """A session counter that zeroes on the unplug poll must not wipe last_session_energy."""
    start: dict[str, Any] = _energy_snap()
    apply_session_energy({}, start, {"energy_added_kwh": 1.25}, _energy_now(), 30 * 60)
    mid: dict[str, Any] = _energy_snap()
    apply_session_energy(start, mid, {"energy_added_kwh": 4.0}, _energy_now(15), 30 * 60)
    assert mid["session_energy"] == 4.0

    end: dict[str, Any] = _energy_snap(state=2, power=0, vin=None)
    ended = apply_session_energy(mid, end, {"energy_added_kwh": 0}, _energy_now(30), 30 * 60)
    assert ended is not None
    assert ended["energy_kwh"] == 4.0
    assert end["last_session_energy"] == 4.0
    assert end["session_energy"] == 4.0


def test_meter_rollback_rebaselines_and_keeps_accumulated_energy() -> None:
    """If a lifetime meter drops below the baseline, keep energy so far and re-baseline."""
    start: dict[str, Any] = _energy_snap()
    apply_session_energy({}, start, {"energy_kwh": 12500.0}, _energy_now(), 30 * 60)
    mid: dict[str, Any] = _energy_snap()
    apply_session_energy(start, mid, {"energy_kwh": 12504.5}, _energy_now(15), 30 * 60)
    assert mid["session_energy"] == 4.5

    rolled: dict[str, Any] = _energy_snap()
    apply_session_energy(mid, rolled, {"energy_kwh": 100.0}, _energy_now(30), 30 * 60)
    assert rolled["session_energy"] == 4.5
    assert rolled["energy_baseline"] == 100.0

    after: dict[str, Any] = _energy_snap()
    apply_session_energy(rolled, after, {"energy_kwh": 103.0}, _energy_now(45), 30 * 60)
    assert after["session_energy"] == 7.5

