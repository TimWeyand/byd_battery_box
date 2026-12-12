"""Tests for the config flow."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from . import fake_byd
from .conftest import ENTRY_DATA

DOMAIN = "byd_battery_box"


async def _start(hass: HomeAssistant, data: dict[str, Any]) -> Any:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    """A successful flow creates an entry with the serial as unique_id."""
    result = await _start(hass, ENTRY_DATA)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "BYD Battery Box"
    assert result["data"]["serial"] == fake_byd.SERIAL
    assert "legacy_ids" not in result["data"]
    assert result["result"].unique_id == fake_byd.SERIAL
    assert result["result"].version == 2
    await hass.async_block_till_done()


async def test_flow_closes_its_connection(hass: HomeAssistant) -> None:
    """The check of the flow uses a temporary unit: its connection is closed afterwards (BYD accepts only one)."""
    with patch("custom_components.byd_battery_box.async_setup_entry", return_value=True):
        result = await _start(hass, ENTRY_DATA)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(fake_byd.CONNECTIONS) == 1
    assert fake_byd.CONNECTIONS[0].closed


async def test_reconfigure_shares_running_connection(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The check of a reconfiguration uses the connection of the running entry instead of a second one."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert len(fake_byd.CONNECTIONS) == 1
    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await mock_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": ENTRY_DATA["host"], "port": 8080, "unit_id": 1})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert len(fake_byd.CONNECTIONS) == 1
    assert not fake_byd.CONNECTIONS[0].closed
    assert not fake_byd.CONNECTIONS[0].connected


async def test_second_box_uses_new_identifiers(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Every new box uses the identifiers based on the serial number."""
    result = await _start(hass, {**ENTRY_DATA, "name": "Box 2", "host": "10.0.0.2"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "legacy_ids" not in result["data"]
    assert result["result"].unique_id != fake_byd.SERIAL


async def test_already_configured(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The same battery (serial) cannot be added twice."""
    fake_byd.DEVICES["battery.local"] = fake_byd.DEVICE
    result = await _start(hass, {**ENTRY_DATA, "host": "battery.local"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_already_configured_legacy_entry_without_unique_id(hass: HomeAssistant) -> None:
    """Entries of 0.1.x have no unique_id, they are matched by host."""
    MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, version=1).add_to_hass(hass)
    result = await _start(hass, ENTRY_DATA)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_cannot_connect(hass: HomeAssistant) -> None:
    """Connection errors are shown and the flow can be retried."""
    fake_byd.DEVICE.online = False
    result = await _start(hass, ENTRY_DATA)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    fake_byd.DEVICE.online = True
    result = await hass.config_entries.flow.async_configure(result["flow_id"], ENTRY_DATA)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_unknown_error(hass: HomeAssistant) -> None:
    """Unexpected errors are reported as unknown."""
    with patch(
        "custom_components.byd_battery_box.config_flow.async_read_serial",
        side_effect=RuntimeError("boom"),
    ):
        result = await _start(hass, ENTRY_DATA)
    assert result["errors"] == {"base": "unknown"}


async def test_error_in_client_is_unknown(hass: HomeAssistant) -> None:
    """A bug while reading is not shown as a connection error, the connection is still dropped."""
    with patch(
        "custom_components.byd_battery_box.config_flow.BydBoxClient.init_data",
        side_effect=RuntimeError("bug"),
    ):
        result = await _start(hass, ENTRY_DATA)
    assert result["errors"] == {"base": "unknown"}
    assert not fake_byd.CONNECTIONS[0].connected


@pytest.mark.parametrize(
    ("changes", "errors"),
    [
        ({"host": "a"}, {"host": "invalid_host"}),
        ({"port": 0}, {"port": "invalid_port"}),
        ({"scan_interval": 5}, {"scan_interval": "scan_interval_too_short"}),
        ({"bms_scan_interval": 30}, {"bms_scan_interval": "bms_scan_interval_too_short"}),
        ({"log_scan_interval": 60}, {"log_scan_interval": "log_scan_interval_too_short"}),
    ],
)
async def test_invalid_input(hass: HomeAssistant, changes: dict[str, Any], errors: dict[str, str]) -> None:
    """Invalid settings are rejected before connecting."""
    result = await _start(hass, {**ENTRY_DATA, **changes})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors
    assert fake_byd.DEVICE.requests == []


async def test_no_serial_number(hass: HomeAssistant) -> None:
    """A battery that answers without a serial number cannot be set up."""
    with patch("custom_components.byd_battery_box.config_flow.BydBoxClient.init_data", return_value=True):
        result = await _start(hass, ENTRY_DATA)
    assert result["errors"] == {"base": "cannot_connect"}
