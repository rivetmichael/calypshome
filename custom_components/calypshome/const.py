"""Constants for the Calyps'HOME integration."""

DOMAIN = "calypshome"

# Configuration
CONF_HOST = "host"
CONF_LOGIN = "login"
CONF_PASSWORD = "password"

# Defaults
DEFAULT_NAME = "Calyps'HOME"

# Un seul timeout court : la box (RT5350) est lente et fragile.
DEFAULT_TIMEOUT = 5

# Intervalle de lecture partagée de tous les objets (une seule requête par cycle).
SCAN_INTERVAL_SECONDS = 30

# Délai avant l'unique rafraîchissement qui suit une commande (laisse le volet démarrer).
COMMAND_REFRESH_DELAY = 5


# Fermeture de session au déchargement : attente max. du verrou (HA coupe le
# déchargement à 10 s), puis fermeture forcée.
CLOSE_LOCK_TIMEOUT = 5
