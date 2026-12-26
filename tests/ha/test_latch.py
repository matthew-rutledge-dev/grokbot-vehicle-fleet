"""Saved 403 latches across restarts and reloads. Placeholder identifiers only; no real calls."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_entry_oauth2_flow
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.vehicle_fleet.latch import (
    LATCH_CHARGER_LIVE_STATUS,
    LATCH_CHARGING_HISTORY,
    LATCH_ENERGY_LIVE_STATUS,
    LatchStore,
    latch_store_key,
)

from .conftest import VIN, calls_to, make_entry, mock_fleet, setup_entry
from .test_charger_status import CHARGER
from .test_config_flow import REDIRECT, TOKEN_URL, _jwt
from .test_wall_connector import LIVE_URL, live_payload, mock_energy

HISTORY = "/dx/charging/history"


def latch_key(entry) -> str:
    return latch_store_key(entry.entry_id)


def saved(hass_storage: dict, entry) -> Any:
    item = hass_storage.get(latch_key(entry))
    return None if item is None else item["data"]


def plant(hass_storage: dict, entry, data: Any) -> None:
    hass_storage[latch_key(entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": latch_key(entry),
        "data": data,
    }


async def reload(hass: HomeAssistant, entry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


# Charging history ----------------------------------------------------------


async def test_history_403_is_saved_and_kept_across_a_reload(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """A 403 on charging history is saved, and a reload does not ask again."""
    mock_fleet(aioclient_mock, "asleep", history_status=403)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert len(calls_to(aioclient_mock, HISTORY)) == 1
    assert saved(hass_storage, entry)["latched"] == [LATCH_CHARGING_HISTORY]
    blob = json.dumps(saved(hass_storage, entry))
    assert "example-access-token" not in blob and "example-refresh-token" not in blob
    assert VIN not in blob

    mock_fleet(aioclient_mock, "asleep", history_status=403)
    await reload(hass, entry)
    assert calls_to(aioclient_mock, HISTORY) == []
    assert entry.runtime_data.vehicles[0].history.disabled is True


async def test_history_saved_latch_is_restored_on_setup(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """A latch saved before a restart: setup makes no charging history call."""
    mock_fleet(aioclient_mock, "asleep", history_status=403)
    entry = make_entry()
    plant(hass_storage, entry, {"latched": [LATCH_CHARGING_HISTORY], "scopes": None})
    await setup_entry(hass, entry)
    assert calls_to(aioclient_mock, HISTORY) == []
    assert entry.runtime_data.vehicles[0].history.disabled is True


async def test_history_latch_is_written_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Latching an endpoint that is already latched does not write again."""
    entry = make_entry()
    entry.add_to_hass(hass)
    store = LatchStore(hass, entry)
    await store.async_load()
    writes = 0
    original = store._store.async_save

    async def counting(data):
        nonlocal writes
        writes += 1
        await original(data)

    store._store.async_save = counting
    await store.async_latch(LATCH_CHARGING_HISTORY)
    await store.async_latch(LATCH_CHARGING_HISTORY)
    assert writes == 1
    assert store.is_latched(LATCH_CHARGING_HISTORY)


# Energy --------------------------------------------------------------------


