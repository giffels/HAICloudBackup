"""Config flow for iCloud Drive Backup."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from pyicloud import PyiCloudService
from pyicloud.exceptions import (
    PyiCloudException,
    PyiCloudFailedLoginException,
    PyiCloudServiceNotActivatedException,
)
from requests.exceptions import RequestException
import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import session_dir
from .api import ICloudBackupClient, create_service, needs_verification
from .const import CONF_FOLDER, CONF_VERIFICATION_CODE, DEFAULT_FOLDER, DOMAIN

_LOGGER = logging.getLogger(__name__)

_PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class ICloudBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the setup of iCloud Drive Backup."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._data: dict[str, Any] = {}
        self._service: PyiCloudService | None = None

    # ------------------------------------------------------------- user setup

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for Apple ID, password and folder name."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_USERNAME] = user_input[CONF_USERNAME].strip().lower()
            await self.async_set_unique_id(user_input[CONF_USERNAME])
            self._abort_if_unique_id_configured()
            self._data = user_input
            errors = await self._async_login()
            if not errors:
                return await self._async_after_login()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME, default=self._data.get(CONF_USERNAME, "")
                ): str,
                vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR,
                vol.Required(
                    CONF_FOLDER, default=self._data.get(CONF_FOLDER, DEFAULT_FOLDER)
                ): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    # ---------------------------------------------------------------- reauth

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication (password changed or 2FA expired)."""
        self._data = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password again."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data[CONF_PASSWORD] = user_input[CONF_PASSWORD]
            errors = await self._async_login()
            if not errors:
                return await self._async_after_login()

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): _PASSWORD_SELECTOR}),
            description_placeholders={"username": self._data[CONF_USERNAME]},
            errors=errors,
        )

    # ------------------------------------------------------------------- 2FA

    async def async_step_verification_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the 6-digit code Apple sent to a trusted device."""
        assert self._service is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            code = str(user_input[CONF_VERIFICATION_CODE]).strip()
            try:
                valid = await self.hass.async_add_executor_job(
                    self._service.validate_2fa_code, code
                )
            except (PyiCloudException, RequestException):
                _LOGGER.exception("Error while validating the verification code")
                valid = False
            if valid and not self._service.is_trusted_session:
                await self.hass.async_add_executor_job(self._service.trust_session)
            if valid:
                return await self._async_finish()
            errors["base"] = "invalid_code"

        return self.async_show_form(
            step_id="verification_code",
            data_schema=vol.Schema({vol.Required(CONF_VERIFICATION_CODE): str}),
            errors=errors,
        )

    # --------------------------------------------------------------- helpers

    async def _async_login(self) -> dict[str, str]:
        """Log in; return form errors (empty on success)."""
        try:
            self._service = await self.hass.async_add_executor_job(
                create_service,
                self._data[CONF_USERNAME],
                self._data[CONF_PASSWORD],
                session_dir(self.hass),
            )
        except PyiCloudFailedLoginException:
            return {"base": "invalid_auth"}
        except (PyiCloudException, RequestException):
            _LOGGER.exception("Could not connect to iCloud")
            return {"base": "cannot_connect"}
        return {}

    async def _async_after_login(self) -> ConfigFlowResult:
        assert self._service is not None
        if self._service.requires_2fa:
            return await self.async_step_verification_code()
        if needs_verification(self._service):
            # Very old accounts with two-step verification (not 2FA).
            return self.async_abort(reason="two_step_not_supported")
        return await self._async_finish()

    async def _async_finish(self) -> ConfigFlowResult:
        """Check Drive access, then create or update the entry."""
        assert self._service is not None
        client = ICloudBackupClient(
            self._service, self._data.get(CONF_FOLDER, DEFAULT_FOLDER)
        )
        try:
            await self.hass.async_add_executor_job(client.ensure_folder)
        except PyiCloudServiceNotActivatedException:
            return self.async_abort(reason="drive_not_available")
        except (PyiCloudException, RequestException, OSError, KeyError):
            _LOGGER.exception("Could not access iCloud Drive")
            return self.async_abort(reason="drive_not_available")

        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data=self._data
            )
        return self.async_create_entry(
            title=f"iCloud Drive ({self._data[CONF_USERNAME]})", data=self._data
        )
