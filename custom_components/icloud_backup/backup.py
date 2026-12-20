"""Backup platform: stores Home Assistant backups in iCloud Drive."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from functools import wraps
import logging
import os
from time import monotonic, time
from typing import TYPE_CHECKING, Any, Concatenate

from pyicloud.exceptions import (
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAPIResponseException,
    PyiCloudAuthRequiredException,
    PyiCloudException,
    PyiCloudFailedLoginException,
)
from requests.exceptions import RequestException

from homeassistant.components.backup import (
    AgentBackup,
    BackupAgent,
    BackupAgentError,
    BackupNotFound,
    suggested_filename,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.json import json_dumps
from homeassistant.util.json import json_loads_object

from .const import DATA_BACKUP_AGENT_LISTENERS, DATA_RUNNING_UPLOADS, DOMAIN, TEMP_DIR
from .temp import make_temp_file

if TYPE_CHECKING:
    from . import ICloudBackupConfigEntry

_LOGGER = logging.getLogger(__name__)

CACHE_TTL = 300
# Report upload progress at most this often (seconds).
PROGRESS_INTERVAL = 1.0
METADATA_SUFFIX = ".metadata.json"
_AUTH_ERRORS = (
    PyiCloudFailedLoginException,
    PyiCloud2FARequiredException,
    PyiCloud2SARequiredException,
    PyiCloudAuthRequiredException,
)
_HANDLED_ERRORS = (PyiCloudException, RequestException, OSError)


async def async_get_backup_agents(
    hass: HomeAssistant,
    **kwargs: Any,
) -> list[BackupAgent]:
    """Return one backup agent per loaded config entry."""
    entries: list[ICloudBackupConfigEntry] = hass.config_entries.async_loaded_entries(
        DOMAIN
    )
    return [ICloudBackupAgent(hass, entry) for entry in entries]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant,
    *,
    listener: Callable[[], None],
    **kwargs: Any,
) -> Callable[[], None]:
    """Register a listener to be called when agents are added or removed."""
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove_listener() -> None:
        hass.data[DATA_BACKUP_AGENT_LISTENERS].remove(listener)
        if not hass.data[DATA_BACKUP_AGENT_LISTENERS]:
            del hass.data[DATA_BACKUP_AGENT_LISTENERS]

    return remove_listener


def handle_backup_errors[_R, **P](
    func: Callable[Concatenate[ICloudBackupAgent, P], Coroutine[Any, Any, _R]],
) -> Callable[Concatenate[ICloudBackupAgent, P], Coroutine[Any, Any, _R]]:
    """Translate pyicloud/requests errors into BackupAgentError."""

    @wraps(func)
    async def wrapper(self: ICloudBackupAgent, *args: P.args, **kwargs: P.kwargs) -> _R:
        try:
            return await func(self, *args, **kwargs)
        except _HANDLED_ERRORS as err:
            raise self.to_backup_error(err, func.__name__) from err

    return wrapper


def suggested_filenames(backup: AgentBackup) -> tuple[str, str]:
    """Return the file names for the backup archive and its metadata."""
    base_name = suggested_filename(backup).rsplit(".", 1)[0]
    return f"{base_name}.tar", f"{base_name}{METADATA_SUFFIX}"


class ICloudBackupAgent(BackupAgent):
    """Backup agent that stores backups in an iCloud Drive folder."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, entry: ICloudBackupConfigEntry) -> None:
        """Initialize the agent."""
        super().__init__()
        self._hass = hass
        self._entry = entry
        self._client = entry.runtime_data
        self.name = entry.title
        self.unique_id = entry.entry_id
        self._cache: dict[str, tuple[AgentBackup, str]] = {}
        self._cache_expiration = time()
        self._temp_dir = hass.config.path(TEMP_DIR)

    @callback
    def start_reauth(self) -> None:
        """Ask the user to log in again."""
        self._entry.async_start_reauth(self._hass)

    def to_backup_error(self, err: Exception, operation: str) -> BackupAgentError:
        """Translate a pyicloud/requests/OS error; start reauth if needed."""
        if isinstance(err, _AUTH_ERRORS):
            self.start_reauth()
            return BackupAgentError(
                "iCloud login expired, please re-authenticate the integration"
            )
        if isinstance(err, PyiCloudAPIResponseException):
            if getattr(err, "code", None) in (401, 403, 421, 450):
                self.start_reauth()
            _LOGGER.debug("iCloud API error in %s", operation, exc_info=err)
            return BackupAgentError(f"iCloud Drive error: {err}")
        _LOGGER.debug("Error in %s", operation, exc_info=err)
        return BackupAgentError(f"Backup operation failed: {err}")

    def _invalidate_cache(self) -> None:
        self._cache_expiration = time()

    # ------------------------------------------------------------------ upload

    @handle_backup_errors
    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        **kwargs: Any,
    ) -> None:
        """Upload a backup.

        The stream is first written to a temporary file in /config/tmp_backups
        because Apple needs the exact size and a seekable file for the upload.
        """
        filename_tar, filename_meta = suggested_filenames(backup)
        on_progress: Callable[..., None] | None = kwargs.get("on_progress")

        last_report = 0.0

        def _report(sent: int, total: int) -> None:
            # Runs in the executor for every block that is sent; only pass
            # on a value every PROGRESS_INTERVAL seconds, and always the last.
            nonlocal last_report
            if on_progress is None:
                return
            now = monotonic()
            if now - last_report < PROGRESS_INTERVAL and sent < total:
                return
            last_report = now

            def _call() -> None:
                try:
                    on_progress(bytes_uploaded=sent)
                except Exception:  # noqa: BLE001 - progress is best effort
                    _LOGGER.debug("Progress callback failed", exc_info=True)

            self._hass.loop.call_soon_threadsafe(_call)

        with _UploadGuard(self._hass, (self._entry.entry_id, backup.backup_id)) as guard:
            await self._upload(
                guard, open_stream, backup, filename_tar, filename_meta, _report
            )

    async def _upload(
        self,
        guard: _UploadGuard,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        filename_tar: str,
        filename_meta: str,
        report: Callable[[int, int], None],
    ) -> None:
        """Upload archive and metadata; all iCloud jobs run through ``guard``."""
        # Before reading the stream: if this backup is already complete in
        # iCloud Drive, there is no need to write gigabytes to disk.
        if await self._prepare_target(guard, backup, filename_tar, filename_meta):
            _LOGGER.info(
                "%s is already in iCloud Drive, not uploading it again", filename_tar
            )
            return

        fd, tmp_path = await self._hass.async_add_executor_job(
            make_temp_file, self._temp_dir, ".tar"
        )
        try:
            tmp_file = os.fdopen(fd, "wb")
            try:
                stream = await open_stream()
                async for chunk in stream:
                    await self._hass.async_add_executor_job(tmp_file.write, chunk)
            finally:
                await self._hass.async_add_executor_job(tmp_file.close)

            await guard.run(self._client.upload_file, tmp_path, filename_tar, report)
            _LOGGER.debug("Uploaded %s to iCloud Drive", filename_tar)
        finally:
            await self._hass.async_add_executor_job(_remove_quietly, tmp_path)

        # The metadata file goes last: only then is the backup listed. If it
        # fails, remove the archive, which would otherwise stay in iCloud
        # Drive without Home Assistant knowing about it.
        #
        # Not on cancellation (BaseException): cancelling the await does not
        # stop the worker thread, which may still create the metadata file
        # after we checked for it - leaving metadata without an archive. A
        # cancelled upload keeps its archive instead; it is either complete
        # or removed by _prepare_target on the next upload of this backup.
        try:
            await self._upload_metadata(guard, backup, filename_meta)
        except Exception:
            await self._remove_orphan(guard, filename_tar, filename_meta)
            raise
        finally:
            self._invalidate_cache()

    async def _prepare_target(
        self,
        guard: _UploadGuard,
        backup: AgentBackup,
        filename_tar: str,
        filename_meta: str,
    ) -> bool:
        """Deal with files left from an earlier upload of this backup.

        iCloud never overwrites: an upload to an existing name is stored
        under a new name ("... 2.tar") that we would never find again. So:

        - A complete earlier copy (archive and metadata of this backup) is
          kept, and True is returned: there is nothing to upload. It must
          match in ID, encryption and size: Home Assistant encrypts or
          decrypts a backup for a location, so the same ID can come in two
          forms. A complete copy in the other form is not replaced either;
          the upload fails instead, because deleting first could lose it.
        - Leftovers of an incomplete upload (archive without metadata or
          metadata without archive) are not a usable backup and are removed,
          metadata first, so that a half-removed copy is never listed.

        Nothing complete is deleted before the new copy is in place.
        """
        self._invalidate_cache()
        has_tar, meta_raw = await guard.run(
            self._client.get_copy, filename_tar, filename_meta
        )
        if meta_raw is not None:
            try:
                existing = json_loads_object(meta_raw)
            except ValueError:
                existing = {}
            existing_id = existing.get("backup_id")
            if existing_id is not None and existing_id != backup.backup_id:
                raise BackupAgentError(
                    f"{filename_meta} in iCloud Drive belongs to another backup"
                )
            if has_tar and existing_id == backup.backup_id:
                if (
                    existing.get("protected") == backup.protected
                    and existing.get("size") == backup.size
                ):
                    return True
                raise BackupAgentError(
                    "iCloud Drive already has this backup with different "
                    "encryption; delete it there first to upload it again"
                )
            await guard.run(self._client.delete_file, filename_meta)
        if has_tar:
            _LOGGER.debug("Removing incomplete earlier upload %s", filename_tar)
            await guard.run(self._client.delete_file, filename_tar)
        return False

    async def _upload_metadata(
        self, guard: _UploadGuard, backup: AgentBackup, filename_meta: str
    ) -> None:
        meta_fd, meta_path = await self._hass.async_add_executor_job(
            make_temp_file, self._temp_dir, METADATA_SUFFIX
        )
        try:
            payload = json_dumps(backup.as_dict()).encode()
            await self._hass.async_add_executor_job(_write_and_close, meta_fd, payload)
            await guard.run(self._client.upload_file, meta_path, filename_meta, None)
        finally:
            await self._hass.async_add_executor_job(_remove_quietly, meta_path)

    async def _remove_orphan(
        self, guard: _UploadGuard, filename_tar: str, filename_meta: str
    ) -> None:
        """Best effort: delete an archive whose metadata upload failed.

        The metadata upload has two requests. If iCloud stored the file but
        the reply to the second one was lost, the backup is complete; so the
        archive is only deleted if the metadata file is really missing.
        If that cannot be checked, the archive is kept.
        """
        try:
            _, meta_raw = await guard.run(
                self._client.get_copy, filename_tar, filename_meta
            )
            if meta_raw is not None:
                _LOGGER.debug("%s arrived after all, keeping the archive", filename_meta)
                return
            await guard.run(self._client.delete_file, filename_tar)
        except Exception:  # noqa: BLE001 - the original error is more important
            _LOGGER.warning(
                "Could not remove %s from iCloud Drive after a failed upload; "
                "delete it by hand",
                filename_tar,
                exc_info=True,
            )

    # ---------------------------------------------------------------- download

    @handle_backup_errors
    async def async_download_backup(
        self,
        backup_id: str,
        **kwargs: Any,
    ) -> AsyncIterator[bytes]:
        """Download a backup file."""
        backup, _ = await self._find_backup(backup_id)
        filename_tar, _ = suggested_filenames(backup)
        try:
            download = await self._hass.async_add_executor_job(
                self._client.open_download, filename_tar
            )
        except FileNotFoundError as err:
            raise BackupNotFound(f"Backup {backup_id} not found") from err

        async def _stream() -> AsyncIterator[bytes]:
            # Errors while reading arrive here, after the decorator has
            # returned, so they are translated here as well.
            try:
                while True:
                    try:
                        chunk = await self._hass.async_add_executor_job(
                            download.read_chunk
                        )
                    except _HANDLED_ERRORS as err:
                        raise self.to_backup_error(
                            err, "async_download_backup"
                        ) from err
                    if chunk is None:
                        return
                    yield chunk
            finally:
                await self._hass.async_add_executor_job(download.close)

        return _stream()

    # ------------------------------------------------------------------ delete

    @handle_backup_errors
    async def async_delete_backup(
        self,
        backup_id: str,
        **kwargs: Any,
    ) -> None:
        """Delete a backup and its metadata file."""
        backup, meta_name = await self._find_backup(backup_id)
        filename_tar, _ = suggested_filenames(backup)
        await self._hass.async_add_executor_job(self._client.delete_file, filename_tar)
        await self._hass.async_add_executor_job(self._client.delete_file, meta_name)
        _LOGGER.debug("Deleted %s from iCloud Drive", filename_tar)
        self._invalidate_cache()

    # -------------------------------------------------------------------- list

    @handle_backup_errors
    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        """List all backups in the iCloud Drive folder."""
        return [backup for backup, _ in (await self._list_cached()).values()]

    @handle_backup_errors
    async def async_get_backup(
        self,
        backup_id: str,
        **kwargs: Any,
    ) -> AgentBackup:
        """Return one backup."""
        backup, _ = await self._find_backup(backup_id)
        return backup

    async def _list_cached(self) -> dict[str, tuple[AgentBackup, str]]:
        """Read all metadata files, cached for CACHE_TTL seconds."""
        if time() <= self._cache_expiration:
            return self._cache

        files = await self._hass.async_add_executor_job(
            self._client.read_files, METADATA_SUFFIX
        )
        result: dict[str, tuple[AgentBackup, str]] = {}
        for name, raw in files.items():
            try:
                backup = AgentBackup.from_dict(json_loads_object(raw))
            except (ValueError, KeyError, TypeError):
                _LOGGER.warning("Ignoring unreadable metadata file %s", name, exc_info=True)
                continue
            result[backup.backup_id] = (backup, name)

        self._cache = result
        self._cache_expiration = time() + CACHE_TTL
        return result

    async def _find_backup(self, backup_id: str) -> tuple[AgentBackup, str]:
        backups = await self._list_cached()
        if backup_id not in backups:
            # The cache might be stale, look once more.
            self._invalidate_cache()
            backups = await self._list_cached()
        if found := backups.get(backup_id):
            return found
        raise BackupNotFound(f"Backup {backup_id} not found")


