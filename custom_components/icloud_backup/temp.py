"""Temporary files for uploads (blocking; run in the executor)."""

from __future__ import annotations

import logging
import os
import tempfile
import time

from .const import STALE_TEMP_AGE, TEMP_PREFIX

_LOGGER = logging.getLogger(__name__)


def make_temp_file(temp_dir: str, suffix: str) -> tuple[int, str]:
    """Create a temporary file in ``temp_dir``; return (fd, path)."""
    os.makedirs(temp_dir, exist_ok=True)
    return tempfile.mkstemp(suffix, TEMP_PREFIX, temp_dir)


def remove_stale_temp_files(temp_dir: str, max_age: float = STALE_TEMP_AGE) -> None:
    """Delete our temporary files that a crash or restart left behind.

    Only files with our prefix and older than ``max_age`` are touched, so a
    running upload of another config entry is not affected.
    """
    try:
        entries = list(os.scandir(temp_dir))
    except FileNotFoundError:
        return
    except OSError:
        # Best effort: never let the cleanup stop the integration from loading.
        _LOGGER.warning("Could not look for leftover files in %s", temp_dir, exc_info=True)
        return
    cutoff = time.time() - max_age
    for entry in entries:
        if not entry.name.startswith(TEMP_PREFIX):
            continue
        try:
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                os.remove(entry.path)
                _LOGGER.info("Removed leftover temporary file %s", entry.path)
        except OSError:
            _LOGGER.warning("Could not remove %s", entry.path, exc_info=True)
