"""Smoke tests for icloud_backup with a fake iCloud Drive (uses real pyicloud DriveNode)."""

import asyncio
import dataclasses
import io
import json
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from requests import Response
from requests.adapters import BaseAdapter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pyicloud.services.drive import DriveNode  # noqa: E402

from homeassistant.components.backup import AgentBackup, BackupNotFound  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402

from custom_components.icloud_backup import api  # noqa: E402
from custom_components.icloud_backup.const import DATA_RUNNING_UPLOADS  # noqa: E402
from custom_components.icloud_backup.backup import (  # noqa: E402
    ICloudBackupAgent,
    suggested_filenames,
)

ROOT = "FOLDER::com.apple.CloudDocs::root"


class FakeUploadAdapter(BaseAdapter):
    """Plays the iCloud upload server behind a real requests.Session."""

    def __init__(self, drive):
        super().__init__()
        self.drive = drive
        self.max_read = 0
        self.timeouts = []
        self.on_send = None  # hook for tests

    def send(self, request, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        if self.on_send:
            self.on_send()
        # Read the body like http.client would, in blocks.
        data = request.body
        body = b""
        while True:
            block = data.read(65536)
            if not block:
                break
            self.max_read = max(self.max_read, len(block))
            body += block
        assert len(body) == len(data)
        boundary = request.headers["Content-Type"].split("boundary=")[1].encode()
        part = body.split(b"--" + boundary)[1]
        content = part.split(b"\r\n\r\n", 1)[1][:-2]
        self.drive.uploaded[request.url] = content
        r = Response()
        r.status_code = 200
        r.url = request.url
        r.request = request
        r._content = json.dumps(
            {"singleFile": {"fileChecksum": "x", "wrappingKey": "y",
                            "referenceChecksum": "z", "size": len(content),
                            "receipt": "r", "url": request.url}}
        ).encode()
        return r

    def close(self):
        pass


class FakeSession(requests.Session):
    def __init__(self, drive):
        super().__init__()
        self.adapter = FakeUploadAdapter(drive)
        self.mount("https://", self.adapter)

    def request(self, *args, **kwargs):
        raise AssertionError("the upload body must not go through the shared session")


class FakeDrive:
    def __init__(self):
        self.nodes = {ROOT: {"drivewsid": ROOT, "docwsid": "root", "zone": "com.apple.CloudDocs",
                             "type": "FOLDER", "name": "", "items": []}}
        self.contents = {}
        self.uploaded = {}
        self.session = FakeSession(self)
        self.counter = 0
        self.params = {"dsid": "1"}

    def _get_token_from_cookie(self):
        return {"token": "T"}

    @property
    def root(self):
        return DriveNode(self, dict(self.nodes[ROOT]))

    def get_node_data(self, node_id, share_id=None):
        n = self.nodes[node_id]
        import copy
        return copy.deepcopy({**n, "items": [{k: v for k, v in self.nodes[c].items() if k != "items"} for c in n["items"]]})

    def create_folders(self, parent, name):
        self.counter += 1
        fid = f"FOLDER::com.apple.CloudDocs::f{self.counter}"
        self.nodes[fid] = {"drivewsid": fid, "docwsid": f"f{self.counter}", "zone": "com.apple.CloudDocs",
                           "type": "FOLDER", "name": name, "etag": "e", "items": []}
        self.nodes[parent]["items"].append(fid)

    def _get_upload_contentws_url(self, file_object, zone="com.apple.CloudDocs"):
        # pyicloud up to 2026.10: adds the token to the shared params in place.
        self.params.update(self._get_token_from_cookie())
        assert "/" not in file_object.name
        self.counter += 1
        return f"doc{self.counter}", f"https://upload/{self.counter}"

    def _update_contentws(self, folder_id, info, document_id, file_object, zone="x", **kw):
        # Apple needs the upload token on this request, too.
        assert self.params.get("token") == "T", "update without upload token"
        return self._store(folder_id, info, document_id, file_object, zone)

    def _store(self, folder_id, info, document_id, file_object, zone):
        name = os.path.basename(file_object.name)
        base, ext = name.rsplit(".", 1)
        fid = f"FILE::com.apple.CloudDocs::{document_id}"
        self.contents[fid] = self.uploaded[info["url"]]
        self.nodes[fid] = {"drivewsid": fid, "docwsid": document_id, "zone": zone, "type": "FILE",
                           "name": base, "extension": ext, "etag": "e", "size": len(self.contents[fid])}
        parent = next(k for k, v in self.nodes.items() if v.get("docwsid") == folder_id)
        self.nodes[parent]["items"].append(fid)

    def _raise_if_error(self, r):
        assert r.ok

    def get_file(self, file_id, zone="x", **kw):
        fid = f"FILE::com.apple.CloudDocs::{file_id}"
        r = Response()
        r.status_code = 200
        r.raw = io.BytesIO(self.contents[fid])
        if not kw.get("stream"):
            r._content = self.contents[fid]
        return r

    def delete_items(self, node_id, etag):
        for n in self.nodes.values():
            if node_id in n.get("items", []):
                n["items"].remove(node_id)
        del self.nodes[node_id]


class FakeDriveWithRequestParams(FakeDrive):
    """pyicloud 2026.12 and later: no change to the shared params; send_file
    passes one parameter snapshot with the token to both helpers."""

    def _get_upload_contentws_url(self, file_object, zone="com.apple.CloudDocs",
                                  request_params=None):
        params = dict(self.params if request_params is None else request_params)
        if request_params is None:
            params.update(self._get_token_from_cookie())
        assert "/" not in file_object.name
        self.counter += 1
        return f"doc{self.counter}", f"https://upload/{self.counter}"

    def _update_contentws(self, folder_id, info, document_id, file_object,
                          zone="x", request_params=None, **kw):
        params = self.params if request_params is None else request_params
        assert params.get("token") == "T", "update without upload token"
        assert "token" not in self.params, "shared params were changed"
        return self._store(folder_id, info, document_id, file_object, zone)


def make_backup(size):
    return AgentBackup(
        addons=[], backup_id="abc123", date="2026-12-21T03:00:00+01:00", database_included=True,
        extra_metadata={}, folders=[], homeassistant_included=True, homeassistant_version="2026.2.3",
        name="Automatic backup 2026.2.3", protected=False, size=size,
    )


@pytest.mark.asyncio
async def test_agent_roundtrip():
    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive = FakeDrive()
        service = SimpleNamespace(drive=drive)
        client = api.ICloudBackupClient(service, "Home Assistant Backups")
        await hass.async_add_executor_job(client.ensure_folder)
        await hass.async_add_executor_job(client.ensure_folder)  # idempotent
        assert len(drive.nodes[ROOT]["items"]) == 1

        reauth = []
        entry = SimpleNamespace(runtime_data=client, title="iCloud Drive (a@b.c)", entry_id="e1",
                                async_start_reauth=lambda h: reauth.append(1))
        agent = ICloudBackupAgent(hass, entry)

        payload = os.urandom(3 * 1024 * 1024 + 17)
        backup = make_backup(len(payload))

        async def open_stream():
            async def gen():
                for i in range(0, len(payload), 100_000):
                    yield payload[i:i + 100_000]
            return gen()

        progress = []
        await agent.async_upload_backup(open_stream=open_stream, backup=backup,
                                        on_progress=lambda **kw: progress.append(kw["bytes_uploaded"]))
        await asyncio.sleep(0.1)
        # File bytes (no multipart overhead), throttled: first block and the end.
        assert progress[-1] == len(payload)
        assert all(0 < p <= len(payload) for p in progress)
        assert len(progress) <= 3
        assert drive.session.adapter.max_read <= 65536  # streamed, not one big read

        backups = await agent.async_list_backups()
        assert [b.backup_id for b in backups] == ["abc123"]
        assert (await agent.async_get_backup("abc123")).size == len(payload)

        stream = await agent.async_download_backup("abc123")
        data = b"".join([c async for c in stream])
        assert data == payload

        with pytest.raises(BackupNotFound):
            await agent.async_get_backup("nope")

        await agent.async_delete_backup("abc123")
        assert await agent.async_list_backups() == []
        folder = drive.nodes[drive.nodes[ROOT]["items"][0]]
        assert folder["items"] == []
        assert not reauth
        await hass.async_stop(force=True)


def test_fallback_upload_without_private_helpers():
    drive = FakeDrive()
    calls = []

    class Folder:
        data = {"zone": "z", "docwsid": "d"}

        def upload(self, f):
            calls.append((f.name, f.read()))

    client = api.ICloudBackupClient(SimpleNamespace(drive=SimpleNamespace(session=None)), "x")
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(b"hello")
    with patch.object(client, "_folder", return_value=Folder()):
        client.upload_file(tmp.name, "b.tar")
    assert calls == [("b.tar", b"hello")]
    os.remove(tmp.name)


class FakeDownload:
    def __init__(self, chunks, error=None):
        self.chunks = list(chunks)
        self.error = error
        self.closed = False

    def read_chunk(self):
        if self.chunks:
            return self.chunks.pop(0)
        if self.error:
            raise self.error
        return None

    def close(self):
        self.closed = True


async def _agent_with_download(hass, download):
    client = SimpleNamespace(open_download=lambda name: download)
    entry = SimpleNamespace(runtime_data=client, title="t", entry_id="e1",
                            async_start_reauth=lambda h: None)
    agent = ICloudBackupAgent(hass, entry)

    async def find(backup_id):
        return make_backup(3), "meta"

    agent._find_backup = find
    return agent


@pytest.mark.asyncio
async def test_download_error_while_streaming_is_translated_and_closed():
    from requests.exceptions import ChunkedEncodingError

    from homeassistant.components.backup import BackupAgentError

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        download = FakeDownload([b"abc"], error=ChunkedEncodingError("cut"))
        agent = await _agent_with_download(hass, download)
        stream = await agent.async_download_backup("abc123")
        received = []
        with pytest.raises(BackupAgentError):
            async for chunk in stream:
                received.append(chunk)
        assert received == [b"abc"]
        assert download.closed
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_download_closed_when_consumer_stops_early():
    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        download = FakeDownload([b"a", b"b", b"c"])
        agent = await _agent_with_download(hass, download)
        stream = await agent.async_download_backup("abc123")
        assert await anext(stream) == b"a"
        await stream.aclose()
        assert download.closed
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_listing_reads_folder_once():
    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive = FakeDrive()
        client = api.ICloudBackupClient(SimpleNamespace(drive=drive), "HA")
        entry = SimpleNamespace(runtime_data=client, title="t", entry_id="e1",
                                async_start_reauth=lambda h: None)
        agent = ICloudBackupAgent(hass, entry)

        for i in range(5):
            backup = dataclasses.replace(make_backup(4), backup_id=f"id{i}", name=f"Backup {i}")

            async def open_stream():
                async def gen():
                    yield b"data"
                return gen()

            await agent.async_upload_backup(open_stream=open_stream, backup=backup)

        listings = []
        original = drive.get_node_data

        def counting(node_id, share_id=None):
            listings.append(node_id)
            return original(node_id, share_id)

        drive.get_node_data = counting
        backups = await agent.async_list_backups()
        assert sorted(b.backup_id for b in backups) == [f"id{i}" for i in range(5)]
        # Root and backup folder, once each - not once per backup.
        assert len(listings) == 2
        await hass.async_stop(force=True)


async def _agent_on_fake_drive(hass):
    drive = FakeDrive()
    client = api.ICloudBackupClient(SimpleNamespace(drive=drive), "HA")
    entry = SimpleNamespace(runtime_data=client, title="t", entry_id="e1",
                            async_start_reauth=lambda h: None)
    return drive, client, ICloudBackupAgent(hass, entry)


def _stream_of(payload):
    async def open_stream():
        async def gen():
            yield payload
        return gen()
    return open_stream


def _folder_files(drive):
    folder = drive.nodes[drive.nodes[ROOT]["items"][0]]
    return sorted(
        f"{drive.nodes[i]['name']}.{drive.nodes[i]['extension']}" for i in folder["items"]
    )


def _failing_upload(client, when):
    original = client.upload_file

    def upload(local_path, remote_name, on_progress=None):
        if when(remote_name):
            raise OSError("network gone")
        return original(local_path, remote_name, on_progress)

    return upload


async def _download(agent, backup_id="abc123"):
    stream = await agent.async_download_backup(backup_id)
    return b"".join([c async for c in stream])


@pytest.mark.asyncio
async def test_reupload_keeps_complete_copy_even_if_upload_would_fail():
    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        await agent.async_upload_backup(open_stream=_stream_of(b"old!"), backup=make_backup(4))
        before = _folder_files(drive)

        client.upload_file = _failing_upload(client, lambda name: True)
        opened = []

        async def open_stream():
            opened.append(True)
            return await _stream_of(b"old!")()

        await agent.async_upload_backup(open_stream=open_stream, backup=make_backup(4))
        assert opened == []  # the stream was not even read

        assert _folder_files(drive) == before
        assert await _download(agent) == b"old!"
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_incomplete_earlier_upload_is_replaced():
    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        archive, _ = suggested_filenames(make_backup(4))
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"part")
        client.upload_file(tmp.name, archive)  # archive without metadata
        os.remove(tmp.name)

        await agent.async_upload_backup(open_stream=_stream_of(b"new!"), backup=make_backup(4))

        assert len(_folder_files(drive)) == 2
        assert await _download(agent) == b"new!"
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_failed_upload_after_incomplete_copy_leaves_nothing_listed():
    from homeassistant.components.backup import BackupAgentError

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        _, meta = suggested_filenames(make_backup(4))
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(json.dumps(make_backup(4).as_dict()).encode())
        client.upload_file(tmp.name, meta)  # metadata without archive
        os.remove(tmp.name)

        client.upload_file = _failing_upload(client, lambda name: name.endswith(".tar"))
        with pytest.raises(BackupAgentError):
            await agent.async_upload_backup(open_stream=_stream_of(b"new!"), backup=make_backup(4))
        assert await agent.async_list_backups() == []
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_metadata_of_another_backup_is_not_deleted():
    from homeassistant.components.backup import BackupAgentError

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        _, meta = suggested_filenames(make_backup(4))
        other = dataclasses.replace(make_backup(4), backup_id="other")
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(json.dumps(other.as_dict()).encode())
        client.upload_file(tmp.name, meta)
        os.remove(tmp.name)

        with pytest.raises(BackupAgentError):
            await agent.async_upload_backup(open_stream=_stream_of(b"new!"), backup=make_backup(4))
        assert _folder_files(drive) == [meta]
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_archive_kept_when_metadata_arrived_despite_error():
    from homeassistant.components.backup import BackupAgentError

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        original = client.upload_file

        def stored_but_reply_lost(local_path, remote_name, on_progress=None):
            original(local_path, remote_name, on_progress)
            if remote_name.endswith(".metadata.json"):
                raise OSError("reply timed out")

        client.upload_file = stored_but_reply_lost
        with pytest.raises(BackupAgentError):
            await agent.async_upload_backup(open_stream=_stream_of(b"data"), backup=make_backup(4))

        assert len(_folder_files(drive)) == 2
        assert await _download(agent) == b"data"
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_failed_metadata_upload_removes_archive():
    from homeassistant.components.backup import BackupAgentError

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        original = client.upload_file

        def failing(local_path, remote_name, on_progress=None):
            if remote_name.endswith(".metadata.json"):
                raise OSError("network gone")
            return original(local_path, remote_name, on_progress)

        client.upload_file = failing
        with pytest.raises(BackupAgentError):
            await agent.async_upload_backup(open_stream=_stream_of(b"data"), backup=make_backup(4))

        assert _folder_files(drive) == []
        assert await agent.async_list_backups() == []
        await hass.async_stop(force=True)


