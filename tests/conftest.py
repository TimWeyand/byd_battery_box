"""Fixtures for BYD Battery Box tests."""

from __future__ import annotations

import importlib
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant, State
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.byd_battery_box.bydboxclient  # noqa: F401

from . import fake_byd


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading custom integrations in all tests."""


@pytest.fixture(autouse=True)
def isolated_config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    """Write log files to a per test config directory."""
    hass.config.config_dir = str(tmp_path)


@pytest.fixture(autouse=True)
def fake_device() -> Generator[fake_byd.FakeBydDevice]:
    """Replace the Modbus TCP client with the simulated battery."""
    fake_byd.DEVICE = fake_byd.FakeBydDevice()
    fake_byd.DEVICES.clear()
    fake_byd.CONNECTIONS.clear()
    importlib.import_module("custom_components.byd_battery_box.bydboxclient")
    with (
        # connections of Home Assistant (shared) and of the client itself (scripts)
        patch("homeassistant.components.modbus.connection.ModbusConnection", fake_byd.FakeModbusConnection),
        patch("custom_components.byd_battery_box.extmodbusclient.ModbusConnection", fake_byd.FakeModbusConnection),
        patch("custom_components.byd_battery_box.bydboxclient.asyncio.sleep", _no_sleep),
        patch("custom_components.byd_battery_box.extmodbusclient.asyncio.sleep", _no_sleep),
        patch("custom_components.byd_battery_box.coordinator.FAILED_READ_DELAY", 0),
        # below one second: the pause between refused connection attempts is skipped
        patch("custom_components.byd_battery_box.extmodbusclient.RECONNECT_ATTEMPT", 0.5),
    ):
        yield fake_byd.DEVICE


_real_sleep = __import__("asyncio").sleep


async def _no_sleep(delay: float = 0, *args: object, **kwargs: object) -> None:
    """Skip the short protocol delays, keep long (periodic) sleeps."""
    await _real_sleep(0 if delay < 1 else delay)


ENTRY_DATA = {
    "name": "BYD Battery Box",
    "host": fake_byd.DEFAULT_HOST,
    "port": 8080,
    "unit_id": 1,
    "scan_interval": 30,
    "bms_scan_interval": 600,
    "log_scan_interval": 600,
}


@pytest.fixture
def mock_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Config entry as created by the current config flow (first box)."""
    entry = MockConfigEntry(
        domain="byd_battery_box",
        title="BYD Battery Box",
        data={**ENTRY_DATA, "serial": fake_byd.SERIAL},
        unique_id=fake_byd.SERIAL,
        version=2,
        minor_version=1,
    )
    entry.add_to_hass(hass)
    return entry


async def setup_integration(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Set up the config entry."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    # the towers and the logs are read in the background after the setup
    await hass.async_block_till_done(wait_background_tasks=True)


def get_state(hass: HomeAssistant, entity_id: str) -> State:
    """Return the state of an entity that must exist."""
    state = hass.states.get(entity_id)
    assert state is not None, f"{entity_id} has no state"
    return state
