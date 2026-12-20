"""Tests for the options flow and the recorder option."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import async_get_platforms
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import get_state, setup_integration

DOMAIN = "byd_battery_box"
OPTIONS = {
    "scan_interval": 20,
    "bms_scan_interval": 300,
    "log_scan_interval": 900,
    "record_cell_details": True,
}


def _entity(hass: HomeAssistant, entity_id: str) -> Entity:
    for platform in async_get_platforms(hass, DOMAIN):
        if entity_id in platform.entities:
            return platform.entities[entity_id]
    raise AssertionError(entity_id)


async def test_options_flow(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Options are stored and applied after the automatic reload."""
    await setup_integration(hass, mock_entry)
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    # current values from the entry data are suggested
    schema = result["data_schema"]
    assert schema is not None
    schema_keys = {str(k): k for k in schema.schema}
    assert schema_keys["scan_interval"].description["suggested_value"] == 30

    result = await hass.config_entries.options.async_configure(result["flow_id"], OPTIONS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert mock_entry.options == OPTIONS
    assert mock_entry.runtime_data.update_interval == timedelta(seconds=20)


async def test_options_flow_invalid(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Too short intervals are rejected."""
    await setup_integration(hass, mock_entry)
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**OPTIONS, "scan_interval": 1, "log_scan_interval": 10})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        "scan_interval": "scan_interval_too_short",
        "log_scan_interval": "log_scan_interval_too_short",
    }


async def test_cell_details_recorded_by_default(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Existing installations keep recording the cell details (no change)."""
    await setup_integration(hass, mock_entry)
    entity = _entity(hass, "sensor.byd_battery_box_battery_management_system_1_cells_average_voltage")
    assert "cell_voltages" not in entity._state_info["unrecorded_attributes"]


async def test_cell_details_not_recorded_when_disabled(hass: HomeAssistant) -> None:
    """The cell details can be excluded from the recorder."""
    from . import fake_byd
    from .conftest import ENTRY_DATA

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="BYD Battery Box",
        data={**ENTRY_DATA, "serial": fake_byd.SERIAL},
        options={**OPTIONS, "record_cell_details": False},
        version=2,
        minor_version=1,
    )
    entry.add_to_hass(hass)
    await setup_integration(hass, entry)
    entity = _entity(hass, "sensor.byd_battery_box_battery_management_system_1_cells_average_voltage")
    unrecorded = entity._state_info["unrecorded_attributes"]
    assert {"cell_voltages", "cell_voltages_max_history", "log"} <= unrecorded
    # still part of the current state
    assert "cell_voltages" in get_state(hass, "sensor.byd_battery_box_battery_management_system_1_cells_average_voltage").attributes
