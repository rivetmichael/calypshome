"""Support for Calyps'HOME covers."""
import asyncio
import logging
from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    ATTR_TILT_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import CalypsHomeCoordinator

_LOGGER = logging.getLogger(__name__)

# Les entités ne lisent rien elles-mêmes (état = coordinateur partagé) ;
# les commandes sont en plus traitées une par une.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Calyps'HOME covers from a config entry."""
    coordinator: CalypsHomeCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Données déjà lues par la première lecture du coordinateur (aucune requête ici).
    entities = [
        CalypsHomeCover(coordinator, device_id, shutter.get("name"), shutter)
        for device_id, shutter in coordinator.data.items()
        if shutter.get("name")
    ]

    if entities:
        async_add_entities(entities)
        _LOGGER.info("Added %d Calyps'HOME covers", len(entities))


class CalypsHomeCover(CoordinatorEntity[CalypsHomeCoordinator], CoverEntity):
    """Representation of a Calyps'HOME cover."""

    def __init__(self, coordinator, device_id, name, device_data):
        """Initialize the cover."""
        super().__init__(coordinator)
        self._api = coordinator.api
        self._device_id = device_id
        self._attr_name = name
        self._attr_unique_id = device_id
        self._device_data = device_data
        self._attr_device_class = CoverDeviceClass.SHUTTER

        # Features supported
        self._attr_supported_features = (
            CoverEntityFeature.OPEN
            | CoverEntityFeature.CLOSE
            | CoverEntityFeature.STOP
            | CoverEntityFeature.SET_POSITION
        )

        # Check if tilt is supported (BSO)
        if device_data.get("hasTilt", False):
            self._attr_supported_features |= CoverEntityFeature.SET_TILT_POSITION

        self._attr_is_closed = None
        self._attr_current_cover_position = None
        self._attr_current_cover_tilt_position = None
        self._attr_is_opening = False
        self._attr_is_closing = False

        self._apply_shutter(device_data)

    @property
    def device_info(self):
        """Return device information."""
        return {
            "identifiers": {(DOMAIN, self._device_id)},
            "name": self._attr_name,
            "manufacturer": "Calyps'HOME",
            "model": "Rolling Shutter",
        }

    @property
    def available(self) -> bool:
        """Unavailable when the last shared read failed or the shutter vanished."""
        return super().available and self._device_id in self.coordinator.data

    @property
    def current_cover_position(self):
        """Return current position of cover (0-100)."""
        return self._attr_current_cover_position

    @property
    def current_cover_tilt_position(self):
        """Return current tilt position of cover (0-100)."""
        return self._attr_current_cover_tilt_position

    @property
    def is_opening(self):
        """Return if the cover is opening."""
        return self._attr_is_opening

    @property
    def is_closing(self):
        """Return if the cover is closing."""
        return self._attr_is_closing

    @property
    def is_closed(self):
        """Return if the cover is closed."""
        if self._attr_current_cover_position is not None:
            return self._attr_current_cover_position == 0
        return self._attr_is_closed

    def _apply_shutter(self, shutter: dict[str, Any]) -> None:
        """Update the entity state from one shutter object of the box."""
        self._device_data = shutter

        # L'API retourne les données dans une liste status
        # Structure: [{"name": "level", "value": "36"}, {"name": "status", "value": "middle"}, ...]
        status_list = shutter.get("status", [])
        level_value = None

        if isinstance(status_list, list):
            for item in status_list:
                if isinstance(item, dict) and item.get("name") == "level":
                    level_value = item.get("value")

        if level_value is None:
            return

        try:
            new_position = int(level_value)
        except (TypeError, ValueError):
            _LOGGER.debug("Invalid level %r for %s", level_value, self._attr_name)
            return

        # Update position (0 = closed, 100 = open)
        old_position = self._attr_current_cover_position
        self._attr_current_cover_position = new_position
        self._attr_is_closed = new_position == 0

        # Détection automatique de la fin du mouvement
        if old_position is None or new_position == old_position:
            # Premier chargement ou position stable : le mouvement est terminé
            self._attr_is_opening = False
            self._attr_is_closing = False

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle fresh data from the shared coordinator."""
        shutter = self.coordinator.data.get(self._device_id)
        if shutter is not None:
            self._apply_shutter(shutter)
        self.async_write_ha_state()

    def _command_job_done(self, job: "asyncio.Future") -> None:
        """Runs when the HTTP request really ended (even if the caller was cancelled)."""
        if not job.cancelled():
            job.exception()  # évite « exception never retrieved » si l'appelant est parti
        self.coordinator.command_finished()

    async def _async_send(self, func, *args) -> None:
        """Send a command, then schedule ONE shared refresh of the coordinator."""
        # Tant qu'une commande tourne ou attend le verrou, aucun rafraîchissement
        # ne part ; un seul est armé quand la rafale est terminée.
        self.coordinator.command_started()
        # Le travail part dans un thread qu'on ne peut pas annuler : le futur est
        # protégé, et la commande n'est « terminée » (donc le rafraîchissement
        # armé) qu'à la fin RÉELLE de la requête HTTP, même si l'appelant est annulé.
        job = self.hass.async_add_executor_job(func, self._device_id, *args)
        job.add_done_callback(self._command_job_done)
        ok = await asyncio.shield(job)
        if not ok:
            self._attr_is_opening = False
            self._attr_is_closing = False
            self.async_write_ha_state()
            raise HomeAssistantError(
                f"Command to {self._attr_name} failed (Calyps'HOME unreachable)"
            )

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover."""
        self._attr_is_opening = True
        self._attr_is_closing = False
        self.async_write_ha_state()
        await self._async_send(self._api.open_shutter)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover."""
        self._attr_is_closing = True
        self._attr_is_opening = False
        self.async_write_ha_state()
        await self._async_send(self._api.close_shutter)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the cover."""
        self._attr_is_opening = False
        self._attr_is_closing = False
        self.async_write_ha_state()
        await self._async_send(self._api.stop_shutter)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move the cover to a specific position."""
        position = kwargs.get(ATTR_POSITION)
        if position is not None:
            current_pos = self._attr_current_cover_position or 0
            # Déterminer si on ouvre ou ferme
            if position > current_pos:
                self._attr_is_opening = True
                self._attr_is_closing = False
            elif position < current_pos:
                self._attr_is_closing = True
                self._attr_is_opening = False
            self.async_write_ha_state()

            await self._async_send(self._api.set_level, position)

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Move the cover tilt to a specific position."""
        tilt_position = kwargs.get(ATTR_TILT_POSITION)
        if tilt_position is not None:
            await self._async_send(self._api.set_tilt, tilt_position)
