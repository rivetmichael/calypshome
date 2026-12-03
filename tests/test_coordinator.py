"""The box must see ONE read request per cycle, whatever the number of covers."""
import threading
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.calypshome.const import (
    COMMAND_REFRESH_DELAY,
    DOMAIN,
    SCAN_INTERVAL_SECONDS,
)

N_COVERS = 15


def _objects(level=50):
    return {
        "objects": [
            {
                "id": f"atm_io_ezsp::{i}",
                "name": f"Volet {i}",
                "type": "Rolling_Shutter",
                "status": [{"name": "level", "value": str(level)}],
            }
            for i in range(N_COVERS)
        ]
        + [{"id": "other", "name": "Autre", "type": "Light", "status": []}]
    }


class FakeBox:
    """Stands in for requests.Session.post and records every call."""

    def __init__(self):
        self.reads = 0
        self.commands = []
        self.down = False
        self.level = 50
        self.payload = None  # remplace la réponse de getObjects si défini
        # Une box qui n'accepte qu'une requête à la fois : on mesure la concurrence.
        self.active = 0
        self.max_active = 0
        self._guard = threading.Lock()
        # Commandes bloquantes : `entered` signale l'entrée, `release` la sortie.
        self.hold_commands = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.events = []

    def post(self, url, **kwargs):
        with self._guard:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.down:
                raise requests.exceptions.ConnectionError("box down")
            resp = MagicMock(status_code=200)
            if "a=getObjects" in url:
                self.reads += 1
                self.events.append("read")
                resp.json.return_value = (
                    self.payload if self.payload is not None else _objects(self.level)
                )
            else:
                self.commands.append(kwargs["data"])
                self.events.append("command")
                if self.hold_commands:
                    self.entered.set()
                    assert self.release.wait(10), "test never released the command"
                self.events.append("command-done")
            return resp
        finally:
            with self._guard:
                self.active -= 1


@pytest.fixture
def box():
    fake = FakeBox()
    with patch("requests.Session.post", side_effect=fake.post):
        yield fake


async def _setup(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data={"host": "192.0.2.1", "login": "a@a.aa", "password": "x"},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_one_read_per_cycle(hass, box):
    entry = await _setup(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert len(hass.states.async_entity_ids("cover")) == N_COVERS
    assert box.reads == 1  # démarrage : 1 lecture pour les 15 entités

    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=SCAN_INTERVAL_SECONDS + 1)
    )
    await hass.async_block_till_done()
    assert box.reads == 2  # un cycle : 1 lecture


async def test_failure_makes_entities_unavailable_once(hass, box, caplog):
    await _setup(hass)
    box.down = True
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=SCAN_INTERVAL_SECONDS + 1)
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    states = [hass.states.get(e) for e in hass.states.async_entity_ids("cover")]
    assert {s.state for s in states} == {"unavailable"}
    errors = [r for r in caplog.records if "box down" in r.getMessage()]
    assert len(errors) == 1


async def test_command_triggers_single_refresh(hass, box):
    await _setup(hass)
    ids = hass.states.async_entity_ids("cover")
    box.level = 80
    for entity_id in ids[:3]:
        await hass.services.async_call(
            "cover", "set_cover_position",
            {"entity_id": entity_id, "position": 80}, blocking=True,
        )
    assert len(box.commands) == 3
    assert box.reads == 1  # pas de lecture immédiate

    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=COMMAND_REFRESH_DELAY + 1)
    )
    await hass.async_block_till_done()
    assert box.reads == 2  # une seule lecture pour 3 commandes
    state = hass.states.get(ids[0])
    assert state.attributes["current_position"] == 80


async def test_unload_and_reload(hass, box):
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(hass.states.async_entity_ids("cover")) == N_COVERS
