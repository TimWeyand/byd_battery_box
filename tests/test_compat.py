"""Backwards compatibility tests.

``fixtures/legacy_registry.json`` was generated with release 0.1.34 (the
version before the quality scale work). Existing installations must keep
their entity IDs, device IDs and device names, otherwise users lose their
history, statistics, dashboards and automations. Since 0.3.0 the unique_ids
and device identifiers of 0.1.x are migrated to the serial number.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from . import fake_byd
from .conftest import get_state

DOMAIN = "byd_battery_box"
FIXTURE = Path(__file__).parent / "fixtures" / "legacy_registry.json"

LEGACY_ENTRY_DATA = {
    "name": "BYD Battery Box",
    "host": "192.168.16.254",
    "port": 8080,
    "unit_id": 1,
    "scan_interval": 30,
    "bms_scan_interval": 600,
    "log_scan_interval": 600,
}


def _registry_snapshot(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    entities = {e.unique_id: e.entity_id for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)}
    devices = sorted(sorted(f"{d}|{i}" for d, i in dev.identifiers)[0] for dev in dr.async_entries_for_config_entry(dev_reg, entry.entry_id))
    states = {}
    for eid in sorted(entities.values()):
        state = hass.states.get(eid)
        if state is None:
            continue
        volatile = any(k in eid for k in VOLATILE)
        states[eid] = {
            "state": None if volatile else state.state,
            "unit": state.attributes.get("unit_of_measurement"),
            "state_class": state.attributes.get("state_class"),
            "attributes": sorted(k for k in state.attributes if k not in ("friendly_name", "icon", "unit_of_measurement", "state_class", "device_class")),
        }
    return {"entities": dict(sorted(entities.items())), "devices": devices, "states": states}


# Values of 0.1.34 that were wrong and are fixed on purpose. Only the state
# changes; entity IDs, units and state classes stay as in 0.1.34.
INTENDED_STATE_FIXES = {
    # swapped values, TimWeyand/byd_battery_box#16 (HVM: 16 cells, 8 sensors)
    "sensor.cells_per_module": "16",
    "sensor.temperature_sensors_per_module": "8",
}

# values that depend on wall clock time or timing
VOLATILE = ("updated", "latency", "connection_quality", "connection_health", "consecutive_failures", "last_log", "button.")


async def _setup_and_poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # trigger a polling cycle
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done(wait_background_tasks=True)


def _assert_states(snapshot: dict[str, Any], expected: dict[str, Any], entity_ids: dict[str, str], require_all_states: bool) -> None:
    """Units, state classes, values and attributes of 0.1.34 stay (``entity_ids``: legacy -> current)."""
    # units and state classes must not change, otherwise long term
    # statistics break; values must stay the same as well
    for legacy_id, legacy in expected["states"].items():
        eid = entity_ids[legacy_id]
        current = snapshot["states"].get(eid)
        if current is None and not require_all_states:
            continue  # disabled by default on new installations
        assert current is not None, eid
        assert current["unit"] == legacy["unit"], eid
        assert current["state_class"] == legacy["state_class"], eid
        assert current["state"] == INTENDED_STATE_FIXES.get(legacy_id, legacy["state"]), eid
        assert set(legacy["attributes"]) <= set(current["attributes"]), eid


async def test_upgrade_from_0_1(hass: HomeAssistant) -> None:
    """An existing 0.1.34 installation keeps all entity IDs, devices and values.

    The unique_ids and device identifiers move to the serial number; entity
    IDs (history, statistics, dashboards, automations), device IDs (device
    automations) and device names (friendly names) stay.
    """
    expected = json.loads(FIXTURE.read_text())
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)

    # entity and device registry as left behind by 0.1.34
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    for unique_id, entity_id in expected["entities"].items():
        domain, object_id = entity_id.split(".")
        ent_reg.async_get_or_create(domain, DOMAIN, unique_id, suggested_object_id=object_id, config_entry=entry)
    device_ids = {}
    for device in expected["devices"]:
        identifier = device.split("|")[1]
        name = "Battery Management Unit" if identifier.endswith("_bmu") else f"Battery Management System {identifier[-1]}"
        device_ids[identifier] = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, identifier)}, name=name).id

    await _setup_and_poll(hass, entry)
    assert entry.version == 2
    snapshot = _registry_snapshot(hass, entry)
    serial = fake_byd.SERIAL
    migrated = {f"bydb_{serial}_{uid.removeprefix('bydb_')}": eid for uid, eid in expected["entities"].items()}
    assert snapshot["entities"] == dict(sorted(migrated.items()))
    _assert_states(snapshot, expected, {eid: eid for eid in expected["entities"].values()}, require_all_states=True)

    # the same devices, now identified by the serial number, with their names
    devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    assert {device.id for device in devices} == set(device_ids.values())
    for old_identifier, device_id in device_ids.items():
        device = dev_reg.async_get(device_id)
        assert device is not None
        assert device.identifiers == {(DOMAIN, old_identifier.replace("BYD Battery Box", serial))}
        assert device.name is not None and not device.name.startswith("BYD")
    assert get_state(hass, "sensor.state_of_charge").attributes["friendly_name"] == "Battery Management Unit State of charge"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_upgrade_from_0_1_twice(hass: HomeAssistant) -> None:
    """A second start after the migration changes nothing."""
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("sensor", DOMAIN, "bydb_soc", suggested_object_id="state_of_charge", config_entry=entry)
    await _setup_and_poll(hass, entry)
    first = _registry_snapshot(hass, entry)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _registry_snapshot(hass, entry)["entities"] == first["entities"]
    assert first["entities"][f"bydb_{fake_byd.SERIAL}_soc"] == "sensor.state_of_charge"


async def test_new_installation(hass: HomeAssistant) -> None:
    """A new installation gets the entities of 0.1.34, named after the title and device.

    Units, state classes and values are the same as in 0.1.34.
    """
    entry = MockConfigEntry(domain=DOMAIN, title="BYD Battery Box", data={**LEGACY_ENTRY_DATA, "serial": fake_byd.SERIAL}, version=2, minor_version=1)
    entry.add_to_hass(hass)
    await _setup_and_poll(hass, entry)

    snapshot = _registry_snapshot(hass, entry)
    expected = json.loads(FIXTURE.read_text())
    entity_ids = {legacy_id: snapshot["entities"][f"bydb_{fake_byd.SERIAL}_{uid.removeprefix('bydb_')}"] for uid, legacy_id in expected["entities"].items()}
    assert entity_ids["sensor.state_of_charge"] == "sensor.byd_battery_box_battery_management_unit_state_of_charge"
    assert entity_ids["sensor.bms_1_cells_average_voltage"] == "sensor.byd_battery_box_battery_management_system_1_cells_average_voltage"
    _assert_states(snapshot, expected, entity_ids, require_all_states=False)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_upgrade_from_0_1_unique_id_taken(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    """An entity whose new unique_id is taken keeps its old one; others are not touched."""
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("sensor", DOMAIN, "bydb_soc", suggested_object_id="state_of_charge", config_entry=entry)
    ent_reg.async_get_or_create("sensor", DOMAIN, f"bydb_{fake_byd.SERIAL}_soc", suggested_object_id="soc_new", config_entry=entry)
    ent_reg.async_get_or_create("sensor", DOMAIN, "other_soh", suggested_object_id="other", config_entry=entry)
    await _setup_and_poll(hass, entry)
    entities = _registry_snapshot(hass, entry)["entities"]
    assert entities["bydb_soc"] == "sensor.state_of_charge"
    assert entities[f"bydb_{fake_byd.SERIAL}_soc"] == "sensor.soc_new"
    assert entities["other_soh"] == "sensor.other"
    assert "Cannot migrate sensor.state_of_charge" in caplog.text


async def test_legacy_identifiers_until_migrated(hass: HomeAssistant) -> None:
    """Until the serial number is known, an entry of 0.1.x keeps the identifiers of 0.1.x."""
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    with patch("custom_components.byd_battery_box._async_migrate_legacy_ids"):
        await _setup_and_poll(hass, entry)
    entities = _registry_snapshot(hass, entry)["entities"]
    assert entities["bydb_soc"] == "sensor.battery_management_unit_state_of_charge"
    dev_reg = dr.async_get(hass)
    assert dev_reg.async_get_device_by_identifier((DOMAIN, "BYD Battery Box_byd_bmu"), entry.entry_id) is not None