def test_lock_is_free_while_upload_body_is_sent():
    import threading

    drive = FakeDrive()
    client = api.ICloudBackupClient(SimpleNamespace(drive=drive), "HA")
    lock_free = []

    def probe_from_other_thread():
        def probe():
            if client._lock.acquire(blocking=False):
                client._lock.release()
                lock_free.append(True)
            else:
                lock_free.append(False)

        t = threading.Thread(target=probe)
        t.start()
        t.join()

    drive.session.adapter.on_send = probe_from_other_thread
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(b"payload")
    try:
        client.upload_file(tmp.name, "b.tar")
    finally:
        os.remove(tmp.name)
    assert lock_free == [True]
    assert "b" in [drive.nodes[i]["name"] for i in drive.nodes]
    # A stalled connection must not block the worker thread for good.
    assert drive.session.adapter.timeouts == [api.UPLOAD_TIMEOUT]


def test_session_that_cannot_be_isolated_posts_under_the_lock():
    import threading

    drive = FakeDrive()
    client = api.ICloudBackupClient(SimpleNamespace(drive=drive), "HA")
    adapter = drive.session.adapter
    lock_free = []
    timeouts = []

    class PlainSession:
        """Not a requests.Session."""

        def post(self, url, data=None, headers=None, timeout=None):
            timeouts.append(timeout)
            t = threading.Thread(target=lambda: lock_free.append(
                client._lock.acquire(blocking=False) and (client._lock.release() or True)))
            t.start()
            t.join()
            request = SimpleNamespace(body=data, headers=headers, url=url)
            return adapter.send(request)

    drive.session = PlainSession()
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(b"payload")
    try:
        client.upload_file(tmp.name, "b.tar")
    finally:
        os.remove(tmp.name)
    assert lock_free == [False]
    assert timeouts == [api.UPLOAD_TIMEOUT]


