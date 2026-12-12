"""Tests for the download of the log history (buttons "Update last ... log entries").

The battery answers with log pages recorded from a real BMU (0.3.0b1 beta test).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.button.const import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button.const import SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from modbus_connection import ModbusTimeoutError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from . import fake_byd
from .conftest import setup_integration

FIXTURE = Path(__file__).parent / "fixtures" / "log_history_bmu.json"
PAGES: list[list[int]] = json.loads(FIXTURE.read_text())["pages"]
BUTTON_100 = "button.byd_battery_box_battery_management_unit_update_last_100_log_entries"
BUTTON_500 = "button.byd_battery_box_battery_management_unit_update_last_500_log_entries"
# entries of the recording within the 30 days the log keeps, seen from the
# frozen time of the tests (the recording reaches back to 2026-11-10)
NOW = "2026-12-12 12:00:00+01:00"
KEPT = 86


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


def _selections() -> int:
    return len([r for r in fake_byd.DEVICE.requests if r == ("write", 0x05A0)])


def _bmu_entries(entry: MockConfigEntry) -> dict[str, dict[str, object]]:
    return {k: v for k, v in entry.runtime_data.client.log.items() if v["u"] == 0}


@pytest.fixture(autouse=True)
def frozen_time(freezer: FrozenDateTimeFactory) -> None:
    """The log keeps 30 days: freeze the time of the recording."""
    freezer.move_to(NOW)


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up, then let the battery answer with the recorded history."""
    await setup_integration(hass, entry)
    fake_byd.DEVICE.load_log_history(PAGES)
    fake_byd.DEVICE.requests.clear()


async def test_download_100_entries(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """Five pages of 20 entries are read and decoded, those of the last 30 days stored; the connection is closed afterwards."""
    await _setup(hass, mock_entry)
    await _press(hass, BUTTON_100)

    assert _selections() == 5
    entries = _bmu_entries(mock_entry)
    assert len(entries) == KEPT
    # newest entry of the recording: 2026-12-12 07:12:32, code 38
    assert "20261212 07:12:32-38-0" in entries
    assert "Finished updating BMU log; found 100 log entries" in caplog.text
    # the oldest entries of the recording are older than 30 days
    assert "removed 14 entries older than 30 days" in caplog.text
    coordinator = mock_entry.runtime_data
    assert coordinator._log_history_request is None
    assert not coordinator.client.connected
    # stored in the log file of the config directory
    stored = json.loads((Path(hass.config.config_dir) / "byd_battery_box" / fake_byd.SERIAL / "byd_log.json").read_text())
    assert "20261212 07:12:32-38-0" in json.dumps(stored)

    # the regular updates continue
    fake_byd.DEVICE.requests.clear()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert ("read", 0x0500) in fake_byd.DEVICE.requests


async def test_download_stops_at_end_of_log(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A request for 500 entries stops at the first page that is not full."""
    await _setup(hass, mock_entry)
    await _press(hass, BUTTON_500)
    # five recorded pages and the empty one after them
    assert _selections() == 6
    assert len(_bmu_entries(mock_entry)) == KEPT


async def test_download_repeated_keeps_entries_unique(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Downloading the same history twice does not duplicate entries."""
    await _setup(hass, mock_entry)
    await _press(hass, BUTTON_100)
    fake_byd.DEVICE.load_log_history(PAGES)
    await _press(hass, BUTTON_100)
    assert len(_bmu_entries(mock_entry)) == KEPT


async def test_download_survives_pause(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """The battery pausing during the download only delays it, without warnings about the connection."""
    await _setup(hass, mock_entry)
    real_read = fake_byd.FakeModbusUnit.read_holding_registers
    reads = 0

    async def read(self: fake_byd.FakeModbusUnit, address: int, count: int) -> list[int]:
        nonlocal reads
        reads += 1
        if 30 <= reads < 33:  # in the middle of the third page
            raise ModbusTimeoutError("no answer")
        return await real_read(self, address, count)

    with patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", read):
        await _press(hass, BUTTON_100)
    assert len(_bmu_entries(mock_entry)) == KEPT
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith(("modbus_connection", "tmodbus"))]
    assert "...updating" in caplog.text  # progress of the download (existing warnings)


async def test_download_aborted_when_battery_goes_offline(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The battery going offline ends the download; the entries read so far are kept and updates resume."""
    await _setup(hass, mock_entry)
    real_write = fake_byd.FakeModbusUnit.write_registers
    writes = 0

    async def write(self: fake_byd.FakeModbusUnit, address: int, values: list[int]) -> None:
        nonlocal writes
        if address == 0x05A0:
            writes += 1
            if writes == 3:
                fake_byd.DEVICE.online = False
        await real_write(self, address, values)

    with patch.object(fake_byd.FakeModbusUnit, "write_registers", write):
        await _press(hass, BUTTON_100)
    coordinator = mock_entry.runtime_data
    assert len(_bmu_entries(mock_entry)) == 40
    assert coordinator._log_history_request is None

    fake_byd.DEVICE.online = True
    await coordinator.async_refresh()
    assert coordinator.last_update_success
