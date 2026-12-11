"""Backwards compatibility tests.

``fixtures/legacy_registry.json`` was generated with release 0.1.34 (the
version before the quality scale work). Existing installations must keep
their entity IDs, unique IDs and device identifiers, otherwise users lose
their history and statistics.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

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


def _registry_snapshot(hass: HomeAssistant, entry: MockConfigEntry) -> dict:
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    entities = {
        e.unique_id: e.entity_id
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    }
    devices = sorted(
        sorted(f"{d}|{i}" for d, i in dev.identifiers)[0]
        for dev in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    )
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
            "attributes": sorted(
                k
                for k in state.attributes
                if k not in ("friendly_name", "icon", "unit_of_measurement", "state_class", "device_class")
            ),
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


def _assert_compatible(snapshot: dict, expected: dict, require_all_states: bool) -> None:
    assert snapshot["devices"] == expected["devices"]
    # every legacy entity must still exist with the same entity_id
    missing = {
        uid: eid
        for uid, eid in expected["entities"].items()
        if snapshot["entities"].get(uid) != eid
    }
    assert not missing

    # units and state classes must not change, otherwise long term
    # statistics break; values must stay the same as well
    for eid, legacy in expected["states"].items():
        current = snapshot["states"].get(eid)
        if current is None and not require_all_states:
            continue  # disabled by default on new installations
        assert current is not None, eid
        assert current["unit"] == legacy["unit"], eid
        assert current["state_class"] == legacy["state_class"], eid
        assert current["state"] == INTENDED_STATE_FIXES.get(eid, legacy["state"]), eid
        assert set(legacy["attributes"]) <= set(current["attributes"]), eid


async def test_upgrade_from_0_1(hass: HomeAssistant) -> None:
    """An existing 0.1.34 installation keeps all entities, IDs and values."""
    expected = json.loads(FIXTURE.read_text())
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)

    # entity registry as left behind by 0.1.34
    ent_reg = er.async_get(hass)
    for unique_id, entity_id in expected["entities"].items():
        domain, object_id = entity_id.split(".")
        ent_reg.async_get_or_create(
            domain, DOMAIN, unique_id, suggested_object_id=object_id, config_entry=entry
        )

    await _setup_and_poll(hass, entry)
    snapshot = _registry_snapshot(hass, entry)
    assert set(snapshot["entities"]) == set(expected["entities"])
    _assert_compatible(snapshot, expected, require_all_states=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_new_installation_uses_legacy_entity_ids(hass: HomeAssistant) -> None:
    """A new installation (first box) gets the entity IDs of 0.1.34."""
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    await _setup_and_poll(hass, entry)

    snapshot = _registry_snapshot(hass, entry)
    if os.environ.get("BYD_UPDATE_LEGACY_FIXTURE"):
        FIXTURE.write_text(json.dumps(snapshot, indent=2) + "\n")
    expected = json.loads(FIXTURE.read_text())
    _assert_compatible(snapshot, expected, require_all_states=False)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
