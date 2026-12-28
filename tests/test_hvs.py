"""Tests for the cell layout of HVS towers (32 cells and 12 sensors per module)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from custom_components.byd_battery_box.bydboxclient import BydBoxClient, merge_cell_history

from . import fake_byd


async def _hvs_client(tmp_path: Path, modules: int) -> BydBoxClient:
    device = fake_byd.DEVICE
    device.bat_type_id = 2  # HVS
    device.towers = 1
    device.modules = modules
    device.cells = 32
    device.temps = 12
    # every cell and sensor has its own value, so a wrong mapping shows
    device.cell_voltages = [3000 + i for i in range(modules * 32)]
    device.cell_temps = [10 + i for i in range(modules * 12)]
    client = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await client.init_data()
    assert client.data["model"] == "HVS"
    return client


async def test_hvs_cells_follow_each_other(tmp_path: Path) -> None:
    """Module 2 of an HVS starts with cell 33, not with cell 17 as for HVM."""
    fake_byd.DEVICE.balancing = (0, 33, 127)
    client = await _hvs_client(tmp_path, modules=4)
    assert await client.update_bms_status_data(1)

    voltages = client.data["bms1_cell_voltages"]
    assert [module["m"] for module in voltages] == [1, 2, 3, 4]
    for m, module in enumerate(voltages):
        assert module["v"] == [3000 + m * 32 + i for i in range(32)]
    assert client.data["bms1_min_c_v"] == 3.0
    assert client.data["bms1_max_c_v"] == 3.127

    temps = client.data["bms1_cell_temps"]
    for m, module in enumerate(temps):
        assert module["t"] == [10 + m * 12 + i for i in range(12)]

    balancing = client.data["bms1_cell_balancing"]
    assert [len(module["b"]) for module in balancing] == [32] * 4
    assert [(module["m"], i) for module in balancing for i, b in enumerate(module["b"]) if b] == [(1, 0), (2, 1), (4, 31)]
    assert client.data["bms1_balancing_qty"] == 3


async def test_hvs_reads_cells_after_128_in_a_second_round(tmp_path: Path) -> None:
    """An HVS with 5 modules (160 cells) reads cells 129-160 after "DEBUG" in 0x0100."""
    fake_byd.DEVICE.balancing = (0, 140, 159)
    client = await _hvs_client(tmp_path, modules=5)
    assert await client.update_bms_status_data(1)

    voltages = client.data["bms1_cell_voltages"]
    assert [len(module["v"]) for module in voltages] == [32] * 5
    assert voltages[4]["v"] == [3128 + i for i in range(32)]
    assert client.data["bms1_max_c_v"] == 3.159
    assert client.data["bms1_avg_c_v"] == round(sum(3000 + i for i in range(160)) / 160 * 0.001, 3)
    balancing = client.data["bms1_cell_balancing"]
    assert [(module["m"], i) for module in balancing for i, b in enumerate(module["b"]) if b] == [(1, 0), (5, 12), (5, 31)]
    assert client.data["bms1_balancing_qty"] == 3
    assert client.data["bms1_max_history_cell_voltage_cells"][4]["v"] == voltages[4]["v"]

    writes = [request for request in fake_byd.DEVICE.requests if request[0] == "write"]
    assert writes == [("write", 0x0550), ("write", 0x0100), ("write", 0x0550)]

    # the dump keeps both rounds apart, redacted, so it can be replayed
    dump = client.get_raw_dump()
    assert "bms1/0558x65/0" in dump["registers"]
    assert "bms1r2/0558x65/1" in dump["registers"]
    replay = fake_byd.ReplayBydDevice(dump)
    fake_byd.DEVICES["10.0.0.9"] = replay
    replayed = BydBoxClient("10.0.0.9", 8080, 1, 5, log_path=str(tmp_path / "replay"))
    await replayed.init_data()
    assert await replayed.update_bms_status_data(1)
    assert not replay.missing
    assert replayed.data["bms1_cell_voltages"] == voltages


async def test_no_second_round_up_to_128_cells(tmp_path: Path) -> None:
    """Towers with up to 128 cells never write anything but the request registers."""
    client = await _hvs_client(tmp_path, modules=4)
    assert await client.update_bms_status_data(1)
    assert ("write", 0x0100) not in fake_byd.DEVICE.requests


@pytest.mark.parametrize(
    "failure",
    ["ignored", "no_answer", "write_error", "short_answer", "implausible"],
)
async def test_second_round_failure_keeps_first_128_cells(tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: str) -> None:
    """Without the second round the first 128 cells are shown; the history of the others stays."""
    client = await _hvs_client(tmp_path, modules=5)
    assert await client.update_bms_status_data(1)
    history = client.data["bms1_max_history_cell_voltage_cells"][4]["v"]
    assert len(history) == 32

    device = fake_byd.DEVICE
    device.cell_voltages = [3001 + i for i in range(160)]
    if failure == "ignored":
        device.second_round_supported = False  # the BMU answers with the first round
    elif failure == "implausible":
        device.cell_voltages[140] = 6000
    original_read, original_write = device.read, device.write

    def read(address: int, count: int) -> fake_byd._Response:
        if device._bms_round == 2:
            if failure == "no_answer" and address == 0x0551:
                return fake_byd._Response([0])
            if failure == "short_answer" and address == 0x0558:
                return fake_byd._Response([64] * 10)
        return original_read(address, count)

    def write(address: int, values: list[int]) -> fake_byd._Response:
        if failure == "write_error" and address == 0x0100:
            return fake_byd._Response([], error=True)
        return original_write(address, values)

    with (
        patch.object(device, "read", side_effect=read),
        patch.object(device, "write", side_effect=write),
        patch.object(BydBoxClient, "_retry_delay", 0.01),
        patch("custom_components.byd_battery_box.extmodbusclient.RECONNECT_ATTEMPT", 0.01),
    ):
        caplog.clear()
        for _ in range(2):
            assert await client.update_bms_status_data(1)

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, "reported once, not on every update"
    assert "cells 129-160 could not be read" in warnings[0].getMessage()
    voltages = client.data["bms1_cell_voltages"]
    assert [len(module["v"]) for module in voltages] == [32, 32, 32, 32, 0]
    assert voltages[0]["v"][0] == 3001
    assert client.data["bms1_max_c_v"] == 3.128
    assert [len(module["b"]) for module in client.data["bms1_cell_balancing"]] == [32, 32, 32, 32, 0]
    # cells not read keep their history
    assert client.data["bms1_max_history_cell_voltage_cells"][4]["v"] == history
    assert client.data["bms1_cell_voltages_max_history"][4]["v"] == history

    # all cells are back with the next successful second round
    device.second_round_supported = True
    device.cell_voltages = [3001 + i for i in range(160)]
    assert await client.update_bms_status_data(1)
    assert len(client.data["bms1_cell_voltages"][4]["v"]) == 32


def test_merge_cell_history() -> None:
    """The per-cell history tolerates missing cells, new modules and broken data."""
    current = [{"m": 1, "v": [3300, 3310]}, {"m": 2, "v": [3320]}]
    history = [{"m": 1, "v": [3350, 3200, 3400]}]
    assert merge_cell_history(history, current, max) == [{"m": 1, "v": [3350, 3310, 3400]}, {"m": 2, "v": [3320]}]
    assert merge_cell_history(history, current, min) == [{"m": 1, "v": [3300, 3200, 3400]}, {"m": 2, "v": [3320]}]
    assert merge_cell_history(None, current, max) == current
    assert merge_cell_history("broken", current, max) == current
    assert merge_cell_history([{"m": 1, "v": ["x", None]}, 7], current, max) == current
    # broken values after the current cells and a broken module number
    assert merge_cell_history([{"m": 1, "v": [3350, 3350, None]}], current, max) == current
    assert merge_cell_history([{"m": [1], "v": [3350, 3350]}], current, max) == current
