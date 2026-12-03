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

    try:
        # Première lecture : lève ConfigEntryNotReady (retry espacé par HA) si la
        # box ne répond pas ou renvoie une réponse inexploitable.
        await coordinator.async_config_entry_first_refresh()

        hass.data.setdefault(DOMAIN, {})
        hass.data[DOMAIN][entry.entry_id] = coordinator

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        await coordinator.async_shutdown()
        raise

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        # On ne rend True qu'APRÈS l'arrêt du coordinateur : timer annulé, requête
        # en cours attendue (bornée) puis session fermée. Idempotent : le hook
        # on_unload de HA, appelé ensuite, ne referme rien.
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_shutdown()

    return unload_ok
