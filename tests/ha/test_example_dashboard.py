"""The shipped example dashboard and theme stay valid and generic."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples"
ENTITY = re.compile(
    r"\b(?:sensor|binary_sensor|button|switch|number|select|lock|climate|update|device_tracker|zone)\.[a-z0-9_]+\b"
)
ALLOWED_PREFIXES = (
    "example_car",
    "example_wall_connector",
    "fleet_api_usage",
    "tesla_wall_connector",
    "vehicle_fleet",
    "home",  # zone.home
    "press",  # button.press service name
)


def _cards(node):
    yield node
    for child in node.get("cards", []) or []:
        yield from _cards(child)


def test_glass_dashboard_parses_and_uses_placeholders() -> None:
    text = (EXAMPLES / "dashboard-glass.yaml").read_text(encoding="utf-8")
    view = yaml.safe_load(text)
    assert view["type"] == "sections"
    assert len(view["sections"]) >= 8
    for entity in ENTITY.findall(text):
        name = entity.split(".", 1)[1]
        assert name.startswith(ALLOWED_PREFIXES), entity


def test_glass_dashboard_buttons_hide_only_when_unavailable() -> None:
    view = yaml.safe_load((EXAMPLES / "dashboard-glass.yaml").read_text(encoding="utf-8"))
    seen = 0
    for section in view["sections"]:
        for card in _cards(section):
            for cond in card.get("visibility", []) or []:
                if cond.get("entity", "").startswith("button."):
                    seen += 1
                    assert cond == {
                        "condition": "state",
                        "entity": cond["entity"],
                        "state_not": "unavailable",
                    }
    assert seen >= 3


def test_glass_dashboard_never_shows_a_full_vin() -> None:
    text = (EXAMPLES / "dashboard-glass.yaml").read_text(encoding="utf-8")
    assert not re.search(r"\b[A-HJ-NPR-Z0-9]{17}\b", text)
    assert "'vin'" not in text and '"vin"' not in text


def test_glass_theme_is_dark_mode_core_variables() -> None:
    themes = yaml.safe_load((EXAMPLES / "themes" / "vehicle_fleet_glass.yaml").read_text(encoding="utf-8"))
    (name, theme), = themes.items()
    assert name == "Vehicle Fleet Glass"
    dark = theme["modes"]["dark"]
    for key in ("ha-card-background", "ha-card-backdrop-filter", "ha-card-border-color", "card-background-color"):
        assert key in dark
    # dialogs and pickers use card-background-color, so it must stay opaque
    assert not dark["card-background-color"].startswith("rgba")
