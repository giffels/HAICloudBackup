"""Config flow and setup tests (run with pytest-homeassistant-custom-component)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pyicloud.exceptions import PyiCloudFailedLoginException

from homeassistant import config_entries
from homeassistant.components.backup import DOMAIN as BACKUP_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component

from custom_components.icloud_backup.const import CONF_FOLDER, DOMAIN

from pytest_homeassistant_custom_component.common import MockConfigEntry

USER_INPUT = {CONF_USERNAME: " Me@Example.com ", CONF_PASSWORD: "pw", CONF_FOLDER: "HA"}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _service(needs_2fa=False):
    svc = MagicMock()
    svc.requires_2fa = needs_2fa
    svc.requires_2sa = needs_2fa
    svc.is_trusted_session = not needs_2fa
    return svc


async def _fake_setup(hass, entry):
    entry.runtime_data = MagicMock()
    return True


async def test_user_flow_with_2fa(hass: HomeAssistant) -> None:
    svc = _service(needs_2fa=True)

    def validate(code):
        svc.requires_2fa = svc.requires_2sa = False
        return code == "123456"

    svc.validate_2fa_code.side_effect = validate
    with (
        patch("custom_components.icloud_backup.config_flow.create_service", return_value=svc),
        patch("custom_components.icloud_backup.config_flow.ICloudBackupClient") as client,
        patch("custom_components.icloud_backup.async_setup_entry", side_effect=_fake_setup),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(USER_INPUT))
        assert result["step_id"] == "verification_code"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"verification_code": "000000"}
        )
        assert result["errors"] == {"base": "invalid_code"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"verification_code": "123456"}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"][CONF_USERNAME] == "me@example.com"
        assert result["title"] == "iCloud Drive (me@example.com)"
        client.return_value.ensure_folder.assert_called_once()


async def test_user_flow_invalid_auth(hass: HomeAssistant) -> None:
    with patch(
        "custom_components.icloud_backup.config_flow.create_service",
        side_effect=PyiCloudFailedLoginException("bad"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], dict(USER_INPUT))
    assert result["errors"] == {"base": "invalid_auth"}


async def test_setup_registers_agent_and_reauth(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="me@example.com", title="iCloud Drive (me@example.com)",
        data={CONF_USERNAME: "me@example.com", CONF_PASSWORD: "pw", CONF_FOLDER: "HA"},
    )
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, BACKUP_DOMAIN, {})
    with (
        patch("custom_components.icloud_backup.create_service", return_value=_service()),
        patch("custom_components.icloud_backup.ICloudBackupClient"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    manager = hass.data["backup"].manager if hasattr(hass.data["backup"], "manager") else hass.data["backup"]
    assert f"{DOMAIN}.{entry.entry_id}" in manager.backup_agents

    # Expired 2FA session -> reauth flow is started
    entry2 = MockConfigEntry(
        domain=DOMAIN, unique_id="you@example.com", title="x",
        data={CONF_USERNAME: "you@example.com", CONF_PASSWORD: "pw", CONF_FOLDER: "HA"},
    )
    entry2.add_to_hass(hass)
    with patch("custom_components.icloud_backup.create_service", return_value=_service(needs_2fa=True)):
        await hass.config_entries.async_setup(entry2.entry_id)
        await hass.async_block_till_done()
    assert entry2.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)