def test_upload_body_bypasses_shared_session_state():
    import http.client

    import requests
    from requests.adapters import BaseAdapter

    class BookkeepingSession(requests.Session):
        """Stands in for PyiCloudSession, which persists files in request()."""

        def request(self, *args, **kwargs):
            raise AssertionError("upload body must not go through request()")

    class SetCookieAdapter(BaseAdapter):
        """Answers like the upload server would if it set a cookie."""

        def __init__(self):
            super().__init__()
            self.last_request = None
            self.closed = False

        def send(self, request, **kwargs):
            body = request.body
            while body.read(65536):
                pass
            self.last_request = request
            msg = http.client.HTTPMessage()
            msg["Set-Cookie"] = "FROM_UPLOAD=1; Path=/"
            response = Response()
            response.status_code = 200
            response._content = b'{"ok": true}'
            response.url = request.url
            response.request = request
            # requests reads Set-Cookie for the session's jar from here.
            response.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=msg))
            return response

        def close(self):
            self.closed = True

    session = BookkeepingSession()
    adapter = SetCookieAdapter()
    session.mount("https://", adapter)
    session.cookies.set("X-APPLE-WEBAUTH-TOKEN", "t")

    body = api._MultipartBody(io.BytesIO(b"abc"), "f", "f.tar", 3)
    upload = api._isolated_session(session)
    response = api._post_isolated(
        upload, "https://upload/1", data=body, headers={"Content-Type": body.content_type}
    )
    assert response.json() == {"ok": True}
    sent = adapter.last_request
    assert "X-APPLE-WEBAUTH-TOKEN=t" in sent.headers["Cookie"]
    assert sent.headers["Content-Type"].startswith("multipart/form-data")
    # Cookies from the reply must not reach the shared (pyicloud) cookie jar,
    # and the shared adapter must be neither closed nor removed.
    assert "FROM_UPLOAD" not in session.cookies
    assert session.adapters["https://"] is adapter and not adapter.closed


