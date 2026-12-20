"""Default timeouts for all requests that pyicloud sends."""

import os
import sys
import tempfile
from unittest.mock import patch

import requests
from requests import Response
from requests.adapters import HTTPAdapter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from custom_components.icloud_backup import api  # noqa: E402


def _capture_send():
    """Patch HTTPAdapter.send (the network layer) and record the timeouts."""
    seen = []

    def send(self, request, stream=False, timeout=None, **kwargs):
        seen.append(timeout)
        response = Response()
        response.status_code = 200
        response._content = b"{}"
        response.request = request
        response.url = request.url
        return response

    return seen, patch.object(HTTPAdapter, "send", send)


def test_requests_without_timeout_get_the_default():
    session = requests.Session()
    api.install_default_timeout(session)
    seen, patcher = _capture_send()
    with patcher:
        session.get("https://example.invalid/a")
        session.post("http://example.invalid/b", data=b"x")
        session.get("https://example.invalid/c", timeout=5)
        session.get("https://example.invalid/d", timeout=api.UPLOAD_TIMEOUT)
    assert seen == [api.DEFAULT_TIMEOUT, api.DEFAULT_TIMEOUT, 5, api.UPLOAD_TIMEOUT]


def test_isolated_upload_session_keeps_its_own_timeout():
    session = requests.Session()
    api.install_default_timeout(session)
    upload = api._isolated_session(session)
    seen, patcher = _capture_send()
    with patcher:
        api._post_isolated(upload, "https://example.invalid/u", data=b"x",
                           timeout=api.UPLOAD_TIMEOUT)
    assert seen == [api.UPLOAD_TIMEOUT]
    assert isinstance(session.adapters["https://"], api._DefaultTimeoutAdapter)


def test_unexpected_adapter_is_kept():
    class Special(HTTPAdapter):
        pass

    session = requests.Session()
    special = Special()
    session.mount("https://", special)
    api.install_default_timeout(session)
    assert session.adapters["https://"] is special
    assert isinstance(session.adapters["http://"], api._DefaultTimeoutAdapter)


def test_create_service_installs_timeout_before_login():
    from pyicloud import PyiCloudService

    calls = []

    def fake_authenticate(self, force_refresh=False, service=None, pause_2fa=None):
        calls.append({
            "adapter": type(self.session.adapters["https://"]),
            "pause_2fa": pause_2fa,
        })

    with tempfile.TemporaryDirectory() as session_dir, \
            patch.object(PyiCloudService, "authenticate", fake_authenticate):
        service = api.create_service("a@example.com", "pw", session_dir)

    assert calls == [{"adapter": api._DefaultTimeoutAdapter, "pause_2fa": False}]
    assert isinstance(service.session.adapters["http://"], api._DefaultTimeoutAdapter)
