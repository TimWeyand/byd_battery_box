"""Config flow for the BYD Battery Box integration."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .bydboxclient import BydBoxClient
from .const import (
    CONF_BMS_SCAN_INTERVAL,
    CONF_LEGACY_IDS,
    CONF_LOG_SCAN_INTERVAL,
    CONF_RECORD_CELL_DETAILS,
    CONF_SERIAL,
    CONF_UNIT_ID,
    DEFAULT_BMS_SCAN_INTERVAL,
    DEFAULT_LOG_SCAN_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DEFAULT_RECORD_CELL_DETAILS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_UNIT_ID,
    DOMAIN,
    MIN_BMS_SCAN_INTERVAL,
    MIN_LOG_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    MODBUS_TIMEOUT,
)
from .extmodbusclient import BydBoxError, modbus_params

_LOGGER = logging.getLogger(__name__)

DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
        vol.Required(CONF_UNIT_ID, default=DEFAULT_UNIT_ID): int,
        vol.Optional(CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL): int,
        vol.Optional(CONF_BMS_SCAN_INTERVAL, default=DEFAULT_BMS_SCAN_INTERVAL): int,
        vol.Optional(CONF_LOG_SCAN_INTERVAL, default=DEFAULT_LOG_SCAN_INTERVAL): int,
    }
)


RECONFIGURE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_PORT): int,
        vol.Required(CONF_UNIT_ID): int,
    }
)

OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_SCAN_INTERVAL): int,
        vol.Required(CONF_BMS_SCAN_INTERVAL): int,
        vol.Required(CONF_LOG_SCAN_INTERVAL): int,
        vol.Required(CONF_RECORD_CELL_DETAILS): bool,
    }
)


class CannotConnect(Exception):
    """Error to indicate we cannot connect."""


def validate_settings(data: dict[str, Any]) -> dict[str, str]:
    """Validate the user input without connecting, return form errors."""
    errors: dict[str, str] = {}
    if len(data[CONF_HOST].strip()) < 3:
        errors[CONF_HOST] = "invalid_host"
    if not 1 <= data[CONF_PORT] <= 65535:
        errors[CONF_PORT] = "invalid_port"
    return errors | validate_intervals(data)


def validate_intervals(data: dict[str, Any]) -> dict[str, str]:
    """Validate the polling intervals, return form errors."""
    errors: dict[str, str] = {}
    if data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL) < MIN_SCAN_INTERVAL:
        errors[CONF_SCAN_INTERVAL] = "scan_interval_too_short"
    if data.get(CONF_BMS_SCAN_INTERVAL, DEFAULT_BMS_SCAN_INTERVAL) < MIN_BMS_SCAN_INTERVAL:
        errors[CONF_BMS_SCAN_INTERVAL] = "bms_scan_interval_too_short"
    if data.get(CONF_LOG_SCAN_INTERVAL, DEFAULT_LOG_SCAN_INTERVAL) < MIN_LOG_SCAN_INTERVAL:
        errors[CONF_LOG_SCAN_INTERVAL] = "log_scan_interval_too_short"
    return errors


async def async_read_serial(hass: HomeAssistant, host: str, port: int, unit_id: int) -> str:
    """Connect to the battery and return its serial number.

    The temporary unit of Home Assistant closes a connection it opened when
    the check ends: BYD batteries only allow one concurrent connection. When
    the battery is already set up (reconfigure), the running connection is
    shared and dropped after the check.
    """
    try:
        async with async_get_temporary_unit(hass, modbus_params(host, port), unit_id) as unit:
            client = BydBoxClient(host=host, port=port, unit_id=unit_id, timeout=MODBUS_TIMEOUT, unit=unit)
            try:
                await client.init_data()
            finally:
                await client.disconnect()
    except (BydBoxError, HomeAssistantError) as err:  # HomeAssistantError: the battery is in use with other settings
        _LOGGER.debug("Cannot connect to %s:%s: %s", host, port, err)
        raise CannotConnect from err
    serial = client.data.get("serial")
    if not serial:
        raise CannotConnect("no serial number")
    return str(serial)


class BydBoxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for BYD Battery Box."""

    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> BydBoxOptionsFlow:
        """Return the options flow."""
        return BydBoxOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].strip()
            # entries created before 1.2 have no unique_id yet
            self._async_abort_entries_match({CONF_HOST: user_input[CONF_HOST]})
            errors = validate_settings(user_input)
            if not errors:
                try:
                    serial = await async_read_serial(self.hass, user_input[CONF_HOST], user_input[CONF_PORT], user_input[CONF_UNIT_ID])
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
                else:
                    await self.async_set_unique_id(serial)
                    self._abort_if_unique_id_configured()
                    # The first box uses the identifier scheme of 0.1.x, so the
                    # entity_ids documented in the README stay valid.
                    legacy_ids = not self._async_current_entries(include_ignore=False)
                    return self.async_create_entry(
                        title=user_input[CONF_NAME],
                        data={**user_input, CONF_SERIAL: serial, CONF_LEGACY_IDS: legacy_ids},
                    )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(DATA_SCHEMA, user_input),  # type: ignore[arg-type, unused-ignore]  # HA 2026.9+ types schemas as probatio
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the connection settings of an existing entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].strip()
            errors = {k: v for k, v in validate_settings(user_input).items() if k in (CONF_HOST, CONF_PORT)}
            if not errors:
                try:
                    serial = await async_read_serial(self.hass, user_input[CONF_HOST], user_input[CONF_PORT], user_input[CONF_UNIT_ID])
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception("Unexpected exception")
                    errors["base"] = "unknown"
                else:
                    known_serial = entry.unique_id or entry.data.get(CONF_SERIAL)
                    if known_serial is not None and known_serial != serial:
                        return self.async_abort(reason="wrong_device")
                    # BYD accepts only one connection: the entry is reloaded
                    # (connection closed) after validating the new settings.
                    return self.async_update_reload_and_abort(
                        entry,
                        unique_id=serial,
                        data_updates={**user_input, CONF_SERIAL: serial},
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(RECONFIGURE_SCHEMA, user_input or entry.data),  # type: ignore[arg-type, unused-ignore]  # HA 2026.9+ types schemas as probatio
            errors=errors,
        )


class BydBoxOptionsFlow(OptionsFlowWithReload):
    """Change the polling intervals and the recorder setting."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_intervals(user_input)
            if not errors:
                return self.async_create_entry(data=user_input)

        entry = self.config_entry
        current = {
            CONF_SCAN_INTERVAL: entry.options.get(CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
            CONF_BMS_SCAN_INTERVAL: entry.options.get(CONF_BMS_SCAN_INTERVAL, entry.data.get(CONF_BMS_SCAN_INTERVAL, DEFAULT_BMS_SCAN_INTERVAL)),
            CONF_LOG_SCAN_INTERVAL: entry.options.get(CONF_LOG_SCAN_INTERVAL, entry.data.get(CONF_LOG_SCAN_INTERVAL, DEFAULT_LOG_SCAN_INTERVAL)),
            CONF_RECORD_CELL_DETAILS: entry.options.get(CONF_RECORD_CELL_DETAILS, DEFAULT_RECORD_CELL_DETAILS),
        }
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(OPTIONS_SCHEMA, user_input or current),  # type: ignore[arg-type, unused-ignore]  # HA 2026.9+ types schemas as probatio
            errors=errors,
        )