@pytest.mark.asyncio
async def test_temp_file_lives_in_tmp_backups_and_is_removed():
    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        seen = []
        original = client.upload_file

        def recording(local_path, remote_name, on_progress=None):
            seen.append(os.path.dirname(local_path))
            assert os.path.exists(local_path)
            return original(local_path, remote_name, on_progress)

        client.upload_file = recording
        await agent.async_upload_backup(open_stream=_stream_of(b"data"), backup=make_backup(4))

        temp_dir = os.path.join(cfg, "tmp_backups")
        assert seen == [temp_dir, temp_dir]  # archive and metadata
        assert os.listdir(temp_dir) == []
        await hass.async_stop(force=True)


def test_remove_stale_temp_files():
    import time

    from custom_components.icloud_backup.temp import remove_stale_temp_files

    with tempfile.TemporaryDirectory() as d:
        old_ours = os.path.join(d, "icloud_backup_old.tar")
        new_ours = os.path.join(d, "icloud_backup_new.tar")
        old_foreign = os.path.join(d, "abc123.tar")  # Home Assistant's own
        for path in (old_ours, new_ours, old_foreign):
            open(path, "wb").close()
        two_days_ago = time.time() - 2 * 24 * 3600
        os.utime(old_ours, (two_days_ago, two_days_ago))
        os.utime(old_foreign, (two_days_ago, two_days_ago))

        remove_stale_temp_files(d)
        assert sorted(os.listdir(d)) == ["abc123.tar", "icloud_backup_new.tar"]

    remove_stale_temp_files("/nonexistent/icloud_backup_test")  # no error
    with tempfile.NamedTemporaryFile() as not_a_dir:
        remove_stale_temp_files(not_a_dir.name)  # NotADirectoryError is logged, not raised