class _UploadGuard:
    """Refuse a second upload of a backup while the first is still running.

    "Running" includes worker threads of a cancelled upload: cancelling the
    await does not stop them, and they may still create or delete files in
    iCloud Drive. A new upload that decided on a folder listing taken in the
    meantime could end up with "... 2" duplicates or a listed backup without
    an archive. The new upload fails instead of waiting: every request has
    a timeout (api.UPLOAD_TIMEOUT, api.DEFAULT_TIMEOUT), but those limit a
    stall, not the total time, so the old threads may take long to finish.

    The count per key is: 1 for the upload task itself, plus 1 per
    iCloud job submitted to the executor and not yet finished.
    """

    def __init__(self, hass: HomeAssistant, key: tuple[str, str]) -> None:
        self._running = hass.data.setdefault(DATA_RUNNING_UPLOADS, {})
        self._hass = hass
        self._key = key

    def __enter__(self) -> _UploadGuard:
        if self._running.get(self._key):
            raise BackupAgentError(
                "An earlier upload of this backup to iCloud Drive is still "
                "running; try again later"
            )
        self._running[self._key] = 1
        return self

    def __exit__(self, *exc: object) -> None:
        self._release()

    def _release(self) -> None:
        self._running[self._key] -= 1
        if not self._running[self._key]:
            del self._running[self._key]

    async def run[_T](self, func: Callable[..., _T], *args: Any) -> _T:
        """Run an iCloud job in the executor; it counts until it finishes."""
        future = self._hass.async_add_executor_job(func, *args)
        self._running[self._key] += 1
        released = False

        def _release_once() -> None:
            nonlocal released
            if not released:
                released = True
                self._release()

        def _done(fut: asyncio.Future[Any]) -> None:
            # Only matters if the await below was cancelled: then the job
            # still counts until its thread finishes.
            _release_once()
            if not fut.cancelled() and fut.exception() is not None:
                _LOGGER.debug("iCloud job finished with error", exc_info=fut.exception())

        future.add_done_callback(_done)
        try:
            # shield: cancelling the upload must not pretend the job stopped.
            return await asyncio.shield(future)
        finally:
            # asyncio does not promise that _done runs before this task
            # resumes, so release here as soon as the job is known to be done.
            if future.done():
                _release_once()


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _write_and_close(fd: int, payload: bytes) -> None:
    with os.fdopen(fd, "wb") as fh:
        fh.write(payload)
