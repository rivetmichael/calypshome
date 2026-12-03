"""API client for Calyps'HOME."""
import logging
import requests
import json
import threading
import urllib3

from .const import DEFAULT_TIMEOUT

# Désactiver les avertissements SSL
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_LOGGER = logging.getLogger(__name__)

# Un verrou par hôte de box, partagé par TOUTES les instances du client
# (entrée de config, entrées dupliquées, config flow) : la box ne supporte
# pas deux requêtes simultanées, d'où qu'elles viennent.
_HOST_LOCKS: dict[str, threading.Lock] = {}
_HOST_LOCKS_GUARD = threading.Lock()


def _lock_for_host(host):
    """Return the process-wide lock serializing every request to this box."""
    key = str(host).strip().lower()
    with _HOST_LOCKS_GUARD:
        return _HOST_LOCKS.setdefault(key, threading.Lock())


class CalypsHomeError(Exception):
    """Raised when the Calyps'HOME box cannot be queried."""


class CalypsHomeAPI:
    """API client for Calyps'HOME."""

    def __init__(self, host, login, password):
        """Initialize the Calyps'HOME API client.

        Args:
            host: IP or hostname (ex: "192.168.1.69")
            login: Email login (ex: "aaa@aaa.aa")
            password: Password
        """
        self.host = host
        self.base_url = f"http://{host}"
        self.login = login
        self.password = password

        # Authentication cookies
        self.cookies = {
            "_server": f"http://{host}",
            "_login": login,
            "_password": password
        }

        self.session = requests.Session()
        self.session.cookies.update(self.cookies)

        # Le serveur HTTP embarqué de la box ne supporte pas les requêtes
        # concurrentes : toutes les requêtes (lecture et commandes) sont
        # sérialisées par ce verrou (partagé par hôte), sur une seule session.
        self._lock = _lock_for_host(host)
        self._closed = False

    def close(self):
        """Wait for the request in flight, then close the session for good."""
        with self._lock:
            self._closed = True
            self.session.close()

    def get_objects(self):
        """Get list of all objects (shutters, etc.).

        Raises:
            CalypsHomeError: if the box is unreachable or answers garbage
            (anything but a JSON object holding an "objects" list).
        """
        url = f"{self.base_url}/m?a=getObjects"

        try:
            with self._lock:
                if self._closed:
                    raise CalypsHomeError("Client closed")
                response = self.session.post(
                    url,
                    headers={"Accept": "application/json"},
                    verify=False,
                    timeout=DEFAULT_TIMEOUT,
                    allow_redirects=False,
                )
                response.raise_for_status()
                payload = response.json()
        except (requests.exceptions.RequestException, ValueError) as err:
            raise CalypsHomeError(f"Error getting objects: {err}") from err

        if not isinstance(payload, dict) or not isinstance(
            payload.get("objects"), list
        ):
            raise CalypsHomeError("Unexpected answer from Calyps'HOME (no objects list)")
        return payload

    def send_action(self, device_id, action, args=None):
        """Send an action to a device.

        Args:
            device_id: Full device ID (with atm_io_ezsp:: prefix)
            action: Action to execute (OPEN, CLOSE, STOP, LEVEL, TILT)
            args: Optional dict with arguments (ex: {"level": "50"} for LEVEL)

        Returns:
            True if success, False otherwise
        """
        url = f"{self.base_url}/m?a=command"

        # Build body according to expected format
        data = {
            "id": device_id,
            "action": action,
            "args": json.dumps(args) if args else ""
        }

        try:
            with self._lock:
                if self._closed:
                    _LOGGER.error("Error sending action: client closed")
                    return False
                response = self.session.post(
                    url,
                    data=data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    verify=False,
                    timeout=DEFAULT_TIMEOUT,
                    allow_redirects=False,
                )

            if response.status_code == 200:
                _LOGGER.debug("Action %s sent successfully to %s", action, device_id)
                return True
            else:
                _LOGGER.error("Error sending action: %s", response.status_code)
                return False

        except requests.exceptions.RequestException as e:
            _LOGGER.error("Error sending action: %s", e)
            return False

    def open_shutter(self, device_id):
        """Open a shutter."""
        return self.send_action(device_id, "OPEN")

    def close_shutter(self, device_id):
        """Close a shutter."""
        return self.send_action(device_id, "CLOSE")

    def stop_shutter(self, device_id):
        """Stop a shutter."""
        return self.send_action(device_id, "STOP")

    def set_level(self, device_id, level):
        """Set shutter opening level (0-100)."""
        return self.send_action(device_id, "LEVEL", {"level": str(level)})

    def set_tilt(self, device_id, angle):
        """Set tilt angle (for BSO shutters)."""
        return self.send_action(device_id, "TILT", {"angle": str(angle)})

