"""Tests for diagnostics, reconfiguration, devices and translations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.byd_battery_box import async_remove_config_entry_device
from custom_components.byd_battery_box.button import BUTTONS
from custom_components.byd_battery_box.sensor import BMS_SENSORS, BMU_SENSORS, CONNECTION_SENSORS

from . import fake_byd
from .conftest import ENTRY_DATA, get_state, setup_integration

DOMAIN = "byd_battery_box"
COMPONENT = Path(__file__).parent.parent / "custom_components" / DOMAIN


async def test_diagnostics(hass: HomeAssistant, hass_client: ClientSessionGenerator, mock_entry: MockConfigEntry) -> None:
    """Diagnostics contain the data without host and serial number."""
    await setup_integration(hass, mock_entry)
    diag: dict[str, Any] = await get_diagnostics_for_config_entry(hass, hass_client, mock_entry)
    assert diag["entry"]["data"]["host"] == "**REDACTED**"
    assert diag["entry"]["unique_id"] == "**REDACTED**"
    assert diag["data"]["serial"] == "**REDACTED**"
    assert diag["data"]["soc"] == 87
    assert diag["data"]["bms1_cell_voltages"] == "<4 modules>"
    assert diag["coordinator"]["last_update_success"] is True
    assert fake_byd.SERIAL not in json.dumps(diag)


async def _reconfigure(hass: HomeAssistant, entry: MockConfigEntry, data: dict[str, Any]) -> Any:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


async def test_reconfigure(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The connection settings can be changed."""
    await setup_integration(hass, mock_entry)
    fake_byd.DEVICES["battery.local"] = fake_byd.DEVICE
    result = await _reconfigure(hass, mock_entry, {"host": "battery.local", "port": 8080, "unit_id": 1})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert mock_entry.data["host"] == "battery.local"
    assert mock_entry.data["legacy_ids"] is True
    assert get_state(hass, "sensor.state_of_charge").state == "87"


async def test_reconfigure_wrong_device(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Another battery cannot replace the configured one."""
    await setup_integration(hass, mock_entry)
    result = await _reconfigure(hass, mock_entry, {"host": "10.0.0.9", "port": 8080, "unit_id": 1})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    await hass.async_block_till_done()
    assert mock_entry.state is config_entries.ConfigEntryState.LOADED


async def test_reconfigure_errors(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Connection and input errors are shown."""
    await setup_integration(hass, mock_entry)
    result = await _reconfigure(hass, mock_entry, {"host": "a", "port": 8080, "unit_id": 1})
    assert result["errors"] == {"host": "invalid_host"}

    fake_byd.DEVICES["offline.local"] = fake_byd.FakeBydDevice(online=False)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": "offline.local", "port": 8080, "unit_id": 1})
    assert result["errors"] == {"base": "cannot_connect"}

    with patch("custom_components.byd_battery_box.config_flow.async_read_serial", side_effect=RuntimeError("boom")):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": "battery.local", "port": 8080, "unit_id": 1})
    assert result["errors"] == {"base": "unknown"}
    await hass.async_block_till_done()
    assert mock_entry.state is config_entries.ConfigEntryState.LOADED


def _get_device(dev_reg: dr.DeviceRegistry, entry: MockConfigEntry, identifier: str) -> dr.DeviceEntry:
    """Look up a device of the entry, on old and new Home Assistant versions."""
    device: dr.DeviceEntry | None
    if hasattr(dev_reg, "async_get_device_by_identifier"):  # Home Assistant 2026.8+
        device = dev_reg.async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)
    else:
        device = dev_reg.async_get_device(identifiers={(DOMAIN, identifier)})
    assert device is not None
    return device


async def test_remove_stale_tower_device(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Devices of towers that no longer exist can be removed."""
    await setup_integration(hass, mock_entry)
    dev_reg = dr.async_get(hass)
    stale = dev_reg.async_get_or_create(config_entry_id=mock_entry.entry_id, identifiers={(DOMAIN, "BYD Battery Box_byd_bms_3")})
    current = _get_device(dev_reg, mock_entry, "BYD Battery Box_byd_bms_1")
    assert await async_remove_config_entry_device(hass, mock_entry, stale)
    assert not await async_remove_config_entry_device(hass, mock_entry, current)


async def test_tower_devices_linked_to_bmu(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """Tower devices are connected via the BMU, without the deprecated via_device."""
    await setup_integration(hass, mock_entry)
    assert "via_device" not in caplog.text
    dev_reg = dr.async_get(hass)
    bmu = _get_device(dev_reg, mock_entry, "BYD Battery Box_byd_bmu")
    bms = _get_device(dev_reg, mock_entry, "BYD Battery Box_byd_bms_1")
    assert bms.via_device_id == bmu.id
    assert bmu.serial_number == fake_byd.SERIAL
    assert bmu.model == "HVM"


async def test_disabled_by_default(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Rarely used diagnostic sensors are disabled on new installations."""
    await setup_integration(hass, mock_entry)
    entity = er.async_get(hass).async_get("sensor.bmu_version_a")
    assert entity is not None
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_translated_names(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Entity names come from the translations."""
    await setup_integration(hass, mock_entry)
    assert get_state(hass, "sensor.bms_1_cells_average_voltage").attributes["friendly_name"] == "Battery Management System 1 Cells average voltage"


def test_translation_files_complete() -> None:
    """All translation keys exist in English and German, icons reference valid keys."""
    en = json.loads((COMPONENT / "translations" / "en.json").read_text())
    de = json.loads((COMPONENT / "translations" / "de.json").read_text())
    icons = json.loads((COMPONENT / "icons.json").read_text())

    def keys(d: dict[str, Any], prefix: str = "") -> set[str]:
        out = set()
        for k, v in d.items():
            out |= keys(v, f"{prefix}{k}.") if isinstance(v, dict) else {f"{prefix}{k}"}
        return out

    assert keys(en) == keys(de)
    sensor_keys = {d.translation_key for d in BMU_SENSORS + BMS_SENSORS + CONNECTION_SENSORS}
    button_keys = {d.translation_key for d in BUTTONS}
    assert sensor_keys == set(en["entity"]["sensor"])
    assert button_keys == set(en["entity"]["button"])
    assert set(icons["entity"]["sensor"]) <= sensor_keys
    assert set(icons["entity"]["button"]) <= button_keys
    assert "ß" not in json.dumps(de, ensure_ascii=False)


async def test_setup_error_is_translated(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Setup errors use translated messages."""
    fake_byd.DEVICE.online = False
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_entry.state is config_entries.ConfigEntryState.SETUP_RETRY
    assert mock_entry.reason is not None
    assert fake_byd.DEFAULT_HOST in mock_entry.reason


async def test_second_box_entity_ids(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Additional boxes use the device name in their entity IDs."""
    second = MockConfigEntry(
        domain=DOMAIN,
        title="Garage",
        data={**ENTRY_DATA, "host": "10.0.0.2", "name": "Garage", "legacy_ids": False},
        version=1,
        minor_version=2,
    )
    second.add_to_hass(hass)
    await setup_integration(hass, mock_entry)
    assert hass.states.get("button.garage_battery_management_system_2_reset_history_cell_voltage")
