"""Regressions found by the Codex review of the shared coordinator."""
import asyncio
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.calypshome.api import CalypsHomeAPI, CalypsHomeError
from custom_components.calypshome.config_flow import validate_input
from custom_components.calypshome.const import (
    COMMAND_REFRESH_DELAY,
    DOMAIN,
    SCAN_INTERVAL_SECONDS,
)

from .test_coordinator import N_COVERS, _setup, box  # noqa: F401

BAD_PAYLOADS = [{}, {"objects": None}, {"objects": "x"}, [], "garbage", {"foo": []}]


async def _until(predicate, timeout=5):
    """Wait (really) for a thread-side condition, letting the loop run."""
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def _tick(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    for _ in range(5):
        await asyncio.sleep(0)


def _set_position(hass, entity_id, position):
    return hass.async_create_task(
        hass.services.async_call(
            "cover", "set_cover_position",
            {"entity_id": entity_id, "position": position}, blocking=True,
        )
    )


async def test_slow_command_does_not_trigger_extra_reads(hass, box):  # noqa: F811
    """A refresh armed by command A must not fire while command B is running."""
    await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    assert box.reads == 1

    await _set_position(hass, ids[0], 60)  # A: rapide, arme le rafraîchissement

    box.hold_commands = True
    task_b = _set_position(hass, ids[1], 60)  # B: lente
    await _until(box.entered.is_set)
    await _tick(hass, COMMAND_REFRESH_DELAY + 1)  # le délai de A expire pendant B
    box.release.set()
    await task_b
    await hass.async_block_till_done()
    assert box.reads == 1  # aucune lecture pendant ni entre les commandes

    await _tick(hass, 2 * COMMAND_REFRESH_DELAY + 2)
    await hass.async_block_till_done()
    assert box.reads == 2  # une seule lecture pour toute la rafale
    assert box.max_active == 1


async def test_reads_never_overlap(hass, box):  # noqa: F811
    await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    for entity_id in ids[:3]:
        await _set_position(hass, entity_id, 70)
    await _tick(hass, SCAN_INTERVAL_SECONDS + COMMAND_REFRESH_DELAY + 1)
    await hass.async_block_till_done()
    assert box.max_active == 1


async def test_config_flow_shares_the_host_lock_with_commands(hass, box):  # noqa: F811
    await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    box.hold_commands = True
    task = _set_position(hass, ids[0], 40)
    await _until(box.entered.is_set)

    flow = hass.async_create_task(
        validate_input(
            hass, {"host": "192.0.2.1", "login": "a@a.aa", "password": "x"}
        )
    )
    await asyncio.sleep(0.2)
    assert not flow.done()  # attend la commande en cours
    box.release.set()
    await task
    assert (await flow)["title"].startswith("Calyps'HOME")
    assert box.max_active == 1


def test_lock_is_shared_per_host_only():
    a, b = CalypsHomeAPI("192.0.2.9", "l", "p"), CalypsHomeAPI(" 192.0.2.9", "l", "q")
    other = CalypsHomeAPI("192.0.2.10", "l", "p")
    assert a._lock is b._lock
    assert a._lock is not other._lock


async def test_unload_closes_session_and_waits_for_request(hass, box):  # noqa: F811
    entry = await _setup(hass)
    api = hass.data[DOMAIN][entry.entry_id].api
    api.session.close = MagicMock(wraps=api.session.close)
    ids = hass.states.async_entity_ids("cover")

    box.hold_commands = True
    task = _set_position(hass, ids[0], 40)
    await _until(box.entered.is_set)

    unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
    await asyncio.sleep(0.2)
    assert not unload.done()  # attend la requête en cours
    api.session.close.assert_not_called()

    box.release.set()
    await task
    assert await unload
    api.session.close.assert_called_once()
    assert box.events[-1] == "command-done"
    assert entry.state is ConfigEntryState.NOT_LOADED
    with pytest.raises(CalypsHomeError):
        api.get_objects()
    assert api.open_shutter("x") is False


async def test_unload_cancels_pending_refresh(hass, box):  # noqa: F811
    entry = await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    await _set_position(hass, ids[0], 40)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _tick(hass, SCAN_INTERVAL_SECONDS + COMMAND_REFRESH_DELAY + 1)
    await hass.async_block_till_done()
    assert box.reads == 1


@pytest.mark.parametrize("payload", BAD_PAYLOADS)
async def test_bad_payload_at_setup_is_not_ready(hass, box, payload):  # noqa: F811
    box.payload = payload
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert hass.states.async_entity_ids("cover") == []


@pytest.mark.parametrize("payload", BAD_PAYLOADS)
async def test_bad_payload_at_runtime_is_one_failure(hass, box, caplog, payload):  # noqa: F811
    await _setup(hass)
    box.payload = payload
    caplog.clear()
    await _tick(hass, SCAN_INTERVAL_SECONDS + 1)
    await hass.async_block_till_done(wait_background_tasks=True)

    states = [hass.states.get(e) for e in hass.states.async_entity_ids("cover")]
    assert len(states) == N_COVERS
    assert {s.state for s in states} == {"unavailable"}
    errors = [r for r in caplog.records if "Unexpected answer" in r.getMessage()]
    assert len(errors) == 1
    assert not [r for r in caplog.records if r.exc_info and r.levelname == "ERROR"
                and "Unexpected" not in r.getMessage()]


async def test_empty_shutter_list_is_valid(hass, box):  # noqa: F811
    box.payload = {"objects": []}
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.async_entity_ids("cover") == []
