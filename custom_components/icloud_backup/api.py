"""Blocking wrapper around pyicloud's iCloud Drive service.

Everything in this module does network I/O with ``requests`` and must be run
in the executor (``hass.async_add_executor_job``).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator
import inspect
import io
import logging
import os
import threading
from typing import IO, Any
import uuid

from pyicloud import PyiCloudService
from pyicloud.services.drive import DriveNode
import requests
from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar
from requests.structures import CaseInsensitiveDict
from urllib3.fields import format_multipart_header_param

_LOGGER = logging.getLogger(__name__)

DOWNLOAD_CHUNK_SIZE = 1024 * 1024

# Timeouts for sending a backup, in seconds: (send, reply). urllib3 applies
# the first value to every socket operation while sending the body and the
# second while waiting for Apple's reply. Both limit a stall, not the total
# duration, so a slow but steady upload is not affected. Without them a
# stalled connection would block the worker thread for good, and with it the
# backup job and every later upload of that backup.
UPLOAD_TIMEOUT = (30, 300)

# Default timeouts for every other request (login, listing, metadata,
# delete, download): (connect/send, reply). Neither requests nor pyicloud
# sets one, so a stalled connection would block a worker thread - mostly
# while holding the client lock - until Home Assistant restarts. Like
# UPLOAD_TIMEOUT these limit a stall, not the total duration: a large
# download that keeps receiving data is not cut off.
DEFAULT_TIMEOUT = (30, 120)


class _DefaultTimeoutAdapter(HTTPAdapter):
    """HTTPAdapter that uses ``timeout`` for requests that do not set one."""

    def __init__(self, timeout: tuple[float, float]) -> None:
        super().__init__()
        self.default_timeout = timeout

    def send(  # type: ignore[override]
        self, request: PreparedRequest, *args: Any, **kwargs: Any
    ) -> Response:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.default_timeout
        return super().send(request, *args, **kwargs)


def install_default_timeout(session: requests.Session) -> None:
    """Give every request of ``session`` a timeout unless it sets its own.

    Replaces the session's transport adapters. pyicloud mounts none of its
    own (it uses requests' default HTTPAdapter), so nothing is lost.
    """
    for prefix in ("https://", "http://"):
        old = session.adapters.get(prefix)
        if old is not None and type(old) is not HTTPAdapter:
            # Someone mounted a special adapter; keep it rather than lose
            # its settings.
            _LOGGER.warning(
                "Not adding a default timeout for %s: unexpected adapter %s",
                prefix,
                type(old).__name__,
            )
            continue
        session.mount(prefix, _DefaultTimeoutAdapter(DEFAULT_TIMEOUT))
        if old is not None:
            old.close()


def create_service(username: str, password: str, session_dir: str) -> PyiCloudService:
    """Log in to iCloud (blocking).

    The session cookies are stored in ``session_dir`` so that a session that
    was trusted with a 2FA code stays trusted across restarts.

    The service is created without logging in, so that the default timeout
    is in place before the first request; then it logs in, as the
    constructor would have done.
    """
    service = PyiCloudService(
        username, password, cookie_directory=session_dir, authenticate=False
    )
    install_default_timeout(service.session)
    service.authenticate(pause_2fa=False)
    return service


def needs_verification(service: PyiCloudService) -> bool:
    """Return True if Apple asks for a 2FA/2SA code before we may continue."""
    return bool(service.requires_2fa or service.requires_2sa)


class _NamedReader(io.RawIOBase):
    """Read-only view of a local file that reports a different file name.

    pyicloud sends ``file_object.name`` to Apple as the file name, so the
    temporary file needs to pretend to be called like the backup.
    """

    def __init__(self, path: str, name: str) -> None:
        super().__init__()
        self._fh = open(path, "rb")  # noqa: SIM115 - closed in close()
        self.name = name

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        return self._fh.read(size)

    def readinto(self, buffer: Any) -> int:
        return self._fh.readinto(buffer)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self._fh.seek(offset, whence)

    def tell(self) -> int:
        return self._fh.tell()

    def close(self) -> None:
        self._fh.close()
        super().close()


class _MultipartBody:
    """multipart/form-data body that streams a file from disk.

    ``requests`` builds multipart bodies in memory, which is not an option for
    backups of several gigabytes on a Raspberry Pi. This object is handed to
    ``requests`` as ``data=`` and read piece by piece while sending.
    """

    def __init__(
        self,
        file_object: IO[bytes],
        field_name: str,
        filename: str,
        size: int,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        boundary = uuid.uuid4().hex
        self.content_type = f"multipart/form-data; boundary={boundary}"
        # Quote the names the way requests' files= upload does; backup names
        # are chosen by the user and may contain quotes.
        head = (
            f"--{boundary}\r\n"
            "Content-Disposition: form-data; "
            f"{format_multipart_header_param('name', field_name)}; "
            f"{format_multipart_header_param('filename', filename)}\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        self._parts: list[IO[bytes]] = [io.BytesIO(head), file_object, io.BytesIO(tail)]
        self._head_length = len(head)
        self._size = size
        self._length = len(head) + size + len(tail)
        self._index = 0
        self._sent = 0
        self._on_progress = on_progress

    def __len__(self) -> int:
        return self._length

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self._length
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0 and self._index < len(self._parts):
            chunk = self._parts[self._index].read(remaining)
            if not chunk:
                self._index += 1
                continue
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        self._sent += len(data)
        if self._on_progress and data:
            # Report bytes of the file, without the multipart framing.
            sent = min(max(self._sent - self._head_length, 0), self._size)
            self._on_progress(sent, self._size)
        return data


def _isolated_session(session: Any) -> requests.Session | None:
    """Return a session for the upload body that shares no mutable state.

    Call this under the client lock: it copies the shared session's headers
    and cookies, which other threads change while they use pyicloud.

    The upload body is sent outside the lock. Going through pyicloud's
    session would rewrite its session and cookie files while another thread
    may be doing the same, and even plain ``requests`` would add cookies from
    the reply to the shared cookie jar while another thread saves it.

    The new session has copies of the headers and cookies and shares the
    transport adapters (connection pool and TLS settings), which are safe to
    use from several threads. Cookies the upload server might set are
    dropped; it is a content server, not the login service.

    Returns None for a session that is not a ``requests.Session``.
    """
    if not isinstance(session, requests.Session):
        return None
    upload = requests.Session()
    upload.headers = CaseInsensitiveDict(session.headers)
    upload.cookies = RequestsCookieJar()
    upload.cookies.update(session.cookies)
    upload.auth = session.auth
    upload.proxies = dict(session.proxies)
    upload.verify = session.verify
    upload.cert = session.cert
    upload.trust_env = session.trust_env
    upload.adapters = session.adapters
    return upload


def _post_isolated(upload: requests.Session, url: str, **kwargs: Any) -> Response:
    """POST through ``upload`` (from _isolated_session), then release it."""
    try:
        return upload.request("POST", url, **kwargs)
    finally:
        # The adapters belong to the shared session: detach, do not close.
        upload.adapters = OrderedDict()
        upload.close()


def _upload_helper_style(get_url: Any, update: Any) -> str | None:
    """Tell how pyicloud's private upload helpers want to be called.

    Returns "legacy" for (file_object, zone) without request parameters,
    "request_params" if both take a ``request_params`` argument (pyicloud
    2026.12 and later), and None for anything else, so that the caller
    falls back to pyicloud's own upload, which always matches the
    installed version.
    """
    try:
        url_params = inspect.signature(get_url).parameters
        update_params = inspect.signature(update).parameters
    except (TypeError, ValueError):
        return None
    has_url = "request_params" in url_params
    has_update = "request_params" in update_params
    if has_url and has_update:
        return "request_params"
    if not has_url and not has_update:
        return "legacy"
    return None


class FileDownload:
    """A running download. Both methods block; call them in the executor."""

    def __init__(self, response: Response) -> None:
        self._response = response
        self._chunks: Iterator[bytes] = response.iter_content(
            chunk_size=DOWNLOAD_CHUNK_SIZE
        )

    def read_chunk(self) -> bytes | None:
        """Return the next chunk, or None at the end of the file."""
        for chunk in self._chunks:
            if chunk:
                return chunk
        return None

    def close(self) -> None:
        """Release the connection, also if the download was not finished."""
        self._response.close()


class ICloudBackupClient:
    """Access to one backup folder in the root of iCloud Drive."""

    def __init__(self, service: PyiCloudService, folder_name: str) -> None:
        self.service = service
        self.folder_name = folder_name
        # requests sessions and pyicloud's node caches are not thread safe.
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ helpers

    def _folder(self) -> DriveNode:
        """Return the backup folder, creating it if necessary."""
        drive = self.service.drive
        root = drive.root
        for child in root.get_children(force=True):
            if child.name == self.folder_name and child.type == "folder":
                return child
        _LOGGER.debug("Creating iCloud Drive folder %s", self.folder_name)
        root.mkdir(self.folder_name)
        for child in root.get_children(force=True):
            if child.name == self.folder_name and child.type == "folder":
                return child
        raise FileNotFoundError(f"Could not create iCloud Drive folder {self.folder_name}")

    def _files(self) -> dict[str, DriveNode]:
        folder = self._folder()
        return {
            child.name: child
            for child in folder.get_children(force=True)
            if child.type == "file"
        }

    # --------------------------------------------------------------- public API

    def ensure_folder(self) -> None:
        """Make sure the backup folder exists (also checks Drive access)."""
        with self._lock:
            self._folder()

    def read_files(self, suffix: str) -> dict[str, bytes]:
        """Download all (small) files whose name ends with ``suffix``.

        The folder is listed once for all files instead of once per file.
        """
        with self._lock:
            result: dict[str, bytes] = {}
            for name, node in self._files().items():
                if not name.endswith(suffix):
                    continue
                response = node.open()
                response.raise_for_status()
                result[name] = response.content
            return result

    def get_copy(self, archive: str, metadata: str) -> tuple[bool, bytes | None]:
        """Return whether ``archive`` exists and the content of ``metadata``.

        Both are looked up in a single listing of the folder. The metadata
        content is None if that file does not exist.
        """
        with self._lock:
            files = self._files()
            meta_node = files.get(metadata)
            content: bytes | None = None
            if meta_node is not None:
                response = meta_node.open()
                response.raise_for_status()
                content = response.content
            return archive in files, content

    def open_download(self, name: str) -> FileDownload:
        """Start downloading a (large) file.

        Only the request itself runs under the lock: with ``stream=True`` it
        returns after the headers, and pyicloud persists its session data at
        that point. Reading the body does not touch pyicloud's state.
        """
        with self._lock:
            node = self._files().get(name)
            if node is None:
                raise FileNotFoundError(name)
            response = node.open(stream=True)
        try:
            response.raise_for_status()
        except BaseException:
            response.close()
            raise
        return FileDownload(response)

    def upload_file(
        self,
        local_path: str,
        remote_name: str,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        """Upload a local file into the backup folder.

        ``on_progress(sent, total)`` gets the bytes of the file sent so far.
        """
        size = os.path.getsize(local_path)
        reader = _NamedReader(local_path, remote_name)
        try:
            if self._upload_streaming(reader, remote_name, size, on_progress):
                return
            # Fallback: pyicloud's own upload (keeps the file in memory and
            # holds the lock for the whole transfer). pyicloud offers no way
            # to set a timeout here.
            with self._lock:
                reader.seek(0)
                self._folder().upload(reader)
            if on_progress:
                on_progress(size, size)
        finally:
            reader.close()

    def _upload_streaming(
        self,
        reader: _NamedReader,
        remote_name: str,
        size: int,
        on_progress: Callable[[int, int], None] | None,
    ) -> bool:
        """Upload with a streamed request body.

        This re-implements ``DriveService.send_file`` around pyicloud's two
        private helpers. If those ever change, we return False and the caller
        falls back to the public (in-memory) upload.

        Only the short requests before and after the transfer run under the
        lock. The transfer itself can take many minutes and must not block
        listing or deleting backups in the meantime.
        """
        with self._lock:
            drive = self.service.drive
            get_url = getattr(drive, "_get_upload_contentws_url", None)
            update = getattr(drive, "_update_contentws", None)
            if get_url is None or update is None:
                return False
            style = _upload_helper_style(get_url, update)
            if style is None:
                _LOGGER.debug("pyicloud upload helpers changed, using fallback")
                return False
            folder = self._folder()
            zone = folder.data["zone"]
            folder_id = folder.data["docwsid"]
            # Both document requests need the upload token. pyicloud up to
            # 2026.10 added it to the shared drive.params inside get_url, so
            # update() got it implicitly. Newer versions leave drive.params
            # alone and send_file passes one snapshot with the token to both
            # helpers; do the same, or update() would miss the token.
            extra: dict[str, Any] = {}
            if style == "request_params":
                params = dict(drive.params)
                params.update(drive._get_token_from_cookie())  # noqa: SLF001
                extra = {"request_params": params}
            try:
                document_id, content_url = get_url(reader, zone, **extra)
            except TypeError:
                _LOGGER.debug("pyicloud upload helpers changed, using fallback")
                return False
            upload_session = _isolated_session(drive.session)

        reader.seek(0)
        body = _MultipartBody(reader, remote_name, remote_name, size, on_progress)
        headers = {"Content-Type": body.content_type}
        if upload_session is None:
            # Not a requests.Session (pyicloud's is one): it cannot be
            # isolated, so send through it the slow but safe way.
            with self._lock:
                response = drive.session.post(
                    content_url, data=body, headers=headers, timeout=UPLOAD_TIMEOUT
                )
        else:
            response = _post_isolated(
                upload_session,
                content_url,
                data=body,
                headers=headers,
                timeout=UPLOAD_TIMEOUT,
            )
        drive._raise_if_error(response)  # noqa: SLF001
        file_info = response.json()["singleFile"]

        with self._lock:
            update(folder_id, file_info, document_id, reader, zone, **extra)
        return True

    def delete_file(self, name: str) -> None:
        """Delete a file from the backup folder (if it exists)."""
        with self._lock:
            node = self._files().get(name)
            if node is not None:
                node.delete()
