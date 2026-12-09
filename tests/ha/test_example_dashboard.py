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
)
# Not entities: the button.press service name and the home zone, allowed exactly.
NOT_ENTITIES = {"button.press", "zone.home"}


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
        if entity in NOT_ENTITIES:
            continue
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
    assert not VIN.search(text)
    assert "'vin'" not in text and '"vin"' not in text


VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b", re.IGNORECASE)
URL = re.compile(r"(?:https?://|\bwww\.)\S+", re.IGNORECASE)
IP = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# A dotted host name, or a local ".local" / ".lan" / ".ts.net" name.
HOSTNAME = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|app|local|lan|home|internal|ts\.net)\b",
    re.IGNORECASE,
)


def _png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, i = [], 8
    while i < len(data):
        length = int.from_bytes(data[i : i + 4], "big")
        chunks.append((data[i + 4 : i + 8], data[i + 8 : i + 8 + length]))
        i += 12 + length
    return chunks


def _png_text_and_metadata(data: bytes) -> str:
    """Text of the PNG text chunks (tEXt, zTXt, iTXt), decompressed where needed."""
    import zlib

    parts = []
    for kind, body in _png_chunks(data):
        if kind == b"tEXt":
            parts.append(body)
        elif kind == b"zTXt":
            parts.append(zlib.decompress(body.split(b"\x00", 1)[1][1:]))
        elif kind == b"iTXt":
            keyword, rest = body.split(b"\x00", 1)
            compressed = rest[0] == 1
            rest = rest[2:]  # compression flag and method
            _language, rest = rest.split(b"\x00", 1)
            _translated, text = rest.split(b"\x00", 1)
            parts.append(zlib.decompress(text) if compressed else text)
        elif kind in (b"eXIf",):
            parts.append(body)
    return "\n".join(p.decode("utf-8", "replace") for p in parts)


def test_glass_preview_png_has_no_private_text() -> None:
    data = (EXAMPLES / "dashboard-glass-preview.png").read_bytes()
    text = _png_text_and_metadata(data)
    # also scan the raw bytes for plain ASCII strings outside compressed data
    raw = data.decode("latin-1")
    for label, pattern in (("VIN", VIN), ("URL", URL), ("IP", IP), ("hostname", HOSTNAME)):
        assert not pattern.search(text), label
        assert not pattern.search(raw), label


def test_glass_theme_is_dark_mode_core_variables() -> None:
    themes = yaml.safe_load((EXAMPLES / "themes" / "vehicle_fleet_glass.yaml").read_text(encoding="utf-8"))
    (name, theme), = themes.items()
    assert name == "Vehicle Fleet Glass"
    dark = theme["modes"]["dark"]
    for key in ("ha-card-background", "ha-card-backdrop-filter", "ha-card-border-color", "card-background-color"):
        assert key in dark
    # dialogs and pickers use card-background-color, so it must stay opaque
    assert not dark["card-background-color"].startswith("rgba")


def _maps_template() -> str:
    view = yaml.safe_load((EXAMPLES / "dashboard-glass.yaml").read_text(encoding="utf-8"))

    def walk(node):
        yield node
        for child in node.get("cards", []) or []:
            yield from walk(child)

    for section in view["sections"]:
        for card in walk(section):
            if card.get("title") == "Open in a maps app":
                return card["content"]
    raise AssertionError("map links card not found")


async def test_map_links_are_left_out_without_valid_coordinates(hass: HomeAssistant) -> None:
    """Rendered with Home Assistant's own templates, so `float(none)` behaves as on HAOS.

    Expected: links only when both latitude and longitude are numbers. A missing
    value (None), a non-numeric value ("unavailable") or one missing coordinate
    leaves the links out instead of pointing them at 0, 0.
    """
    from homeassistant.helpers.template import Template

    content = _maps_template()
    assert "float(none)" in content
    tracker = "device_tracker.example_car_location"
    hass.states.async_set("zone.home", "zoning", {"latitude": 40.0, "longitude": -74.0})

    def render(attrs: dict) -> str:
        hass.states.async_set(tracker, "not_home", attrs)
        return Template(content, hass).async_render(parse_result=False)

    valid = render({"latitude": 40.5, "longitude": -74.25})
    assert "Google Maps" in valid and "query=40.5,-74.25" in valid

    for attrs in (
        {},  # missing
        {"latitude": None, "longitude": None},
        {"latitude": "unavailable", "longitude": "unavailable"},  # non-numeric
        {"latitude": 40.5},  # only one coordinate
        {"longitude": -74.25},
    ):
        out = render(attrs)
        assert "Google Maps" not in out, attrs
        assert "Waze" not in out and "Apple Maps" not in out, attrs
        assert "0.0,0.0" not in out and "query=0" not in out, attrs
