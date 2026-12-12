"""Tests for setup, unload, migration and availability."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from . import fake_byd
from .conftest import ENTRY_DATA, get_state, setup_integration

DOMAIN = "byd_battery_box"


async def _tick(hass: HomeAssistant, seconds: int = 31) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_setup_retry_when_offline(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The entry is retried when the battery cannot be reached."""
    fake_byd.DEVICE.online = False
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_bug_not_reported_as_connection_error(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """A bug while reading the static data is logged as unexpected, the connection is dropped."""
    with patch(
        "custom_components.byd_battery_box.coordinator.BydBoxClient.init_data",
        side_effect=RuntimeError("bug"),
    ):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    assert mock_entry.state is ConfigEntryState.SETUP_RETRY
    assert "Unexpected error" in caplog.text
    assert "Error connecting to the battery box" not in caplog.text
    assert not fake_byd.CONNECTIONS[0].connected


async def test_migration_from_0_1(hass: HomeAssistant) -> None:
    """Entries of 0.1.x move to the serial number and keep device names and log folder."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    await setup_integration(hass, entry)
    assert (entry.version, entry.minor_version) == (2, 1)
    assert "legacy_ids" not in entry.data
    assert entry.data["legacy_devices"] is True
    assert entry.data["serial"] == fake_byd.SERIAL
    assert entry.unique_id == fake_byd.SERIAL
    # entities missing in the registry get their entity_id from the names
    state = get_state(hass, "sensor.battery_management_unit_state_of_charge")
    assert state.attributes["friendly_name"] == "Battery Management Unit State of charge"
    assert (Path(hass.config.config_dir) / "byd_battery_box" / "byd_log.json").is_file()


async def test_migration_from_0_1_waits_for_serial(hass: HomeAssistant) -> None:
    """Without a connection the serial number is unknown: the identifiers stay until the next start."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    fake_byd.DEVICE.online = False
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert (entry.version, entry.minor_version) == (1, 2)
    assert entry.data["legacy_ids"] is True


async def test_migration_of_second_box(hass: HomeAssistant) -> None:
    """Entries of 0.2.x already use the serial number and only get the new version."""
    entry = MockConfigEntry(domain=DOMAIN, title="Garage", data={**ENTRY_DATA, "serial": fake_byd.SERIAL, "legacy_ids": False}, version=1, minor_version=2)
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("sensor", DOMAIN, f"bydb_{fake_byd.SERIAL}_soc", suggested_object_id="garage_soc", config_entry=entry)
    await setup_integration(hass, entry)
    assert (entry.version, entry.minor_version) == (2, 1)
    assert "legacy_devices" not in entry.data
    assert get_state(hass, "sensor.garage_soc").state == "87"


async def test_migration_from_future_version_fails(hass: HomeAssistant) -> None:
    """A downgrade from a future major version is refused."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, version=3)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_unavailable_and_recovery(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Entities become unavailable while the battery is offline."""
    await setup_integration(hass, mock_entry)
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == "87"

    fake_byd.DEVICE.online = False
    await _tick(hass)
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == STATE_UNAVAILABLE
    # connection health keeps reporting
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_connection_health").state != STATE_UNAVAILABLE

    fake_byd.DEVICE.online = True
    fake_byd.DEVICE.soc = 55
    await _tick(hass)
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == "55"


async def test_two_boxes(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A second battery box gets its own unique IDs and devices."""
    second = MockConfigEntry(
        domain=DOMAIN,
        title="Garage",
        data={**ENTRY_DATA, "host": "10.0.0.2", "name": "Garage", "legacy_ids": False},
        version=1,
        minor_version=2,
    )
    second.add_to_hass(hass)
    await setup_integration(hass, mock_entry)  # sets up all entries of the domain
    assert mock_entry.state is ConfigEntryState.LOADED
    assert second.state is ConfigEntryState.LOADED

    ent_reg = er.async_get(hass)
    first_ids = {e.unique_id for e in er.async_entries_for_config_entry(ent_reg, mock_entry.entry_id)}
    second_ids = {e.unique_id for e in er.async_entries_for_config_entry(ent_reg, second.entry_id)}
    assert len(first_ids) == len(second_ids) == 105
    assert not first_ids & second_ids
    device = fake_byd.get_device("10.0.0.2")
    assert isinstance(device, fake_byd.FakeBydDevice)
    serial = device.serial
    assert second.unique_id == serial
    assert f"bydb_{serial}_soc" in second_ids
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"bydb_{serial}_soc") == ("sensor.garage_battery_management_unit_state_of_charge")
    # first box unchanged
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == "87"


async def test_reload(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Reloading reconnects (the old connection must be closed first)."""
    await setup_integration(hass, mock_entry)
    assert await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state is ConfigEntryState.LOADED
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == "87"