def test_progress_reports_file_bytes_and_total():
    reports = []
    body = api._MultipartBody(io.BytesIO(b"x" * 1000), "f", "f.tar", 1000,
                              on_progress=lambda sent, total: reports.append((sent, total)))
    while body.read(300):
        pass
    assert reports[-1] == (1000, 1000)
    assert all(total == 1000 and 0 <= sent <= 1000 for sent, total in reports)


@pytest.mark.asyncio
async def test_last_progress_report_is_not_throttled_when_sizes_differ():
    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        progress = []
        payload = os.urandom(300_000)  # several 64 KiB blocks, sent within one second
        # backup.size is larger than what the stream delivers
        await agent.async_upload_backup(open_stream=_stream_of(payload), backup=make_backup(10**6),
                                        on_progress=lambda **kw: progress.append(kw["bytes_uploaded"]))
        await asyncio.sleep(0.05)
        assert progress[-1] == len(payload)
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_copy_with_other_encryption_is_kept():
    from homeassistant.components.backup import BackupAgentError

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        await agent.async_upload_backup(open_stream=_stream_of(b"old!"), backup=make_backup(4))
        before = _folder_files(drive)

        encrypted = dataclasses.replace(make_backup(4), protected=True)
        with pytest.raises(BackupAgentError, match="different encryption"):
            await agent.async_upload_backup(open_stream=_stream_of(b"enc!"), backup=encrypted)

        assert _folder_files(drive) == before
        assert await _download(agent) == b"old!"
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_cancel_during_metadata_upload_keeps_archive():
    import threading

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        original = client.upload_file
        meta_started = threading.Event()
        release = threading.Event()
        worker_done = threading.Event()

        def slow_metadata(local_path, remote_name, on_progress=None):
            if not remote_name.endswith(".metadata.json"):
                return original(local_path, remote_name, on_progress)
            # Open the file before blocking, like the real upload does.
            with open(local_path, "rb") as fh:
                content = fh.read()
            meta_started.set()
            release.wait(5)
            # The worker thread finishes after the task was cancelled.
            with tempfile.NamedTemporaryFile(delete=False) as tmp:
                tmp.write(content)
            try:
                original(tmp.name, remote_name, on_progress)
            finally:
                os.remove(tmp.name)
                worker_done.set()

        client.upload_file = slow_metadata
        task = hass.async_create_task(
            agent.async_upload_backup(open_stream=_stream_of(b"data"), backup=make_backup(4))
        )
        while not meta_started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # The old worker thread still runs. A new upload of the same backup -
        # even through a new agent, as after a reload - must not start.
        from homeassistant.components.backup import BackupAgentError

        new_agent = ICloudBackupAgent(hass, agent._entry)
        with pytest.raises(BackupAgentError, match="still running"):
            await new_agent.async_upload_backup(
                open_stream=_stream_of(b"data"), backup=make_backup(4)
            )

        release.set()
        while not worker_done.is_set():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # let the done callback run

        # Archive and metadata both arrived: a complete, restorable backup.
        assert len(_folder_files(drive)) == 2
        assert await _download(agent) == b"data"

        # Once the old thread is done, uploading again is allowed (and finds
        # the complete copy).
        client.upload_file = original
        await new_agent.async_upload_backup(open_stream=_stream_of(b"data"), backup=make_backup(4))
        assert len(_folder_files(drive)) == 2
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_concurrent_upload_of_same_backup_is_refused():
    import threading

    from homeassistant.components.backup import BackupAgentError

    with tempfile.TemporaryDirectory() as cfg:
        hass = HomeAssistant(cfg)
        drive, client, agent = await _agent_on_fake_drive(hass)
        original = client.upload_file
        started = threading.Event()
        release = threading.Event()

        def slow(local_path, remote_name, on_progress=None):
            started.set()
            release.wait(5)
            return original(local_path, remote_name, on_progress)

        client.upload_file = slow
        first = hass.async_create_task(
            agent.async_upload_backup(open_stream=_stream_of(b"data"), backup=make_backup(4))
        )
        while not started.is_set():
            await asyncio.sleep(0.01)
        with pytest.raises(BackupAgentError, match="still running"):
            await agent.async_upload_backup(open_stream=_stream_of(b"data"), backup=make_backup(4))

        # Another backup is not affected.
        other = dataclasses.replace(make_backup(4), backup_id="other", name="Other")
        client.upload_file = original
        await agent.async_upload_backup(open_stream=_stream_of(b"x"), backup=other)

        release.set()
        await first
        assert sorted(b.backup_id for b in await agent.async_list_backups()) == ["abc123", "other"]
        assert DATA_RUNNING_UPLOADS not in hass.data or hass.data[DATA_RUNNING_UPLOADS] == {}
        await hass.async_stop(force=True)


