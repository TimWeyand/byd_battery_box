"""Tests for the sensor platform."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

from custom_components.byd_battery_box.const import CELL_LAYOUT, CONF_CELL_LAYOUT

from . import fake_byd
from .conftest import get_state, setup_integration


async def test_cell_attributes(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Cell details are exposed as attributes."""
    await setup_integration(hass, mock_entry)
    state = get_state(hass, "sensor.byd_battery_box_battery_management_system_1_cells_average_voltage")
    assert state.state == "3.3"
    assert len(state.attributes["cell_voltages"]) == 4
    assert state.attributes["cell_voltages"][0]["m"] == 1
    assert len(state.attributes["cell_voltages"][0]["v"]) == 16
    assert "cell_temps" in get_state(hass, "sensor.byd_battery_box_battery_management_system_1_cells_average_temperature").attributes
    assert get_state(hass, "sensor.byd_battery_box_battery_management_system_1_cells_balancing").attributes["cell_balancing"][0]["b"][:3] == [1, 0, 1]
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_log_entries").attributes["log"] is not None
    assert get_state(hass, "sensor.byd_battery_box_battery_management_system_1_cells_voltage_delta").state == "6"


async def test_restore_cell_voltage_history(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The min/max cell voltage history survives a restart."""
    cells = [{"m": m, "v": [3400] * 16} for m in range(1, 5)]
    mock_restore_cache(
        hass,
        [
            State("sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage", "3.4", {"cell_voltages": cells}),
            State("sensor.byd_battery_box_battery_management_system_1_min_history_cell_voltage", "3.1", {"cell_voltages": [{"m": 1, "v": [3100]}]}),
        ],
    )
    await setup_integration(hass, mock_entry)

    state = get_state(hass, "sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage")
    assert state.state == "3.4"
    assert state.attributes["cell_voltages"][0]["v"][0] == 3400
    # min history: restored value is lower than the current minimum
    assert get_state(hass, "sensor.byd_battery_box_battery_management_system_1_min_history_cell_voltage").state == "3.1"


async def test_restore_broken_cell_history(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A broken stored history of one tower does not stop reading the towers."""
    cells = [{"m": 1, "v": [3400] * 16 + [None]}, {"m": 2, "v": [3400] * 16}]
    entity_id = "sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage"
    mock_restore_cache(hass, [State(entity_id, "3.4", {"cell_voltages": cells})])
    await setup_integration(hass, mock_entry)

    voltages = get_state(hass, entity_id).attributes["cell_voltages"]
    assert voltages[0]["v"][0] == 3297, "module 1 starts again"
    assert voltages[1]["v"][0] == 3400, "module 2 keeps its history"
    for tower in (1, 2):
        assert get_state(hass, f"sensor.byd_battery_box_battery_management_system_{tower}_state_of_charge").state == "87.0"


async def test_non_numeric_value_is_unknown(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Invalid values of numeric sensors do not raise errors."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator.data["soc"] = "NA"
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == "unknown"


async def test_display_precision(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Cell voltages keep their decimals (HA would round volts to 0 digits by default)."""
    await setup_integration(hass, mock_entry)
    registry = er.async_get(hass)
    expected = {
        "sensor.byd_battery_box_battery_management_system_1_cells_average_voltage": 3,
        "sensor.byd_battery_box_battery_management_system_1_cell_voltage_max": 3,
        "sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage": 3,
        "sensor.byd_battery_box_battery_management_unit_cell_voltage_max": 2,
        "sensor.byd_battery_box_battery_management_unit_battery_voltage": 1,
        "sensor.byd_battery_box_battery_management_unit_output_voltage": 1,
        "sensor.byd_battery_box_battery_management_unit_current": 1,
        "sensor.byd_battery_box_battery_management_system_1_cells_average_temperature": 1,
    }
    for entity_id, precision in expected.items():
        entry = registry.async_get(entity_id)
        assert entry is not None, entity_id
        assert entry.options["sensor"]["suggested_display_precision"] == precision, entity_id


async def test_display_precision_updated_on_upgrade(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Installations with the old precision of the BMU voltages get the new one, a precision set by the user stays."""
    await setup_integration(hass, mock_entry)
    registry = er.async_get(hass)
    registry.async_update_entity_options("sensor.byd_battery_box_battery_management_unit_battery_voltage", "sensor", {"suggested_display_precision": 2})
    registry.async_update_entity_options("sensor.byd_battery_box_battery_management_unit_output_voltage", "sensor", {"suggested_display_precision": 2, "display_precision": 2})
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    battery = registry.async_get("sensor.byd_battery_box_battery_management_unit_battery_voltage")
    output = registry.async_get("sensor.byd_battery_box_battery_management_unit_output_voltage")
    assert battery is not None and output is not None
    assert battery.options["sensor"]["suggested_display_precision"] == 1
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_battery_voltage").state == "405.0"
    assert output.options["sensor"]["display_precision"] == 2


def test_all_numeric_sensors_have_display_precision() -> None:
    """Without an explicit precision HA rounds by device class (volts to 0 digits)."""
    from custom_components.byd_battery_box.sensor import BMS_SENSORS, BMU_SENSORS, CONNECTION_SENSORS

    for description in (*BMU_SENSORS, *BMS_SENSORS, *CONNECTION_SENSORS):
        if description.native_unit_of_measurement is None or description.key == "connection_quality":
            continue
        assert description.suggested_display_precision is not None, description.key


async def test_hvs_cell_history_of_the_old_layout_is_reset_once(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """The per-cell history of an HVS recorded with 16 cells per module is dropped once."""
    device = fake_byd.DEVICE
    device.bat_type_id = 2  # HVS
    device.modules = 4
    device.cells = 32
    device.temps = 12
    max_id = "sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage"
    old = [{"m": m, "v": [3600] * 32} for m in range(1, 5)]
    mock_restore_cache(hass, [State(max_id, "3.6", {"cell_voltages": old})])

    await setup_integration(hass, mock_entry)
    state = get_state(hass, max_id)
    assert state.state == "3.303", "the history starts again from the current cells"
    assert state.attributes["cell_voltages"][0]["v"][0] == 3297
    assert mock_entry.data[CONF_CELL_LAYOUT] == CELL_LAYOUT
    assert "Reset the cell voltage history of BYD Battery Box" in caplog.text

    # the history of the new layout is kept from now on
    new = [{"m": m, "v": [3500] * 32} for m in range(1, 5)]
    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    mock_restore_cache(hass, [State(max_id, "3.5", {"cell_voltages": new})])
    caplog.clear()
    await setup_integration(hass, mock_entry)
    state = get_state(hass, max_id)
    assert state.state == "3.5"
    assert state.attributes["cell_voltages"][0]["v"][0] == 3500
    assert "Reset the cell voltage history" not in caplog.text


async def test_cell_history_of_other_models_is_kept(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """HVM, LVS and LVL used the right layout before: their history stays."""
    cells = [{"m": m, "v": [3400] * 16} for m in range(1, 5)]
    mock_restore_cache(hass, [State("sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage", "3.4", {"cell_voltages": cells})])
    await setup_integration(hass, mock_entry)
    assert get_state(hass, "sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage").state == "3.4"
    assert mock_entry.data[CONF_CELL_LAYOUT] == CELL_LAYOUT
    assert "Reset the cell voltage history" not in caplog.text
