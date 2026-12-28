"""Docs and example dashboards stay in sync with the entities the integration creates.

The entity ids are not guessed from names: the integration is set up in a test
Home Assistant (commands, location, cached data and a Wall Connector on) and the
ids it registers are read back. Placeholder names only.
"""

from __future__ import annotations

import json

import yaml
from homeassistant.components.script.config import SCRIPT_ENTITY_SCHEMA
from homeassistant.helpers.script import async_validate_actions_config
from homeassistant.helpers.template import Template
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.vehicle_fleet.const import DOMAIN

from .conftest import make_entry, setup_entry
from .test_wall_connector import mock_energy

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
EXAMPLES = DOCS / "examples"
DASHBOARDS = (
    EXAMPLES / "dashboard.yaml",
    EXAMPLES / "dashboard-glass.yaml",
    EXAMPLES / "dashboard-charger.yaml",
)
ASSIST_SCRIPTS = EXAMPLES / "assist-prep-scripts.yaml"
ASSIST_USER_SCRIPTS = ("vehicle_preheat", "vehicle_max_defrost", "vehicle_cool_down")
ASSIST_HELPER_SCRIPT = "vehicle_prep_notify_when_ready"

DOMAINS = "sensor|binary_sensor|button|switch|number|select|lock|climate|cover|update|device_tracker|zone"
ENTITY = re.compile(rf"\b(?:{DOMAINS})\.[a-z0-9_]+\b")

# Not entities at all: a service name and the home zone.
NOT_ENTITIES = {"button.press", "zone.home"}

# Ids in the example dashboards that the integration does not create, with the reason.
ALLOWED_OTHER_IDS = {
    # Electrical details of the local Wall Connector integration (a different
    # integration); the card says it can be deleted when that is not installed.
    "sensor.tesla_wall_connector_phase_a_voltage": "local Wall Connector integration",
    "sensor.tesla_wall_connector_phase_a_current": "local Wall Connector integration",
    "sensor.tesla_wall_connector_phase_b_voltage": "local Wall Connector integration",
    "sensor.tesla_wall_connector_phase_b_current": "local Wall Connector integration",
    "sensor.tesla_wall_connector_grid_voltage": "local Wall Connector integration",
    "sensor.tesla_wall_connector_grid_frequency": "local Wall Connector integration",
    "sensor.tesla_wall_connector_mcu_temperature": "local Wall Connector integration",
    "sensor.tesla_wall_connector_pcb_temperature": "local Wall Connector integration",
}

# Entities the integration creates that no example dashboard shows, with the
# reason. Keys are the canonical ids ``<domain>.<device>.<suffix>``.
KNOWN_DASHBOARD_GAPS: dict[str, str] = {
    "select.car.seat_heater_third_row_left": "disabled by default (third row), so most cars have no entity",
    "select.car.seat_heater_third_row_right": "disabled by default (third row), so most cars have no entity",
    "sensor.fleet_api_usage.data_calls_this_month": "monthly totals; the usage section shows the daily counters and cost tiles",
    "sensor.fleet_api_usage.command_calls_this_month": "monthly totals; the usage section shows the daily counters and cost tiles",
    "sensor.fleet_api_usage.wake_calls_this_month": "monthly totals; the usage section shows the daily counters and cost tiles",
    "sensor.fleet_api_usage.other_calls_this_month_unpriced": "monthly totals; the usage section shows the daily counters and cost tiles",
    "sensor.fleet_api_usage.token_refreshes_today": "diagnostic counter, not meant for a dashboard",
    "sensor.fleet_api_usage.token_refreshes_this_month": "diagnostic counter, not meant for a dashboard",
    "sensor.fleet_api_usage.estimated_cost_today_after_discount": "the examples show cost today and the month after the discount",
}


def _ids(path: Path) -> set[str]:
    return set(ENTITY.findall(path.read_text(encoding="utf-8"))) - NOT_ENTITIES