def test_multipart_names_are_quoted():
    body = api._MultipartBody(io.BytesIO(b"abc"), 'my "best".tar', 'my "best".tar', 3)
    data = body.read()
    head = data.split(b"\r\n\r\n", 1)[0].decode()
    assert 'filename="my %22best%22.tar"' in head
    assert len(data) == len(body)


def _upload_and_read_back(drive):
    client = api.ICloudBackupClient(SimpleNamespace(drive=drive), "HA")
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(b"payload")
    try:
        client.upload_file(tmp.name, "b.tar")
    finally:
        os.remove(tmp.name)
    download = client.open_download("b.tar")
    try:
        return download.read_chunk()
    finally:
        download.close()


def test_streaming_upload_with_request_params_helpers():
    drive = FakeDriveWithRequestParams()
    assert _upload_and_read_back(drive) == b"payload"
    assert drive.session.adapter.timeouts == [api.UPLOAD_TIMEOUT]  # streamed, not fallback


def test_streaming_upload_with_legacy_helpers():
    drive = FakeDrive()
    assert _upload_and_read_back(drive) == b"payload"
    assert drive.session.adapter.timeouts == [api.UPLOAD_TIMEOUT]


def test_mixed_helper_signatures_use_pyicloud_upload():
    class Mixed(FakeDriveWithRequestParams):
        def _update_contentws(self, folder_id, info, document_id, file_object, zone="x", **kw):
            raise AssertionError("must not be called")

    drive = Mixed()
    client = api.ICloudBackupClient(SimpleNamespace(drive=drive), "HA")
    calls = []

    class Folder:
        data = {"zone": "z", "docwsid": "d"}

        def upload(self, f):
            calls.append(f.read())

    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(b"hello")
    try:
        with patch.object(client, "_folder", return_value=Folder()):
            client.upload_file(tmp.name, "b.tar")
    finally:
        os.remove(tmp.name)
    assert calls == [b"hello"]
    assert drive.session.adapter.timeouts == []
