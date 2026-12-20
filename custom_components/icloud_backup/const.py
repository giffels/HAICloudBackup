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

# Folder (below /config) for the temporary copy of a backup during upload.
# Home Assistant uses it for its own temporary backups and excludes
# tmp_backups/*.tar from backups. Unlike /tmp it is never a RAM disk.
TEMP_DIR: Final = "tmp_backups"
TEMP_PREFIX: Final = "icloud_backup_"
# Temporary files older than this are left over from a crash or restart.
STALE_TEMP_AGE: Final = 24 * 3600

DATA_BACKUP_AGENT_LISTENERS: HassKey[list[Callable[[], None]]] = HassKey(
    f"{DOMAIN}.backup_agent_listeners"
)

# Running uploads, keyed by (config entry ID, backup ID). Kept in hass.data
# rather than in the agent or client, because Home Assistant creates new
# agents (and a reload a new client) while worker threads may still run.
DATA_RUNNING_UPLOADS: HassKey[dict[tuple[str, str], int]] = HassKey(
    f"{DOMAIN}.running_uploads"
)