async def test_live_status_403_is_saved_and_kept_across_a_reload(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """A 403 on energy live_status is saved, and a reload does not ask again."""
    mock_energy(aioclient_mock, live_status=403)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert len(calls_to(aioclient_mock, f"/{LIVE_URL.rsplit('/', 1)[-1]}")) == 1
    assert saved(hass_storage, entry)["latched"] == [LATCH_ENERGY_LIVE_STATUS]

    mock_energy(aioclient_mock, live_status=403)
    await reload(hass, entry)
    assert calls_to(aioclient_mock, "/live_status") == []
    assert entry.runtime_data.energy_sites[0].coordinator.missing_scope is True


async def test_charger_403_is_saved_and_kept_across_a_reload(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """A 403 on charger_live_status is saved, and a reload does not ask again."""
    live = live_payload(state=1, vin=VIN, power=7200)
    mock_energy(aioclient_mock, live=live, charger_status=403)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert len(calls_to(aioclient_mock, CHARGER)) == 1
    assert saved(hass_storage, entry)["latched"] == [LATCH_CHARGER_LIVE_STATUS]

    mock_energy(aioclient_mock, live=live, charger_status=403)
    await reload(hass, entry)
    assert calls_to(aioclient_mock, CHARGER) == []
    # live_status itself is still read.
    assert len(calls_to(aioclient_mock, "/live_status")) == 1
    assert entry.runtime_data.energy_sites[0].coordinator._charger_scope_missing is True


# Clearing ------------------------------------------------------------------


@pytest.mark.usefixtures("current_request_with_host", "credential")
async def test_reauth_clears_the_saved_latch(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Signing in again deletes the saved latch, so the endpoint is tried again."""
    mock_fleet(aioclient_mock, "asleep", history_status=403)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert saved(hass_storage, entry)["latched"] == [LATCH_CHARGING_HISTORY]

    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    state = config_entry_oauth2_flow._encode_jwt(
        hass, {"flow_id": result["flow_id"], "redirect_uri": REDIRECT}
    )
    client = await hass_client_no_auth()
    await client.get(f"/auth/external/callback?code=abcd&state={state}")
    # mock_fleet clears earlier mocks, so the token answer is registered after it.
    mock_fleet(aioclient_mock, "asleep", history=[])
    aioclient_mock.post(
        TOKEN_URL,
        json={
            "refresh_token": "example-refresh-token-2",
            "access_token": _jwt(hass),
            "type": "Bearer",
            "expires_in": 3600,
        },
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert saved(hass_storage, entry) is None
    # The 403 attempt was under 15 minutes ago, so the next read waits for the
    # 15-minute gap; after it the endpoint is asked again.
    assert calls_to(aioclient_mock, HISTORY) == []
    freezer.tick(timedelta(minutes=16))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await entry.runtime_data.vehicles[0].history.async_refresh()
    await hass.async_block_till_done()
    assert len(calls_to(aioclient_mock, HISTORY)) == 1
    assert entry.runtime_data.vehicles[0].history.disabled is False


async def test_scope_change_clears_the_saved_latch(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """A token whose scopes differ from the ones saved with the latch is tried again."""
    mock_fleet(aioclient_mock, "asleep", history=[])
    entry = make_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "token": {**entry.data["token"], "scope": "a b c"}}
    )
    plant(hass_storage, entry, {"latched": [LATCH_CHARGING_HISTORY], "scopes": ["a", "b"]})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls_to(aioclient_mock, HISTORY)) == 1
    assert saved(hass_storage, entry)["latched"] == []


async def test_same_scopes_keep_the_saved_latch(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """Unchanged scopes keep the latch."""
    mock_fleet(aioclient_mock, "asleep", history=[])
    entry = make_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "token": {**entry.data["token"], "scope": "b a"}}
    )
    plant(hass_storage, entry, {"latched": [LATCH_CHARGING_HISTORY], "scopes": ["a", "b"]})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert calls_to(aioclient_mock, HISTORY) == []


async def test_removing_the_entry_deletes_the_saved_latch(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage: dict
) -> None:
    """Removing the config entry removes its latch file."""
    mock_fleet(aioclient_mock, "asleep", history_status=403)
    entry = make_entry()
    await setup_entry(hass, entry)
    assert latch_key(entry) in hass_storage
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert latch_key(entry) not in hass_storage


# Bad storage ---------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        ["charging_history"],
        {"latched": "charging_history"},
        {"latched": [1, None, "unknown_endpoint"]},
        {"latched": [], "scopes": 5},
    ],
)
async def test_bad_saved_latch_starts_unlatched(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict,
    caplog,
    data: Any,
) -> None:
    """A saved latch with an unexpected shape is ignored: setup works and reads once."""
    mock_fleet(aioclient_mock, "asleep", history=[])
    entry = make_entry()
    plant(hass_storage, entry, data)
    await setup_entry(hass, entry)
    assert entry.state.recoverable is False or entry.state.name == "LOADED"
    assert len(calls_to(aioclient_mock, HISTORY)) == 1
    assert VIN not in caplog.text


async def test_unreadable_latch_file_starts_unlatched(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog
) -> None:
    """A read error on the latch file does not fail setup and starts unlatched."""
    from unittest.mock import patch

    from homeassistant.helpers.storage import Store

    mock_fleet(aioclient_mock, "asleep", history=[])
    entry = make_entry()
    original = Store.async_load

    async def maybe_boom(self):
        if self.key.endswith(".latch"):
            raise OSError("unreadable")
        return await original(self)

    with patch("homeassistant.helpers.storage.Store.async_load", maybe_boom):
        await setup_entry(hass, entry)
    assert len(calls_to(aioclient_mock, HISTORY)) == 1
    assert "Saved 403 latches could not be read (OSError)" in caplog.text
    assert VIN not in caplog.text
