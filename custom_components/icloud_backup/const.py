"""Constants for the iCloud Drive Backup integration."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from homeassistant.util.hass_dict import HassKey

DOMAIN: Final = "icloud_backup"

CONF_FOLDER: Final = "folder"
CONF_VERIFICATION_CODE: Final = "verification_code"

DEFAULT_FOLDER: Final = "Home Assistant Backups"

# Folder (below /config/.storage) where pyicloud keeps its session cookies,
# so the 2FA-trusted session survives restarts.
SESSION_DIR: Final = "icloud_backup"

DATA_BACKUP_AGENT_LISTENERS: HassKey[list[Callable[[], None]]] = HassKey(
    f"{DOMAIN}.backup_agent_listeners"
)
