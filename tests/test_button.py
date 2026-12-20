"""Tests for the button platform."""

from __future__ import annotations

from homeassistant.components.button.const import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button.const import SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from . import fake_byd
from .conftest import setup_integration


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_reset_history(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Reset removes the cell voltage history of all towers."""
    await setup_integration(hass, mock_entry)
    data = mock_entry.runtime_data.data
    assert "bms1_max_history_cell_voltage" in data
    await _press(hass, "button.byd_battery_box_battery_management_unit_reset_history_cell_voltage")
    assert "bms1_max_history_cell_voltage" not in data
    assert "bms2_max_history_cell_voltage" not in data


async def test_reset_history_single_tower(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The tower button only resets its own history."""
    await setup_integration(hass, mock_entry)
    data = mock_entry.runtime_data.data
    await _press(hass, "button.byd_battery_box_battery_management_system_2_reset_history_cell_voltage")
    assert "bms1_max_history_cell_voltage" in data
    assert "bms2_max_history_cell_voltage" not in data


async def test_update_log_history(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The log history button downloads the requested log pages."""
    await setup_integration(hass, mock_entry)
    fake_byd.DEVICE.requests.clear()
    await _press(hass, "button.byd_battery_box_battery_management_system_1_update_last_100_log_entries")
    log_requests = [r for r in fake_byd.DEVICE.requests if r == ("write", 0x05A0)]
    # the simulator returns only 2 entries per page, so a single page is read
    assert len(log_requests) == 1
    assert mock_entry.runtime_data._log_history_request is None


async def test_log_history_already_running(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A second download request while one is pending raises an error."""
    import pytest
    from homeassistant.exceptions import HomeAssistantError

    await setup_integration(hass, mock_entry)
    mock_entry.runtime_data.start_update_log_history(0, 5)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: "button.byd_battery_box_battery_management_unit_update_last_100_log_entries"}, blocking=True)
