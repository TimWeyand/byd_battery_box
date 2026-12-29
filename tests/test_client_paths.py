"""Tests for less common paths of the Modbus client."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.byd_battery_box.bydboxclient import BydBoxClient, BydBoxInitError

from . import fake_byd


async def _client(tmp_path: Path) -> BydBoxClient:
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await c.init_data()
    return c


@pytest.mark.parametrize(
    ("serial", "bat_type_id", "model"),
    [
        ("P030XXXXXXXXXXXXXXX", 0, "HVL"),
        ("P030XXXXXXXXXXXXXXX", 1, "HVM"),
        ("P030XXXXXXXXXXXXXXX", 2, "HVS"),
        ("P030XXXXXXXXXXXXXXX", 7, "NA"),
        ("P021XXXXXXXXXXXXXXX", 0, "LVL"),
        ("P021XXXXXXXXXXXXXXX", 2, "LVS"),
        ("P021XXXXXXXXXXXXXXX", 7, "NA"),
    ],
)
async def test_battery_models(tmp_path: Path, serial: str, bat_type_id: int, model: str) -> None:
    """Battery models are derived from serial and type id."""
    fake_byd.DEVICE.serial = serial
    fake_byd.DEVICE.bat_type_id = bat_type_id
    c = await _client(tmp_path)
    assert c.data["model"] == model
    assert c.data["inverter"]


async def test_inverter_models(tmp_path: Path) -> None:
    """Inverter lists per battery model."""
    c = await _client(tmp_path)
    assert c._get_inverter_model("LVS", 0)
    assert c._get_inverter_model("HVL", 0)
    assert c._get_inverter_model("HVM", 200).startswith("Unknown")


async def test_hv_tower_limit(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """HV systems have at most 3 towers; the warning names the reported number."""
    fake_byd.DEVICE.towers = 5
    c = await _client(tmp_path)
    assert c.data["towers"] == 3
    assert "BMU reports 5 towers" in caplog.text


async def test_ext_info_error(tmp_path: Path) -> None:
    """Errors reading the extended info are raised."""
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    real_read = fake_byd.FakeBydDevice.read

    def _read(self: fake_byd.FakeBydDevice, address: int, count: int) -> fake_byd._Response:
        if address == 0x0010:
            return fake_byd._Response([], error=True)
        return real_read(self, address, count)

    with patch.object(fake_byd.FakeBydDevice, "read", _read), pytest.raises(BydBoxInitError, match="ext info"):
        await c.init_data()
    with (
        patch.object(c, "update_ext_info_data", AsyncMock(side_effect=RuntimeError)),
        pytest.raises(BydBoxInitError, match="ext info"),
    ):
        await c.init_data()


async def test_bmu_status_errors(tmp_path: Path) -> None:
    """BMU status read errors."""
    c = await _client(tmp_path)
    with patch.object(c, "get_registers", AsyncMock(return_value=None)):
        assert not await c.update_bmu_status_data()
    regs = fake_byd.DEVICE.bmu_status_regs()
    regs[10] = 1
    with patch.object(c, "get_registers", AsyncMock(return_value=regs)):
        assert await c.update_bmu_status_data()


async def test_bms_status_errors(tmp_path: Path) -> None:
    """BMS status read errors."""
    c = await _client(tmp_path)
    with patch.object(c, "_wait_for_response", AsyncMock(return_value=False)):
        assert not await c.update_bms_status_data(1)
    with patch.object(c, "get_registers", AsyncMock(return_value=None)):
        assert not await c.update_bms_status_data(1)
    with patch.object(c, "get_registers", AsyncMock(return_value=[0] * 10)):
        assert not await c.update_bms_status_data(1)
    with patch.object(c, "update_bms_status_data", AsyncMock(return_value=False)):
        assert not await c.update_all_bms_status_data()
    with patch.object(c, "update_bms_status_data", AsyncMock(side_effect=RuntimeError)):
        assert not await c.update_all_bms_status_data()
    # unusual register values are only logged
    regs = fake_byd.DEVICE.bms_status_regs(1)
    regs[22] = 1
    regs[23] = 0
    with patch.object(fake_byd.FakeBydDevice, "bms_status_regs", return_value=regs):
        assert await c.update_bms_status_data(1)


async def test_cell_history_is_merged(tmp_path: Path) -> None:
    """Per-cell min/max history is kept across updates."""
    c = await _client(tmp_path)
    assert await c.update_bms_status_data(1)
    first_max = c.data["bms1_max_history_cell_voltage"]
    fake_byd.DEVICE.cell_mv = 3200
    assert await c.update_bms_status_data(1)
    assert c.data["bms1_max_history_cell_voltage"] == first_max
    assert c.data["bms1_min_history_cell_voltage"] < 3.2
    fake_byd.DEVICE.cell_mv = 3500
    assert await c.update_bms_status_data(1)
    assert c.data["bms1_max_history_cell_voltage"] > first_max
    assert max(c.data["bms1_cell_voltages_max_history"][0]["v"]) >= 3500

    # shape changes and invalid history values reset the history
    c.data["bms1_cell_voltages_max_history"] = [{"m": 9, "v": [1]}]
    assert await c.update_bms_status_data(1)
    assert c.data["bms1_cell_voltages_max_history"][0]["m"] == 1
    c.data["bms1_cell_voltages_max_history"][0]["v"] = ["x"] * 16
    c.data["bms1_max_history_c_v"] = "x"
    assert await c.update_bms_status_data(1)
    assert isinstance(c.data["bms1_max_history_c_v"], float)


async def test_log_errors(tmp_path: Path) -> None:
    """Log read errors."""
    c = await _client(tmp_path)
    with patch.object(c, "write_registers", AsyncMock(side_effect=RuntimeError)):
        assert await c._read_log_data_unit(0) is None
        assert not await c.update_log_data(0)
    with patch.object(c, "_wait_for_response", AsyncMock(return_value=False)):
        assert await c._read_log_data_unit(0) is None
    with patch.object(c, "get_registers", AsyncMock(return_value=None)):
        assert await c._read_log_data_unit(0) is None
    with patch.object(c, "get_registers", AsyncMock(return_value=[0] * 10)):
        assert await c._read_log_data_unit(0) is None
    with patch.object(c, "update_log_data", AsyncMock(side_effect=RuntimeError)):
        assert not await c.update_all_log_data()


@pytest.mark.parametrize(
    ("date_regs", "entries"),
    [
        ([(1 << 8) | 255, (5 << 8) | 10, (12 << 8) | 30], 0),  # invalid year
        ([(1 << 8) | 24, (0 << 8) | 10, (12 << 8) | 30], 2),  # invalid month
        ([(1 << 8) | 24, (5 << 8) | 0, (12 << 8) | 30], 2),  # invalid day
        ([(1 << 8) | 24, (5 << 8) | 10, (25 << 8) | 30], 0),  # invalid hour
    ],
)
async def test_invalid_log_dates(tmp_path: Path, date_regs: list[int], entries: int) -> None:
    """Invalid dates in log entries are corrected or skipped."""
    c = await _client(tmp_path)
    real = fake_byd.FakeBydDevice.log_regs

    def _log_regs(self: fake_byd.FakeBydDevice, unit_id: int) -> list[int]:
        regs = real(self, unit_id)
        for e in range(2):
            regs[1 + e * 15 : 1 + e * 15 + 3] = date_regs
        return regs

    with patch.object(fake_byd.FakeBydDevice, "log_regs", _log_regs):
        assert await c._read_log_data_unit(0) == entries


async def test_log_history_multiple_pages(tmp_path: Path) -> None:
    """Full pages continue the history download."""
    c = await _client(tmp_path)
    with patch.object(c, "_read_log_data_unit", AsyncMock(side_effect=[20, 20, 3])) as read:
        assert await c.update_log_data(1, log_depth=5)
    assert read.call_count == 3


async def test_wait_for_response_errors(tmp_path: Path) -> None:
    """Errors while waiting for the ready response are retried."""
    c = await _client(tmp_path)
    responses: list[object] = [
        None,
        RuntimeError("x"),
        [0x8801],
    ]
    with patch.object(c, "read_holding_registers", AsyncMock(side_effect=responses)):
        assert await c._wait_for_response(0x0551)


async def test_balancing_totals(tmp_path: Path) -> None:
    """Balancing counts are summed up from the BMS logs (code 17)."""
    c = await _client(tmp_path)
    data = bytearray(23)
    data[0] = 0b11  # cells 0 and 1
    c.log = {f"k{i}": {"ts": datetime(2024, 1, 1).timestamp(), "u": 1, "c": 17, "data": data.hex()} for i in range(3)}
    c.log["bmu"] = {"ts": datetime(2024, 1, 1).timestamp(), "u": 0, "c": 17, "data": data.hex()}
    c._update_balancing_cells_totals()
    assert c.data["bms1_b_total"] == 3
    assert c.data["bms1_b_cells_total"][0]["bct"][:3] == [3, 3, 0]
    assert c.data["bms2_b_total"] == 0

    c.log = {"bad": {"ts": 0, "u": 1, "c": 17, "data": "zz"}}
    c._update_balancing_cells_totals()  # logged, no exception


@pytest.mark.parametrize("value", [0, 1, 2, 3, 255])
@pytest.mark.parametrize("unit_id", [0, 1])
async def test_decode_patterns(tmp_path: Path, unit_id: int, value: int) -> None:
    """Uniform byte patterns reach the alternative branches of the decoders."""
    c = BydBoxClient("h", 8080, 1, 5, log_path=str(tmp_path))
    for code in range(256):
        for data in (bytearray([value] * 23), bytearray([0, value, value] + [0] * 20)):
            _, decoded = c.decode_log_data(unit_id, datetime(2024, 1, 1), code, data)
            assert isinstance(decoded["desc"], str)


async def test_decode_time_sync(tmp_path: Path) -> None:
    """Valid time sync entries contain the new time."""
    c = BydBoxClient("h", 8080, 1, 5, log_path=str(tmp_path))
    data = bytearray([24, 5, 10, 12, 30, 15] + [0] * 17)
    decoded = c.decode_bms_log_data(datetime(2024, 1, 1), 111, data)
    assert decoded["nt"] == datetime(2024, 5, 10, 12, 30, 15)


async def test_convert_from_registers(tmp_path: Path) -> None:
    """Register conversion helpers decode like the pymodbus helpers used before 0.3.0."""
    c = BydBoxClient("h", 8080, 1, 5, log_path=str(tmp_path))
    assert c.regs_string([0x4142, 0x4300]) == "ABC"
    assert c.regs_string([0x5030, 0x335F, 0x0000]) == "P03_"
    assert c.regs_uint16([0xFFFE]) == 0xFFFE
    assert c.regs_int16([0xFFFE]) == -2
    assert c.regs_int16([0x7FFF]) == 0x7FFF
    assert c.regs_uint32_le([1, 2]) == 0x00020001
    assert c.regs_uint32_le([0xFFFF, 0xFFFF]) == 0xFFFFFFFF
    assert c.convert_from_byte_uint16(bytearray(1), 5) == 0
    assert c.convert_from_byte_int16(bytearray(1), 5) == 0
    assert c.convert_from_byte_uint16(bytearray([1, 2]), 0, "LE") == 0x0201
    assert c.convert_from_byte_int16(bytearray([0xFE, 0xFF]), 0, "LE") == -2


async def test_log_folder_error(tmp_path: Path) -> None:
    """The log folder cannot be created."""
    blocker = tmp_path / "file"
    blocker.write_text("x")
    c = BydBoxClient("h", 8080, 1, 5, log_path=str(blocker / "sub"))
    assert not c.update_log_from_file()


async def test_latency_average(tmp_path: Path) -> None:
    """The average latency is a rolling value."""
    c = await _client(tmp_path)
    await c.health_monitor.measure_latency()
    await c.health_monitor.measure_latency()
    assert c.health_monitor.avg_latency is not None


async def test_cells_and_temperature_sensors_per_module(tmp_path: Path) -> None:
    """HVM modules have 16 cells and 8 temperature sensors (were swapped, #16)."""
    c = await _client(tmp_path)
    assert c.data["cells"] == 16
    assert c.data["sensors_t"] == 8


async def test_latency_in_milliseconds(tmp_path: Path) -> None:
    """The latency sensors have the unit ms, the monitor measures seconds."""
    c = await _client(tmp_path)
    c.health_monitor.last_latency = 0.0123
    c.health_monitor.avg_latency = 0.02
    metrics = c.get_connection_metrics()
    assert metrics["last_latency"] == 12.3
    assert metrics["avg_latency"] == 20.0


async def test_lvl_one_bms_per_battery(tmp_path: Path) -> None:
    """LVL: every battery is a BMS with one module, energy in Wh (PR #19)."""
    fake_byd.DEVICE.serial = "P021XXXXXXXXXXXXXXX"
    fake_byd.DEVICE.bat_type_id = 0
    fake_byd.DEVICE.towers = 1
    fake_byd.DEVICE.modules = 8
    c = await _client(tmp_path)
    assert c.data["model"] == "LVL"
    assert c.data["towers"] == 8
    assert c.data["modules"] == 1
    assert c.data["cells"] == 16
    assert c.data["sensors_t"] == 8
    assert c.data["capacity"] == pytest.approx(8 * 15.36)

    assert await c.update_bmu_status_data()
    assert c.data["charge_lfte"] == pytest.approx(123.456)

    assert await c.update_bms_status_data(8)
    temps = c.data["bms8_cell_temps"]
    assert len(temps) == 1
    assert len(temps[0]["t"]) == 8
    assert len(temps[0]["x"]) == 3
    assert len(c.data["bms8_cell_voltages"][0]["v"]) == 16

    # balancing totals of all batteries (more than 3 BMS)
    c.log = {"k": {"ts": datetime(2026, 1, 1).timestamp(), "u": 8, "c": 17, "data": "00" * 32}}
    c._update_balancing_cells_totals()
    assert c.data["bms8_b_total"] == 1


async def test_hvm_temperatures_unchanged(tmp_path: Path) -> None:
    """Other models get no extra temperature list."""
    c = await _client(tmp_path)
    assert await c.update_bms_status_data(1)
    temps = c.data["bms1_cell_temps"]
    assert all("x" not in m and len(m["t"]) == 8 for m in temps)


async def test_tower_round_ends_after_two_failed_towers(tmp_path: Path) -> None:
    """Two towers in a row without answer end the round (BMU overloaded): the others are retried later.

    A single busy tower is skipped, but every one costs about 11 s; an
    overloaded BMU must not hold up the update for all towers.
    """
    c = await _client(tmp_path)
    c._bms_qty = 5
    requested: list[int] = []
    broken = {2, 3}

    async def tower(bms_id: int) -> bool | None:
        requested.append(bms_id)
        return bms_id not in broken

    with patch.object(c, "update_bms_status_data", tower), patch("custom_components.byd_battery_box.bydboxclient.asyncio.sleep", AsyncMock()):
        assert not await c.update_all_bms_status_data()
        assert requested == [1, 2, 3]
        assert c.failed_bms_ids == [2, 3, 4, 5]
        # a single failed tower does not end the round
        requested.clear()
        broken = {2}
        assert not await c.update_all_bms_status_data()
        assert requested == [1, 2, 3, 4, 5]
        assert c.failed_bms_ids == [2]