async def _created_ids(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> set[str]:
    """Every entity id the integration registers, disabled-by-default ones included."""
    mock_energy(aioclient_mock)
    await setup_entry(
        hass,
        make_entry(options={"commands_enabled": True, "proxy_url": "https://proxy.example.com"}),
    )
    registry = er.async_get(hass)
    return {
        e.entity_id
        for e in registry.entities.values()
        if e.platform == DOMAIN
    }


WC_CREATED = re.compile(r"^wall_connector_[a-z0-9]{1,4}_(.+)$")


def canonical(entity_id: str) -> str | None:
    """Map an id to ``<domain>.<device>.<suffix>``; None if the prefix is unknown.

    Devices: ``car`` (placeholder ``example_car``, or any real car prefix passed in
    ``car_prefix``), ``wall_connector`` (placeholder ``example_wall_connector`` or
    the integration's ``wall_connector_<last 4 of the din>``) and ``fleet_api_usage``.
    """
    domain, name = entity_id.split(".", 1)
    if name.startswith("example_wall_connector_"):
        return f"{domain}.wall_connector.{name[len('example_wall_connector_'):]}"
    if name.startswith("example_car_"):
        return f"{domain}.car.{name[len('example_car_'):]}"
    if name.startswith("fleet_api_usage_"):
        return f"{domain}.fleet_api_usage.{name[len('fleet_api_usage_'):]}"
    match = WC_CREATED.match(name)
    if match and not name.startswith("wall_connector_energy"):
        return f"{domain}.wall_connector.{match.group(1)}"
    return None


async def test_example_dashboards_only_use_entities_the_integration_creates(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    created = {canonical(e) for e in await _created_ids(hass, aioclient_mock)}
    problems = []
    for path in DASHBOARDS:
        for entity_id in sorted(_ids(path)):
            if entity_id in ALLOWED_OTHER_IDS:
                continue
            group = canonical(entity_id)
            if group is None or group not in created:
                problems.append(f"{path.name}: {entity_id}")
    assert not problems, "ids that the integration does not create:\n" + "\n".join(problems)


async def test_created_entity_groups_are_shown_in_an_example_or_listed_as_gap(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    created = {canonical(e) for e in await _created_ids(hass, aioclient_mock)}
    assert None not in created, "an entity id has a prefix the test does not know"
    shown = {canonical(e) for path in DASHBOARDS for e in _ids(path)} - {None}
    missing = sorted(created - shown - set(KNOWN_DASHBOARD_GAPS))
    assert not missing, (
        "entities the integration creates that no example dashboard shows; add a tile "
        "or list them in KNOWN_DASHBOARD_GAPS with a reason: " + ", ".join(missing)
    )
    stale = sorted(g for g in KNOWN_DASHBOARD_GAPS if g in shown or g not in created)
    assert not stale, f"KNOWN_DASHBOARD_GAPS entries that are shown or no longer exist: {stale}"


LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def test_relative_markdown_links_resolve() -> None:
    bad = []
    for md in [ROOT / "README.md", *sorted(DOCS.glob("*.md"))]:
        for target in LINK.findall(md.read_text(encoding="utf-8")):
            parts = urlsplit(target)
            if parts.scheme or target.startswith("#"):
                continue
            path = unquote(parts.path)
            if not path:
                continue
            if not (md.parent / path).exists():
                bad.append(f"{md.relative_to(ROOT)}: {target}")
    assert not bad, "broken relative links:\n" + "\n".join(bad)


@pytest.mark.parametrize("doc", ["README.md", "docs/HOME-ASSISTANT.md"])
def test_example_dashboards_and_theme_are_linked(doc: str) -> None:
    text = (ROOT / doc).read_text(encoding="utf-8")
    targets = {urlsplit(t).path for t in LINK.findall(text)}
    wanted = {
        "docs/examples/dashboard.yaml",
        "docs/examples/dashboard-glass.yaml",
        "docs/examples/themes/vehicle_fleet_glass.yaml",
        "docs/examples/dashboard-charger.yaml",
    }
    resolved = set()
    for t in targets:
        p = (ROOT / doc).parent / t
        try:
            resolved.add(str(p.resolve().relative_to(ROOT)))
        except ValueError:
            pass
    missing = wanted - resolved
    assert not missing, f"{doc} does not link: {sorted(missing)}"


def test_documented_version_matches_manifest_and_mcp() -> None:
    manifest = json.loads((ROOT / "custom_components/vehicle_fleet/manifest.json").read_text())
    version = manifest["version"]
    title = (DOCS / "HOME-ASSISTANT.md").read_text(encoding="utf-8").splitlines()[0]
    found = re.search(r"\((\d+\.\d+\.\d+)\)", title)
    assert found and found.group(1) == version, title
    mcp = json.loads((ROOT / "mcp/vehicle-fleet/package.json").read_text())
    assert mcp["version"] == version


async def test_assist_prep_scripts_parse_and_only_use_entities_the_integration_creates(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    data = yaml.safe_load(ASSIST_SCRIPTS.read_text(encoding="utf-8"))
    assert isinstance(data, dict) and set(data) == {"script"}
    scripts = data["script"]
    assert set(scripts) == set(ASSIST_USER_SCRIPTS) | {ASSIST_HELPER_SCRIPT}
    for name in ASSIST_USER_SCRIPTS:
        assert scripts[name]["mode"] == "single", name
    assert scripts[ASSIST_HELPER_SCRIPT]["mode"] == "restart"
    for script in scripts.values():
        assert isinstance(script["sequence"], list) and script["sequence"]

    # Home Assistant's own script schema, including the nested actions.
    for name, script in scripts.items():
        SCRIPT_ENTITY_SCHEMA(script)
        await async_validate_actions_config(hass, script["sequence"])

    # Every template parses.
    templates = list(_templates(data))
    assert templates, "no templates found in the Assist prep scripts"
    for source in templates:
        Template(source, hass).ensure_valid()

    # The three user-facing scripts do not wait for the cabin themselves. Each
    # records the cabin temperature, then starts the helper without waiting.
    for name in ASSIST_USER_SCRIPTS:
        sequence = scripts[name]["sequence"]
        assert all(
            "vehicle_state" in step["wait_template"]
            for step in _steps(sequence)
            if "wait_template" in step
        ), f"{name} still waits for the cabin"
        assert not any(
            str(step.get("action", "")).startswith("notify.") for step in _steps(sequence)
        ), f"{name} still sends the notification itself"
        assert "sensor.example_car_inside_temperature" in sequence[0]["variables"]["start_temp"], name
        launch = sequence[-1]
        assert launch["action"] == "script.turn_on", name
        assert launch["target"] == {"entity_id": f"script.{ASSIST_HELPER_SCRIPT}"}, name
        passed = launch["data"]["variables"]
        assert passed["mode"] in {"preheat", "max_defrost", "cool_down"}, name
        assert "start_temp" in passed, name

    # Max defrost turns climate on before defrost, so the seat and steering
    # wheel heaters that follow are not refused as "climate off".
    actions = [
        (step.get("action"), (step.get("target") or {}).get("entity_id"))
        for step in scripts["vehicle_max_defrost"]["sequence"]
        if "action" in step
    ]
    assert ("climate.turn_on", "climate.example_car_climate") in actions
    assert actions.index(("climate.turn_on", "climate.example_car_climate")) < actions.index(
        ("switch.turn_on", "switch.example_car_defrost")
    )

    helper = scripts[ASSIST_HELPER_SCRIPT]["sequence"]
    assert any(step.get("delay") == "00:00:25" for step in helper), "helper has no settle delay"
    waits = [step for step in _steps(helper) if "wait_template" in step]
    assert sorted(step["timeout"] for step in waits) == ["00:15:00", "00:20:00"]
    assert any(
        step.get("action") == "notify.mobile_app_example_phone" for step in helper
    ), "helper does not notify"

    created = {canonical(e) for e in await _created_ids(hass, aioclient_mock)}
    ids = _ids(ASSIST_SCRIPTS) - SERVICE_LIKE
    assert ids, "no entity ids found in the Assist prep scripts"
    problems = []
    for entity_id in sorted(ids):
        group = canonical(entity_id)
        if group is None or group not in created:
            problems.append(entity_id)
    assert not problems, "ids that the integration does not create: " + ", ".join(problems)


def _steps(value: object):
    """Every mapping inside a script sequence, nested ones included."""
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _steps(item)
    elif isinstance(value, list):
        for item in value:
            yield from _steps(item)


def _templates(value: object):
    """Every string that holds a Jinja template."""
    if isinstance(value, str):
        if "{{" in value or "{%" in value:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _templates(item)
    elif isinstance(value, list):
        for item in value:
            yield from _templates(item)


# Service names that look like entity ids, plus the placeholder targets that
# belong to other integrations (notifications and an optional speaker).
OTHER_PLACEHOLDER_IDS = {
    "notify.mobile_app_example_phone",
    "tts.example_speaker",
    "media_player.example_speaker",
}
SERVICE_LIKE = {
    "climate.set_temperature",
    "climate.turn_on",
    "select.select_option",
    "switch.turn_on",
    "tts.speak",
}


def test_assist_prep_scripts_use_example_car_placeholders_only() -> None:
    text = ASSIST_SCRIPTS.read_text(encoding="utf-8")
    for entity_id in _ids(ASSIST_SCRIPTS) - SERVICE_LIKE:
        assert entity_id.split(".", 1)[1].startswith("example_car_"), entity_id
    others = (
        set(re.findall(r"\b(?:notify|tts|media_player)\.[a-z0-9_]+\b", text)) - SERVICE_LIKE
    )
    assert "notify.mobile_app_example_phone" in others
    assert others <= OTHER_PLACEHOLDER_IDS, sorted(others - OTHER_PLACEHOLDER_IDS)


@pytest.mark.parametrize("doc", ["README.md", "docs/HOME-ASSISTANT.md"])
def test_assist_prep_scripts_are_linked(doc: str) -> None:
    text = (ROOT / doc).read_text(encoding="utf-8")
    resolved = set()
    for target in LINK.findall(text):
        path = urlsplit(target).path
        if not path:
            continue
        try:
            resolved.add(str(((ROOT / doc).parent / path).resolve().relative_to(ROOT)))
        except ValueError:
            pass
    assert "docs/examples/assist-prep-scripts.yaml" in resolved, f"{doc} does not link the Assist prep scripts"


WC_SESSION_ENERGY = "sensor.example_wall_connector_session_energy"


def _all_cards(node: object):
    """Every card mapping in a dashboard view, nested cards included."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _all_cards(value)
    elif isinstance(node, list):
        for item in node:
            yield from _all_cards(item)


def _card_entities(card: dict) -> list[str]:
    out = []
    for item in card.get("entities", []) or []:
        out.append(item if isinstance(item, str) else item.get("entity"))
    return out


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.name)
async def test_example_dashboards_chart_home_wall_connector_energy_from_local_statistics(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, path: Path
) -> None:
    """Every example charts home Wall Connector energy per day from local statistics."""
    view = yaml.safe_load(path.read_text(encoding="utf-8"))
    charts = [
        card
        for card in _all_cards(view)
        if card.get("type") == "statistics-graph" and WC_SESSION_ENERGY in _card_entities(card)
    ]
    assert len(charts) == 1, f"{path.name}: expected one home Wall Connector statistics chart"
    chart = charts[0]
    assert chart["chart_type"] == "bar"
    assert chart["period"] == "day"
    assert 7 <= chart["days_to_show"] <= 30
    # Session energy is total_increasing and resets at plug-in, so "change" is
    # the energy delivered in each period.
    assert chart["stat_types"] == ["change"]
    assert chart["visibility"] == [
        {"condition": "state", "entity": WC_SESSION_ENERGY, "state_not": "unavailable"}
    ]

    # The charted sensor is one the integration creates, and it keeps long-term
    # statistics (state class total_increasing).
    created = await _created_ids(hass, aioclient_mock)
    matches = [e for e in created if canonical(e) == canonical(WC_SESSION_ENERGY)]
    assert matches, "the integration does not create the Wall Connector session energy sensor"
    for entity_id in matches:
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes.get("state_class") == "total_increasing", entity_id
        assert state.attributes.get("device_class") == "energy", entity_id


def test_home_assistant_doc_mentions_the_home_wall_connector_chart() -> None:
    text = (DOCS / "HOME-ASSISTANT.md").read_text(encoding="utf-8")
    assert "Both example dashboards include a local Home Wall Connector chart" in text
