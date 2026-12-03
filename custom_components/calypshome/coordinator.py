"""Shared data coordinator for Calyps'HOME."""
from __future__ import annotations

import asyncio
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

# Budget TOTAL (côté asyncio) de la fermeture pendant le déchargement, attente du
# verrou et file de l'exécuteur partagé comprises. Reste sous le délai de 10 s de HA.
CLOSE_TOTAL_TIMEOUT = 8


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
        self._stopping = False
        self._shutdown_task: asyncio.Future | None = None

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch every shutter in a single request."""
        if self._commands_in_flight and self.data is not None:
            # Un cycle qui tombe pendant une commande est sauté (pas de lecture
            # en plus) : command_finished() arme la lecture qui suit la rafale.
            _LOGGER.debug("Command in flight: periodic read skipped")
            return self.data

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
        """Arm ONE refresh once the last command has REALLY finished (HTTP done)."""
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
        if self._stopping:
            return  # déchargement en cours : jamais de réarmement

        async def _refresh(_now: Any) -> None:
            self._delayed_refresh = None
            await self.async_request_refresh()

        self._delayed_refresh = async_call_later(
            self.hass, COMMAND_REFRESH_DELAY, _refresh
        )

    async def async_shutdown(self) -> None:
        """Stop for good: cancel the timer, wait (bounded) for the request, close.

        Idempotent and safe to call several times (unload, then HA's own
        on_unload hook, or setup failure): the work is done once and every
        caller returns only after it is finished.
        """
        self._stopping = True
        self._cancel_delayed_refresh()
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.ensure_future(self._async_stop())
        await asyncio.shield(self._shutdown_task)

    async def _async_stop(self) -> None:
        await super().async_shutdown()
        self._cancel_delayed_refresh()
        # Attend la requête en cours (au plus CLOSE_LOCK_TIMEOUT, puis ferme de
        # force) : un rechargement ne chevauche pas une requête de l'ancienne entrée.
        # Toute l'attente est bornée côté asyncio : si l'exécuteur partagé est saturé,
        # close() peut rester en file. On rend alors la main ; la fermeture se
        # termine en arrière-plan (elle ne fait aucune requête vers la box).
        close_job = self.hass.async_add_executor_job(self.api.close)
        close_job.add_done_callback(self._log_close_result)
        try:
            await asyncio.wait_for(asyncio.shield(close_job), CLOSE_TOTAL_TIMEOUT)
        except asyncio.TimeoutError:
            _LOGGER.debug(
                "Session close not finished after %ss: continuing in background",
                CLOSE_TOTAL_TIMEOUT,
            )

    @staticmethod
    def _log_close_result(job: asyncio.Future) -> None:
        """Consume the outcome of a close that may finish after the unload."""
        if not job.cancelled() and job.exception() is not None:
            _LOGGER.debug("Session close failed: %s", job.exception())
