"""Shared data coordinator for Calyps'HOME."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import CalypsHomeAPI, CalypsHomeError
from .const import COMMAND_REFRESH_DELAY, DOMAIN, SCAN_INTERVAL_SECONDS

_LOGGER = logging.getLogger(__name__)


class CalypsHomeCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Read all shutters with ONE request per cycle, shared by every entity.

    `data` maps the full device id to the shutter object returned by the box.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, api: CalypsHomeAPI
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.api = api
        self._delayed_refresh: CALLBACK_TYPE | None = None
        self._commands_in_flight = 0

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch every shutter in a single request."""
        try:
            objects = await self.hass.async_add_executor_job(self.api.get_objects)
        except CalypsHomeError as err:
            # Journalisé une seule fois par le coordinateur (pas par entité).
            raise UpdateFailed(str(err)) from err

        # Réponse vide, null ou mal formée : échec (relance gérée par le
        # coordinateur, ConfigEntryNotReady au démarrage), jamais « 0 volet ».
        items = objects.get("objects") if isinstance(objects, dict) else None
        if not isinstance(items, list):
            raise UpdateFailed("Unexpected answer from Calyps'HOME (no objects list)")

        return {
            obj["id"]: obj
            for obj in items
            if isinstance(obj, dict)
            and obj.get("type") == "Rolling_Shutter"
            and isinstance(obj.get("id"), str)
            and obj["id"]
        }

    def command_started(self) -> None:
        """Mark a command as running: no refresh may fire until the burst is over."""
        self._commands_in_flight += 1
        self._cancel_delayed_refresh()

    def command_finished(self) -> None:
        """Arm ONE refresh once the last command in flight has finished."""
        self._commands_in_flight = max(0, self._commands_in_flight - 1)
        if self._commands_in_flight == 0:
            self.schedule_command_refresh()

    def _cancel_delayed_refresh(self) -> None:
        if self._delayed_refresh is not None:
            self._delayed_refresh()
            self._delayed_refresh = None

    def schedule_command_refresh(self) -> None:
        """Schedule ONE refresh after a command (re-arming replaces the pending one)."""
        self._cancel_delayed_refresh()

        async def _refresh(_now: Any) -> None:
            self._delayed_refresh = None
            await self.async_request_refresh()

        self._delayed_refresh = async_call_later(
            self.hass, COMMAND_REFRESH_DELAY, _refresh
        )

    async def async_shutdown(self) -> None:
        """Cancel the pending delayed refresh and stop the coordinator."""
        self._cancel_delayed_refresh()
        await super().async_shutdown()
        # Attend la requête en cours (verrou par hôte) puis ferme la session :
        # un rechargement ne peut pas chevaucher une requête de l'ancienne entrée.
        await self.hass.async_add_executor_job(self.api.close)
