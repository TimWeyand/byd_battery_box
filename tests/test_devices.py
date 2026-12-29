"""Tests with raw register dumps of real batteries (tests/fixtures/devices).

A dump is created with ``scripts/client_test.py <host> --dump <file>`` or taken
from the ``raw_registers`` part of the diagnostics. Every dump in
tests/fixtures/devices is set up and all entity states are compared with
tests/fixtures/devices/expected/<name>.json. After adding a dump or changing
the decoding, write the expected states with

    BYD_UPDATE_EXPECTED=1 python -m pytest tests/test_devices.py

and review the diff.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.byd_battery_box.bydboxclient import RAW_SECOND_ROUND
from custom_components.byd_battery_box.const import DOMAIN

from . import fake_byd
from .conftest import ENTRY_DATA, setup_integration

FIXTURES = Path(__file__).parent / "fixtures" / "devices"
DUMPS = sorted(FIXTURES.glob("*.json"))
EXPECTED = FIXTURES / "expected"

# change on every update or depend on the time of the test run
VOLATILE = ("_updated", "_last_latency", "_avg_latency", "_last_success", "_connection_quality", "_connection_health")


def _serial(dump: dict[str, Any]) -> str:
    """Return the (redacted) serial number of a dump."""
    regs = dump["registers"]["0000x20"][:10]
    raw = b"".join(r.to_bytes(2, "big") for r in regs)
    return raw.decode().rstrip("\x00")[:-1]


def _states(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """Return state and attributes of all entities of the entry."""
    result: dict[str, Any] = {}
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if entity.unique_id.endswith(VOLATILE):
            continue
        state = hass.states.get(entity.entity_id)
        if state is None:  # disabled by default
            continue
        attributes = {k: v for k, v in state.attributes.items() if k not in ("updated",)}
        result[entity.unique_id] = {"state": state.state, "attributes": attributes}
    # plain JSON types: independent of the Home Assistant version (enums, tuples)
    normalized: dict[str, Any] = json.loads(json.dumps(dict(sorted(result.items())), default=str))
    return normalized


async def _setup_dump(hass: HomeAssistant, dump: dict[str, Any]) -> tuple[MockConfigEntry, fake_byd.ReplayBydDevice]:
    device = fake_byd.ReplayBydDevice(dump)
    fake_byd.DEVICES[fake_byd.DEFAULT_HOST] = device
    serial = _serial(dump)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="BYD Battery Box",
        data={**ENTRY_DATA, "serial": serial, "legacy_ids": False},
        unique_id=serial,
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    await setup_integration(hass, entry)
    return entry, device


async def test_raw_dump_replays_identically(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A dump of the simulated battery gives the same entity states."""
    await setup_integration(hass, mock_entry)
    expected = _states(hass, mock_entry)
    dump = mock_entry.runtime_data.client.get_raw_dump(redact=False)
    assert await hass.config_entries.async_unload(mock_entry.entry_id)

    replay = fake_byd.ReplayBydDevice(dump)
    fake_byd.DEVICES[fake_byd.DEFAULT_HOST] = replay
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert replay.missing == []
    assert _states(hass, mock_entry) == expected


async def test_raw_dump_redacts_serial(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The dump keeps only the battery type part of the serial number."""
    await setup_integration(hass, mock_entry)
    dump = mock_entry.runtime_data.client.get_raw_dump()
    assert _serial(dump) == fake_byd.SERIAL[:4] + "X" * (len(fake_byd.SERIAL) - 4)
    assert dump["model"] == "HVM"
    assert dump["towers"] == fake_byd.TOWERS
    assert {"0000x20", "0500x21", "bms1/0558x65/3", "log0/05A8x65/4"} <= set(dump["registers"])
    tower = dump["registers"]["bms1/0558x65/0"][34:44]
    assert b"".join(r.to_bytes(2, "big") for r in tower).decode().startswith(fake_byd.SERIAL[:4] + "XXXX")
    json.dumps(dump)


def _ascii(registers: list[int]) -> str:
    return b"".join(r.to_bytes(2, "big") for r in registers).decode("latin1")


async def test_diagnostics_contain_no_identifiers(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Diagnostics and debug logs contain no serial number and no host (IP address)."""
    caplog.set_level("DEBUG", logger="custom_components.byd_battery_box")
    await setup_integration(hass, mock_entry)
    diagnostics: dict[str, Any] = await get_diagnostics_for_config_entry(hass, hass_client, mock_entry)
    text = json.dumps(diagnostics)
    assert fake_byd.DEFAULT_HOST not in text
    assert fake_byd.SERIAL[4:] not in text
    # serial numbers encoded as registers
    for registers in diagnostics["raw_registers"]["registers"].values():
        assert fake_byd.SERIAL[4:] not in _ascii(registers)
    tower_serial = fake_byd.DEVICE.bms_status_regs(1)[34:44]
    assert str(tower_serial)[1:-1] not in caplog.text


def test_dumps_listed_in_readme() -> None:
    """Every dump is listed in the README table "Tested with real batteries"."""
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    table = readme.split("## Tested with real batteries", 1)[1].split("\n## ", 1)[0]
    for path in DUMPS:
        if path.stem.startswith("simulated_"):
            continue
        assert f"`{path.stem}`" in table, f"add {path.stem} to the README table"


@pytest.mark.parametrize("path", DUMPS, ids=[p.stem for p in DUMPS])
async def test_device_dump(hass: HomeAssistant, path: Path) -> None:
    """Entity states of a recorded battery match the expected states."""
    dump = json.loads(path.read_text())
    entry, device = await _setup_dump(hass, dump)
    missing = device.missing
    if not any(f"{RAW_SECOND_ROUND}/" in key for key in dump["registers"]):
        # dumps of versions before the second round (HVS with more than 128
        # cells) cannot answer it: the replay then covers the fallback
        missing = [key for key in missing if f"{RAW_SECOND_ROUND}/" not in key]
    assert missing == []
    assert entry.runtime_data.client.data.get("model") == dump["model"]
    states = _states(hass, entry)
    expected_path = EXPECTED / path.name
    if os.environ.get("BYD_UPDATE_EXPECTED"):
        EXPECTED.mkdir(exist_ok=True)
        expected_path.write_text(json.dumps(states, indent=1, ensure_ascii=False) + "\n")
    assert expected_path.exists(), f"run BYD_UPDATE_EXPECTED=1 python -m pytest {__file__}"
    assert states == json.loads(expected_path.read_text())


async def test_busy_tower_of_lvl(hass: HomeAssistant) -> None:
    """Recorded LVL: the BMU was busy for tower 2 (0x0551 = 0x8100), the other towers are read."""
    dump = json.loads((FIXTURES / "lvl_8x1.json").read_text())
    dump["registers"]["bms2/0551x1"] = [0x8100]  # the recorded answer, see the fixture's commit
    entry, _device = await _setup_dump(hass, dump)
    soc = {bms_id: hass.states.get(f"sensor.byd_battery_box_battery_management_system_{bms_id}_state_of_charge") for bms_id in range(1, 9)}
    assert {bms_id: state.state for bms_id, state in soc.items() if state} == {
        1: "55.8",
        2: "unknown",
        3: "53.7",
        4: "56.6",
        5: "49.5",
        6: "49.7",
        7: "55.2",
        8: "54.0",
    }
    assert entry.runtime_data.client.failed_bms_ids == [2]
