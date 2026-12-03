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

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch every shutter in a single request."""
        try:
            objects = await self.hass.async_add_executor_job(self.api.get_objects)
        except CalypsHomeError as err:
            # Journalisé une seule fois par le coordinateur (pas par entité).
            raise UpdateFailed(str(err)) from err

        if not isinstance(objects, dict):
            raise UpdateFailed("Unexpected answer from Calyps'HOME")

        return {
            obj["id"]: obj
            for obj in objects.get("objects", [])
            if obj.get("type") == "Rolling_Shutter" and obj.get("id")
        }

    def schedule_command_refresh(self) -> None:
        """Schedule ONE refresh after a command (re-arming replaces the pending one)."""
        if self._delayed_refresh is not None:
            self._delayed_refresh()

        async def _refresh(_now: Any) -> None:
            self._delayed_refresh = None
            await self.async_request_refresh()

        self._delayed_refresh = async_call_later(
            self.hass, COMMAND_REFRESH_DELAY, _refresh
        )

    async def async_shutdown(self) -> None:
        """Cancel the pending delayed refresh and stop the coordinator."""
        if self._delayed_refresh is not None:
            self._delayed_refresh()
            self._delayed_refresh = None
        await super().async_shutdown()
