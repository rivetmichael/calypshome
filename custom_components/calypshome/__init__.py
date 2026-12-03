"""Support for Calyps'HOME shutters."""
import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN, CONF_HOST, CONF_LOGIN, CONF_PASSWORD

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["cover"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Calyps'HOME from a config entry."""
    # Import ici pour éviter le blocage au chargement du module
    from .api import CalypsHomeAPI
    from .coordinator import CalypsHomeCoordinator

    api = CalypsHomeAPI(
        entry.data[CONF_HOST], entry.data[CONF_LOGIN], entry.data[CONF_PASSWORD]
    )
    coordinator = CalypsHomeCoordinator(hass, entry, api)

    # Première lecture : lève ConfigEntryNotReady (retry espacé par HA) si la box ne répond pas.
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()

    return unload_ok

