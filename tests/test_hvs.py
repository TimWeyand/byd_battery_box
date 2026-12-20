"""Tests for the cell layout of HVS towers (32 cells and 12 sensors per module)."""

from __future__ import annotations

from pathlib import Path

from custom_components.byd_battery_box.bydboxclient import BydBoxClient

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
