"""The shipped example dashboard and theme stay valid and generic."""

from __future__ import annotations

import re

import pytest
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


def _png_chunks(data: bytes) -> tuple[list[tuple[bytes, bytes]], bytes]:
    """The PNG chunks, and any bytes that follow the IEND chunk."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, i = [], 8
    while i + 8 <= len(data):
        length = int.from_bytes(data[i : i + 4], "big")
        kind = data[i + 4 : i + 8]
        chunks.append((kind, data[i + 8 : i + 8 + length]))
        i += 12 + length
        if kind == b"IEND":
            break
    return chunks, data[i:]


def _png_text_and_metadata(data: bytes) -> str:
    """Text of the PNG text chunks (tEXt, zTXt, iTXt; compressed ones decompressed) and the bytes after IEND."""
    import zlib

    chunks, trailing = _png_chunks(data)
    parts = []
    for kind, body in chunks:
        if kind == b"tEXt":
            parts.append(body)
        elif kind == b"zTXt":
            parts.append(zlib.decompress(body.split(b"\x00", 1)[1][1:]))
        elif kind == b"iTXt":
            _keyword, rest = body.split(b"\x00", 1)
            compressed = rest[0] == 1
            rest = rest[2:]  # compression flag and method
            _language, rest = rest.split(b"\x00", 1)
            _translated, text = rest.split(b"\x00", 1)
            parts.append(zlib.decompress(text) if compressed else text)
        elif kind == b"eXIf":
            parts.append(body)
    parts.append(trailing)
    return "\n".join(p.decode("utf-8", "replace") for p in parts)


def _parse_gate_terms(raw: str) -> list[str]:
    """Split a term list on commas and newlines, strip whitespace, drop empty entries."""
    import re

    return [t.strip() for t in re.split(r"[,\r\n]", raw) if t.strip()]


def _gate_terms() -> list[str]:
    """Optional private terms from the PUBLIC_GATE_TERMS env var.

    Terms are separated by commas or newlines. The list is deliberately not
    stored in the repository. When the variable is unset or empty the term check
    is skipped.
    """
    import os

    return _parse_gate_terms(os.environ.get("PUBLIC_GATE_TERMS", ""))


def _found_terms(text: str, terms: list[str]) -> list[int]:
    """Indexes (not values) of the terms that occur in ``text``, case-insensitive."""
    lowered = text.lower()
    return [i for i, term in enumerate(terms) if term.lower() in lowered]


def test_glass_preview_png_has_no_private_text() -> None:
    data = (EXAMPLES / "dashboard-glass-preview.png").read_bytes()
    text = _png_text_and_metadata(data)
    # also scan the raw bytes for plain ASCII strings outside compressed data
    raw = data.decode("latin-1")
    for label, pattern in (("VIN", VIN), ("URL", URL), ("IP", IP), ("hostname", HOSTNAME)):
        assert not pattern.search(text), label
        assert not pattern.search(raw), label


def test_glass_preview_png_has_no_gate_terms() -> None:
    terms = _gate_terms()
    if not terms:
        pytest.skip(
            "PUBLIC_GATE_TERMS is not set: the optional brand/host/personal-term check "
            "is skipped (the term list is not stored in the repository)"
        )
    data = (EXAMPLES / "dashboard-glass-preview.png").read_bytes()
    hits = set(_found_terms(_png_text_and_metadata(data), terms))
    hits |= set(_found_terms(data.decode("latin-1"), terms))
    assert not hits, f"preview PNG contains {len(hits)} configured gate term(s)"


def _chunk(kind: bytes, body: bytes) -> bytes:
    import zlib

    return len(body).to_bytes(4, "big") + kind + body + zlib.crc32(kind + body).to_bytes(4, "big")


def _png_with(extra: bytes = b"", trailing: bytes = b"") -> bytes:
    """The shipped preview with one extra chunk before IEND and/or bytes after it."""
    data = (EXAMPLES / "dashboard-glass-preview.png").read_bytes()
    chunks, tail = _png_chunks(data)
    assert not tail
    out = data[:8]
    for kind, body in chunks:
        if kind == b"IEND":
            out += extra
        out += _chunk(kind, body)
    return out + trailing


def test_png_gate_catches_planted_terms_in_every_place() -> None:
    import zlib

    terms = ["example-brand", "host.example.com"]
    planted = "made by example-brand at host.example.com"
    variants = {
        "tEXt": _png_with(_chunk(b"tEXt", b"Comment\x00" + planted.encode())),
        "zTXt": _png_with(_chunk(b"zTXt", b"Comment\x00\x00" + zlib.compress(planted.encode()))),
        "iTXt": _png_with(
            _chunk(b"iTXt", b"Comment\x00\x00\x00\x00\x00" + planted.encode())
        ),
        "iTXt compressed": _png_with(
            _chunk(b"iTXt", b"Comment\x00\x01\x00\x00\x00" + zlib.compress(planted.encode()))
        ),
        "trailing": _png_with(trailing=planted.encode()),
    }
    for where, data in variants.items():
        text = _png_text_and_metadata(data)
        assert _found_terms(text, terms) == [0, 1], where
    clean = _png_text_and_metadata((EXAMPLES / "dashboard-glass-preview.png").read_bytes())
    assert _found_terms(clean, terms) == []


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


# Parser tests: use dummy values only. Their == asserts would print the parsed
# list on failure, so they must never read the real PUBLIC_GATE_TERMS value.
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ("   ", []),
        (",,\n , \n", []),
        ("example-brand,host.example.com", ["example-brand", "host.example.com"]),
        (" example-brand , host.example.com ,", ["example-brand", "host.example.com"]),
        ("example-brand\nhost.example.com\n", ["example-brand", "host.example.com"]),
        ("example-brand\r\nhost.example.com", ["example-brand", "host.example.com"]),
        (
            "example-brand,\n host.example.com \n,dummy-term,,",
            ["example-brand", "host.example.com", "dummy-term"],
        ),
    ],
)
def test_gate_terms_split_on_commas_and_newlines(raw: str, expected: list[str]) -> None:
    assert _parse_gate_terms(raw) == expected


@pytest.mark.parametrize("raw", [None, "", " \n , "])
def test_gate_terms_unset_or_empty_means_no_terms(monkeypatch: pytest.MonkeyPatch, raw: str | None) -> None:
    if raw is None:
        monkeypatch.delenv("PUBLIC_GATE_TERMS", raising=False)
    else:
        monkeypatch.setenv("PUBLIC_GATE_TERMS", raw)
    assert _gate_terms() == []


def test_gate_terms_read_mixed_separators_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_GATE_TERMS", "example-brand\n host.example.com ,dummy-term")
    assert _gate_terms() == ["example-brand", "host.example.com", "dummy-term"]


CHARGER = EXAMPLES / "dashboard-charger.yaml"


def _charger_view() -> dict:
    return yaml.safe_load(CHARGER.read_text(encoding="utf-8"))


def _charger_cards() -> list[dict]:
    return [card for section in _charger_view()["sections"] for card in _cards(section)]


def test_charger_dashboard_parses_and_uses_placeholders() -> None:
    text = CHARGER.read_text(encoding="utf-8")
    view = yaml.safe_load(text)
    assert view["type"] == "sections"
    assert view["max_columns"] == 1
    assert len(view["sections"]) == 3
    for entity in ENTITY.findall(text):
        if entity in NOT_ENTITIES:
            continue
        name = entity.split(".", 1)[1]
        assert name.startswith(ALLOWED_PREFIXES), entity


def test_charger_dashboard_is_read_only_core_cards() -> None:
    types = {card.get("type") for card in _charger_cards()}
    assert types <= {"grid", "heading", "tile", "history-graph", "statistics-graph", "logbook", "entities"}
    for card in _charger_cards():
        entity = card.get("entity", "")
        assert not entity.startswith(("lock.", "switch.", "button.", "cover.", "climate.", "number.", "select.")), entity


def test_charger_dashboard_order_top_to_bottom() -> None:
    view = _charger_view()
    headings = [section["cards"][0]["heading"] for section in view["sections"]]
    assert headings == ["Live status", "Charging history", "Electrical & fault diagnostics"]

    def entities(section: dict) -> set[str]:
        found = set()
        for card in _cards(section):
            if "entity" in card:
                found.add(card["entity"])
            for item in card.get("entities", []) or []:
                found.add(item if isinstance(item, str) else item["entity"])
        return found

    live, history, diagnostics = (entities(s) for s in view["sections"])
    assert {
        "sensor.example_wall_connector_charger_status",
        "sensor.example_wall_connector_connected_vehicle",
        "sensor.example_wall_connector_power",
        "sensor.example_wall_connector_session_energy",
        "sensor.example_wall_connector_last_session_energy",
    } <= live
    history_types = [card.get("type") for card in view["sections"][1]["cards"]]
    assert history_types.index("history-graph") < history_types.index("statistics-graph") < history_types.index("logbook")
    graph = next(c for c in view["sections"][1]["cards"] if c.get("type") == "history-graph")
    assert graph["hours_to_show"] == 72
    logbook = next(c for c in view["sections"][1]["cards"] if c.get("type") == "logbook")
    assert logbook["entities"] == ["sensor.example_wall_connector_connected_vehicle"]
    assert {
        "sensor.tesla_wall_connector_phase_a_voltage",
        "sensor.tesla_wall_connector_phase_a_current",
        "sensor.tesla_wall_connector_phase_b_voltage",
        "sensor.tesla_wall_connector_phase_b_current",
        "sensor.tesla_wall_connector_grid_voltage",
        "sensor.tesla_wall_connector_grid_frequency",
        "sensor.tesla_wall_connector_mcu_temperature",
        "sensor.tesla_wall_connector_pcb_temperature",
        "sensor.example_wall_connector_fault_state",
        "sensor.example_wall_connector_charger_status",
        "binary_sensor.example_wall_connector_fault",
        "sensor.example_wall_connector_last_session_vehicle",
    } <= diagnostics
    assert "sensor.example_wall_connector_session_energy" in history


def test_charger_dashboard_has_no_private_text() -> None:
    text = CHARGER.read_text(encoding="utf-8")
    assert not VIN.search(text)
    assert "'vin'" not in text and '"vin"' not in text
    for label, pattern in (("URL", URL), ("IP", IP), ("hostname", HOSTNAME)):
        assert not pattern.search(text), label
    terms = _gate_terms()
    if terms:
        assert not _found_terms(text, terms), "charger dashboard contains a configured gate term"
