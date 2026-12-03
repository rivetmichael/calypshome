"""Regressions found by the Codex review of the shared coordinator."""
import asyncio
import gc
import threading
import time
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.calypshome import api as api_module
from custom_components.calypshome.api import (
    CalypsHomeAPI,
    CalypsHomeError,
    normalize_host,
)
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


@pytest.mark.parametrize(
    "host",
    ["192.0.2.1", "http://192.0.2.1:80/", " HTTP://192.0.2.1/ ", "192.0.2.1:80"],
)
async def test_config_flow_shares_the_host_lock_with_commands(hass, box, host):  # noqa: F811
    await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    box.hold_commands = True
    task = _set_position(hass, ids[0], 40)
    await _until(box.entered.is_set)

    flow = hass.async_create_task(
        validate_input(
            hass, {"host": host, "login": "a@a.aa", "password": "x"}
        )
    )
    await asyncio.sleep(0.2)
    assert not flow.done()  # attend la commande en cours
    box.release.set()
    await task
    assert (await flow)["title"].startswith("Calyps'HOME")
    assert box.max_active == 1


def test_host_is_normalized_for_the_lock_key():
    same = ["192.0.2.1", "http://192.0.2.1:80/", "HTTP://192.0.2.1/", " 192.0.2.1:80 "]
    assert {normalize_host(h) for h in same} == {"192.0.2.1"}
    locks = {CalypsHomeAPI(h, "l", "p")._lock for h in same}
    assert len(locks) == 1
    assert normalize_host("http://Box.Local:8080/") == "box.local:8080"
    assert normalize_host("192.0.2.1:8080") != normalize_host("192.0.2.1")
    assert CalypsHomeAPI("http://192.0.2.1:80/", "l", "p").base_url == "http://192.0.2.1"


def test_host_lock_is_purged_when_unused():
    api = CalypsHomeAPI("192.0.2.77", "l", "p")
    assert "192.0.2.77" in api_module._HOST_LOCKS
    del api
    gc.collect()
    assert "192.0.2.77" not in api_module._HOST_LOCKS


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


async def test_periodic_cycle_during_command_is_skipped(hass, box):  # noqa: F811
    """A cycle falling while a command runs must not read (nor queue a read)."""
    await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    assert box.reads == 1

    box.hold_commands = True
    task = _set_position(hass, ids[0], 60)
    await _until(box.entered.is_set)
    await _tick(hass, SCAN_INTERVAL_SECONDS + 1)  # le cycle périodique tombe ici
    await asyncio.sleep(0.2)
    assert box.reads == 1  # sauté, pas mis en file derrière la commande
    box.release.set()
    await task
    await hass.async_block_till_done()
    assert box.reads == 1  # et pas rattrapé tout de suite

    await _tick(hass, COMMAND_REFRESH_DELAY + 1)  # une seule lecture, après la rafale
    await hass.async_block_till_done()
    assert box.reads == 2
    assert box.max_active == 1


async def test_cancelled_command_arms_refresh_only_after_http_ends(hass, box):  # noqa: F811
    await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    box.hold_commands = True
    task = _set_position(hass, ids[0], 60)
    await _until(box.entered.is_set)

    task.cancel()  # l'appelant part, la requête HTTP continue dans son thread
    await asyncio.gather(task, return_exceptions=True)
    await _tick(hass, COMMAND_REFRESH_DELAY + 1)
    await asyncio.sleep(0.2)
    assert box.reads == 1  # rien n'est armé tant que la requête n'a pas fini

    box.release.set()
    await _until(lambda: box.events[-1] == "command-done")
    await asyncio.sleep(0.1)
    await _tick(hass, COMMAND_REFRESH_DELAY + 1)
    await hass.async_block_till_done()
    assert box.reads == 2  # armé après la fin réelle, une seule lecture
    assert box.max_active == 1


async def test_unload_is_bounded_and_forces_the_close(hass, box):  # noqa: F811
    entry = await _setup(hass)
    coordinator_ref = hass.data[DOMAIN][entry.entry_id]
    api = coordinator_ref.api
    api.session.close = MagicMock(wraps=api.session.close)
    ids = hass.states.async_entity_ids("cover")

    box.hold_commands = True
    task = _set_position(hass, ids[0], 40)
    await _until(box.entered.is_set)

    started = time.monotonic()
    with patch.object(api_module, "CLOSE_LOCK_TIMEOUT", 0.3):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert time.monotonic() - started < 3  # borné, bien en dessous des 10 s de HA
    # True seulement après la fermeture, alors que la requête tourne encore
    api.session.close.assert_called_once()
    assert not box.release.is_set()
    assert entry.state is ConfigEntryState.NOT_LOADED

    # La fin de la requête ne réarme aucun minuteur : plus aucune lecture.
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id) or coordinator_ref
    box.release.set()
    await task
    await hass.async_block_till_done()
    assert coordinator._delayed_refresh is None  # aucun minuteur réarmé
    await _tick(hass, SCAN_INTERVAL_SECONDS + COMMAND_REFRESH_DELAY + 1)
    await hass.async_block_till_done()
    assert box.reads == 1
    api.session.close.assert_called_once()


async def test_unload_returns_even_if_the_executor_is_saturated(hass, box):  # noqa: F811
    """A saturated shared executor must not hold the unload past HA's 10 s."""
    from custom_components.calypshome import coordinator as coordinator_module

    entry = await _setup(hass)
    api = hass.data[DOMAIN][entry.entry_id].api
    api.session.close = MagicMock(wraps=api.session.close)

    gate = threading.Event()
    workers = hass.loop._default_executor._max_workers
    blockers = [hass.async_add_executor_job(gate.wait) for _ in range(workers + 2)]
    try:
        started = time.monotonic()
        with patch.object(coordinator_module, "CLOSE_TOTAL_TIMEOUT", 0.3):
            assert await hass.config_entries.async_unload(entry.entry_id)
        assert time.monotonic() - started < 3
        assert entry.state is ConfigEntryState.NOT_LOADED
        api.session.close.assert_not_called()  # toujours en file, pas bloquant
    finally:
        gate.set()
        await asyncio.gather(*blockers)

    # La fermeture se termine en arrière-plan, sans nouvelle requête vers la box.
    reads = box.reads
    await _until(lambda: api.session.close.called)
    await hass.async_block_till_done()
    api.session.close.assert_called_once()
    assert box.reads == reads


async def test_failed_setup_closes_the_session_once(hass, box):  # noqa: F811
    box.payload = {}
    closes = []
    real_close = CalypsHomeAPI.close

    def counting_close(self):
        closes.append(self)
        return real_close(self)

    with patch.object(CalypsHomeAPI, "close", counting_close):
        entry = await _setup(hass)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert len(closes) == 1


async def test_async_unload_entry_returns_true_only_after_close(hass, box):  # noqa: F811
    """Called directly (no HA on_unload hook): the close happens before True."""
    from custom_components.calypshome import async_unload_entry

    entry = await _setup(hass)
    api = hass.data[DOMAIN][entry.entry_id].api
    api.session.close = MagicMock(wraps=api.session.close)
    assert await async_unload_entry(hass, entry)
    api.session.close.assert_called_once()
    assert DOMAIN not in hass.data or entry.entry_id not in hass.data[DOMAIN]
