"""iCloud Drive Backup: use iCloud Drive as a Home Assistant backup location."""

from __future__ import annotations

import logging

from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAuthRequiredException,
    PyiCloudException,
    PyiCloudFailedLoginException,
)
from requests.exceptions import RequestException

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.storage import STORAGE_DIR

from .api import ICloudBackupClient, create_service, needs_verification
from .const import (
    CONF_FOLDER,
    DATA_BACKUP_AGENT_LISTENERS,
    DEFAULT_FOLDER,
    SESSION_DIR,
    TEMP_DIR,
)
from .temp import remove_stale_temp_files

type ICloudBackupConfigEntry = ConfigEntry[ICloudBackupClient]

_LOGGER = logging.getLogger(__name__)


def session_dir(hass: HomeAssistant) -> str:
    """Return the folder where the iCloud session is stored."""
    return hass.config.path(STORAGE_DIR, SESSION_DIR)


async def async_setup_entry(hass: HomeAssistant, entry: ICloudBackupConfigEntry) -> bool:
    """Set up iCloud Drive Backup from a config entry."""
    try:
        service = await hass.async_add_executor_job(
            create_service,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            session_dir(hass),
        )
    except (
        PyiCloudFailedLoginException,
        PyiCloud2FARequiredException,
        PyiCloud2SARequiredException,
        PyiCloudAuthRequiredException,
    ) as err:
        raise ConfigEntryAuthFailed("iCloud login failed") from err
    except (PyiCloudException, RequestException) as err:
        raise ConfigEntryNotReady(f"Could not connect to iCloud: {err}") from err

    if needs_verification(service):
        # The trusted session has expired; Apple wants a new 2FA code.
        raise ConfigEntryAuthFailed("iCloud needs a new verification code")

    client = ICloudBackupClient(service, entry.data.get(CONF_FOLDER, DEFAULT_FOLDER))
    try:
        await hass.async_add_executor_job(client.ensure_folder)
    except (PyiCloudException, RequestException, OSError, KeyError) as err:
        raise ConfigEntryNotReady(f"Could not access iCloud Drive: {err}") from err

    entry.runtime_data = client

    await hass.async_add_executor_job(
        remove_stale_temp_files, hass.config.path(TEMP_DIR)
    )

    @callback
    def _notify_backup_listeners() -> None:
        for listener in hass.data.get(DATA_BACKUP_AGENT_LISTENERS, []):
            listener()

    entry.async_on_unload(entry.async_on_state_change(_notify_backup_listeners))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ICloudBackupConfigEntry) -> bool:
    """Unload a config entry."""
    return True
