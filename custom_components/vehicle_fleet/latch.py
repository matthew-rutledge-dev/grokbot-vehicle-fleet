"""Saved 403 latches for one config entry.

Some endpoints answer 403 when the token lacks a scope (charging history,
energy site live_status, charger_live_status). The coordinators then stop asking
that endpoint until the entry is set up again. This store keeps those latches
across Home Assistant restarts and reloads, so a restart does not spend another
refused call. The latches are cleared when the user signs in again (reauth), when
the token's scopes change, and when the entry is removed.

Only endpoint names and the scope list are saved: no tokens, VINs or URLs.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER, STORAGE_VERSION

LATCH_CHARGING_HISTORY = "charging_history"
LATCH_ENERGY_LIVE_STATUS = "energy_live_status"
LATCH_CHARGER_LIVE_STATUS = "charger_live_status"
KNOWN_LATCHES = frozenset(
    {LATCH_CHARGING_HISTORY, LATCH_ENERGY_LIVE_STATUS, LATCH_CHARGER_LIVE_STATUS}
)


def latch_store_key(entry_id: str) -> str:
    """Storage key of the latch file for one config entry."""
    return f"{DOMAIN}.{entry_id}.latch"


def token_scopes(entry: ConfigEntry) -> list[str] | None:
    """Sorted scopes of the entry's token, or None when they cannot be read.

    Read from the token response's ``scope`` field, else from the access token's
    JWT payload (``scp`` or ``scope``). The token itself is never saved or logged.
    """
    token = entry.data.get("token")
    if not isinstance(token, dict):
        return None
    raw: Any = token.get("scope")
    if raw is None:
        access = token.get("access_token")
        if isinstance(access, str) and access.count(".") == 2:
            try:
                payload = access.split(".")[1]
                payload += "=" * (-len(payload) % 4)
                claims = json.loads(base64.urlsafe_b64decode(payload))
            except (ValueError, TypeError):
                claims = None
            if isinstance(claims, dict):
                raw = claims.get("scp", claims.get("scope"))
    if isinstance(raw, str):
        return sorted(set(raw.split()))
    if isinstance(raw, list) and all(isinstance(s, str) for s in raw):
        return sorted(set(raw))
    return None


class LatchStore:
    """The saved 403 latches of one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize (call ``async_load`` before use)."""
        self._entry = entry
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, latch_store_key(entry.entry_id)
        )
        self._latched: set[str] = set()
        self._scopes: list[str] | None = None

    async def async_load(self) -> None:
        """Load saved latches (no API call). Missing or bad files start unlatched."""
        try:
            stored = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 — a bad file must not fail setup
            LOGGER.warning(
                "Saved 403 latches could not be read (%s); starting without them",
                type(err).__name__,
            )
            return
        if stored is None:
            return
        if not isinstance(stored, dict):
            LOGGER.warning("Saved 403 latches have an unexpected shape; starting without them")
            return
        names = stored.get("latched")
        if not isinstance(names, list):
            if names is not None:
                LOGGER.warning("Saved 403 latches have an unexpected shape; starting without them")
            return
        saved_scopes = stored.get("scopes")
        if not (
            saved_scopes is None
            or (isinstance(saved_scopes, list) and all(isinstance(s, str) for s in saved_scopes))
        ):
            saved_scopes = None
        current = token_scopes(self._entry)
        if saved_scopes is not None and current is not None and sorted(saved_scopes) != current:
            # The token now has different scopes: try the endpoints again.
            LOGGER.info("Token scopes changed; saved 403 latches cleared")
            self._scopes = current
            await self._async_save()
            return
        self._latched = {n for n in names if isinstance(n, str) and n in KNOWN_LATCHES}
        self._scopes = saved_scopes if saved_scopes is not None else current

    def is_latched(self, name: str) -> bool:
        """True when ``name`` was refused with a 403 and has not been cleared."""
        return name in self._latched

    async def async_latch(self, name: str) -> None:
        """Remember a 403 on ``name`` and save it. Already latched: nothing is written."""
        if name in self._latched:
            return
        self._latched.add(name)
        self._scopes = token_scopes(self._entry)
        await self._async_save()

    async def _async_save(self) -> None:
        try:
            await self._store.async_save(
                {"latched": sorted(self._latched), "scopes": self._scopes}
            )
        except Exception as err:  # noqa: BLE001 — saving must not break a poll
            LOGGER.warning("403 latches could not be saved (%s)", type(err).__name__)

    async def async_remove(self) -> None:
        """Delete the saved latches."""
        self._latched.clear()
        await self._store.async_remove()


async def async_clear_latches(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the saved 403 latches of one config entry (reauth, removal)."""
    await Store(hass, STORAGE_VERSION, latch_store_key(entry_id)).async_remove()
