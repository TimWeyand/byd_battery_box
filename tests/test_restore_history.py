"""Tests for keeping the min/max cell voltage history over reloads and restarts."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import restore_state
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_load_restore_state_from_storage,
    mock_restore_cache,
)

from custom_components.byd_battery_box.bydboxclient import BydBoxClient

from .conftest import get_state, setup_integration
from .fake_byd import FakeBydDevice

MAX_HISTORY = "sensor.bms_1_max_history_cell_voltage"
MIN_HISTORY = "sensor.bms_1_min_history_cell_voltage"


async def _setup_with_history(hass: HomeAssistant, entry: MockConfigEntry, device: FakeBydDevice) -> None:
    """Record a history of 3.097 V to 3.503 V, the battery is back at 3.3 V afterwards."""
    device.cell_mv = 3500
    await setup_integration(hass, entry)
    device.cell_mv = 3100
    coordinator = entry.runtime_data
    coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
    await coordinator.async_refresh()
    device.cell_mv = 3300


async def _fail_one_poll(hass: HomeAssistant, entry: MockConfigEntry, device: FakeBydDevice) -> None:
    device.online = False
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    device.online = True
    assert get_state(hass, MAX_HISTORY).state == STATE_UNAVAILABLE


def _assert_history_kept(hass: HomeAssistant) -> None:
    maximum = get_state(hass, MAX_HISTORY)
    minimum = get_state(hass, MIN_HISTORY)
    assert (maximum.state, minimum.state) == ("3.503", "3.097")
    assert maximum.attributes["cell_voltages"][0]["v"][:7] == [3497, 3498, 3499, 3500, 3501, 3502, 3503]
    assert minimum.attributes["cell_voltages"][0]["v"][:7] == [3097, 3098, 3099, 3100, 3101, 3102, 3103]


async def test_reload_while_unavailable(hass: HomeAssistant, mock_entry: MockConfigEntry, fake_device: FakeBydDevice) -> None:
    """A reload after a failed poll keeps the history, also when repeated."""
    await _setup_with_history(hass, mock_entry, fake_device)
    for _ in range(2):
        await _fail_one_poll(hass, mock_entry, fake_device)
        assert await hass.config_entries.async_unload(mock_entry.entry_id)
        await setup_integration(hass, mock_entry)
        _assert_history_kept(hass)


async def test_restart_while_unavailable(hass: HomeAssistant, hass_storage: dict[str, Any], mock_entry: MockConfigEntry, fake_device: FakeBydDevice) -> None:
    """A restart of Home Assistant after a failed poll keeps the history."""
    await _setup_with_history(hass, mock_entry, fake_device)
    await _fail_one_poll(hass, mock_entry, fake_device)
    await restore_state.async_get(hass).async_dump_states()
    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    await async_mock_load_restore_state_from_storage(hass)
    await setup_integration(hass, mock_entry)
    _assert_history_kept(hass)


async def test_reset_is_kept_while_unavailable(hass: HomeAssistant, mock_entry: MockConfigEntry, fake_device: FakeBydDevice) -> None:
    """A history that was reset does not come back with a reload."""
    await _setup_with_history(hass, mock_entry, fake_device)
    mock_entry.runtime_data.reset_history_cell_voltage(0)
    await _fail_one_poll(hass, mock_entry, fake_device)
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert get_state(hass, MAX_HISTORY).state == "3.303"
    assert get_state(hass, MIN_HISTORY).state == "3.297"


async def test_reload_with_display_unit(hass: HomeAssistant, mock_entry: MockConfigEntry, fake_device: FakeBydDevice) -> None:
    """The history is restored in volts when the user displays millivolts."""
    await _setup_with_history(hass, mock_entry, fake_device)
    er.async_get(hass).async_update_entity_options(MAX_HISTORY, "sensor", {"unit_of_measurement": "mV"})
    await hass.async_block_till_done()
    assert float(get_state(hass, MAX_HISTORY).state) == 3503

    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    state = get_state(hass, MAX_HISTORY)
    assert state.attributes["unit_of_measurement"] == "mV"
    assert float(state.state) == 3503
    assert mock_entry.runtime_data.data["bms1_max_history_cell_voltage"] == 3.503


@pytest.mark.parametrize(
    ("stored", "attributes", "expected"),
    [
        ("3503.0", {"unit_of_measurement": "mV"}, 3.503),
        ("3.503", {"unit_of_measurement": "V"}, 3.503),
        ("3.503", {}, 3.503),
        # unit overwritten by the user (customize): only the cells are restored
        ("3.503", {"unit_of_measurement": "Volt"}, 3.303),
    ],
)
async def test_restore_state_of_older_version(hass: HomeAssistant, mock_entry: MockConfigEntry, stored: str, attributes: dict[str, str], expected: float) -> None:
    """States stored without extra data (up to 0.2.0) are converted to volts."""
    cells = [{"m": m, "v": [3503] * 16} for m in range(1, 5)]
    mock_restore_cache(hass, [State(MAX_HISTORY, stored, {**attributes, "cell_voltages": cells})])
    await setup_integration(hass, mock_entry)
    assert mock_entry.runtime_data.data["bms1_max_history_cell_voltage"] == expected
    assert get_state(hass, MAX_HISTORY).attributes["cell_voltages"] == cells


async def _assert_updates_work(hass: HomeAssistant, entry: MockConfigEntry, device: FakeBydDevice, modules: int) -> None:
    """The next update refreshes both towers and the history of all current cells."""
    device.cell_mv = 3400
    coordinator = entry.runtime_data
    coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert [coordinator.data[f"bms{bms_id}_max_c_v"] for bms_id in (1, 2)] == [3.403, 3.403]
    cells = get_state(hass, MAX_HISTORY).attributes["cell_voltages"]
    assert [(module["m"], len(module["v"])) for module in cells] == [(m, 16) for m in range(1, modules + 1)]
    assert get_state(hass, MAX_HISTORY).state == "3.403"


@pytest.mark.parametrize(("before", "after"), [(3, 4), (4, 3)])
async def test_module_count_changed(hass: HomeAssistant, mock_entry: MockConfigEntry, fake_device: FakeBydDevice, before: int, after: int) -> None:
    """The cells of the battery are kept when modules were added or removed while it was off."""
    fake_device.modules = before
    await _setup_with_history(hass, mock_entry, fake_device)
    await _fail_one_poll(hass, mock_entry, fake_device)
    assert await hass.config_entries.async_unload(mock_entry.entry_id)
    fake_device.modules = after
    await setup_integration(hass, mock_entry)
    for entity_id in (MAX_HISTORY, MIN_HISTORY):
        cells = get_state(hass, entity_id).attributes["cell_voltages"]
        assert [module["v"][:3] for module in cells] == [module["v"][:3] for module in mock_entry.runtime_data.data["bms1_cell_voltages"]]
    await _assert_updates_work(hass, mock_entry, fake_device, after)


@pytest.mark.parametrize("cells", [[{"m": m, "v": [3300] * 16} for m in range(1, 4)], [{"x": 1}]])
async def test_restore_before_first_bms_update(hass: HomeAssistant, mock_entry: MockConfigEntry, fake_device: FakeBydDevice, cells: list[dict[str, Any]]) -> None:
    """A history of other modules, restored before the towers were read, does not break their updates."""
    mock_restore_cache(hass, [State(MAX_HISTORY, "3.303", {"cell_voltages": cells})])
    with patch.object(BydBoxClient, "update_bms_status_data", return_value=None):
        await setup_integration(hass, mock_entry)
    assert get_state(hass, MAX_HISTORY).attributes["cell_voltages"] == cells
    await _assert_updates_work(hass, mock_entry, fake_device, 4)
