"""Tests for the sensor platform."""

from __future__ import annotations

from homeassistant.core import HomeAssistant, State
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

from .conftest import setup_integration


async def test_cell_attributes(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Cell details are exposed as attributes."""
    await setup_integration(hass, mock_entry)
    state = hass.states.get("sensor.bms_1_cells_average_voltage")
    assert state.state == "3.3"
    assert len(state.attributes["cell_voltages"]) == 4
    assert state.attributes["cell_voltages"][0]["m"] == 1
    assert len(state.attributes["cell_voltages"][0]["v"]) == 16
    assert "cell_temps" in hass.states.get("sensor.bms_1_cells_average_temperature").attributes
    assert hass.states.get("sensor.bms_1_cells_balancing").attributes["cell_balancing"][0]["b"][:3] == [1, 0, 1]
    assert hass.states.get("sensor.log_entries").attributes["log"] is not None
    assert hass.states.get("sensor.bms_1_cells_voltage_delta").state == "6"


async def test_restore_cell_voltage_history(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The min/max cell voltage history survives a restart."""
    cells = [{"m": m, "v": [3400] * 16} for m in range(1, 5)]
    mock_restore_cache(
        hass,
        [
            State("sensor.bms_1_max_history_cell_voltage", "3.4", {"cell_voltages": cells}),
            State("sensor.bms_1_min_history_cell_voltage", "3.1", {"cell_voltages": [{"m": 1, "v": [3100]}]}),
        ],
    )
    await setup_integration(hass, mock_entry)

    state = hass.states.get("sensor.bms_1_max_history_cell_voltage")
    assert state.state == "3.4"
    assert state.attributes["cell_voltages"][0]["v"][0] == 3400
    # min history: restored value is lower than the current minimum
    assert hass.states.get("sensor.bms_1_min_history_cell_voltage").state == "3.1"


async def test_non_numeric_value_is_unknown(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Invalid values of numeric sensors do not raise errors."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator.data["soc"] = "NA"
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.state_of_charge").state == "unknown"
