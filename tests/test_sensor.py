"""Tests for the sensor platform."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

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
