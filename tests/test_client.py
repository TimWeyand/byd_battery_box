"""Tests for the Modbus client (decoding, log storage, error handling)."""

from __future__ import annotations

import json
import os
import random
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pymodbus.exceptions import ConnectionException, ModbusIOException

from custom_components.byd_battery_box.bydboxclient import BydBoxClient

from . import fake_byd


@pytest.fixture
async def client(tmp_path: Path) -> BydBoxClient:
    """Connected client talking to the simulated battery."""
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await c.init_data()
    return c


@pytest.mark.parametrize("unit_id", [0, 1])
async def test_decode_all_log_codes(client: BydBoxClient, unit_id: int) -> None:
    """Every log code decodes random data without raising."""
    rnd = random.Random(unit_id)
    for code in range(256):
        for _ in range(5):
            data = bytearray(rnd.randrange(256) for _ in range(23))
            code_desc, decoded = client.decode_log_data(unit_id, datetime(2024, 1, 1), code, data)
            assert isinstance(code_desc, str)
            assert isinstance(decoded["desc"], str)


async def test_decode_unknown_inverter_in_log(client: BydBoxClient) -> None:
    """Unknown inverter ids in log entries do not break the log update."""
    data = bytearray(23)
    data[10] = 250
    _, decoded = client.decode_log_data(0, datetime(2024, 1, 1), 38, data)
    assert "Undefined" in decoded["desc"]


async def test_decode_additional_info_temp_ids(client: BydBoxClient) -> None:
    """Code 21 reads the max/min temperature cell ids from bytes 19 and 20.

    Real HVM entry: the live BMS status reported max temp id 1 and min temp
    id 60 (register 0x013C) at the same time.
    """
    data = bytes.fromhex("00000000000000001807600010031000007764013c0000")
    _, decoded = client.decode_log_data(1, datetime(2024, 1, 1), 21, data)
    assert decoded["c_max_v_n"] == 119
    assert decoded["c_min_v_n"] == 100
    assert decoded["c_max_t_n"] == 1
    assert decoded["c_min_t_n"] == 60
    assert "Cell max temp id: 1. Cell min temp id: 60." in decoded["desc"]


async def test_log_roundtrip(client: BydBoxClient, tmp_path: Path) -> None:
    """Logs are read from the battery, saved and loaded again."""
    assert await client.update_all_log_data()
    assert len(client.log) == 6
    # keep the simulated (old) entries: no retention
    client.save_log_entries(retention_days=100000)
    for name in ("byd_log.json", "byd_log.csv"):
        assert (tmp_path / name).is_file()
    assert len(client.get_log_list(20)) == 6

    other = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    assert other.update_log_from_file()
    assert other.data["log_entries"] == 6
    assert other.data["log"][0]["u"] in ("BMU", "BMS 1", "BMS 2")


async def test_log_retention(client: BydBoxClient) -> None:
    """Entries older than the retention period are removed."""
    assert await client.update_all_log_data()
    client.save_log_entries(retention_days=30)
    assert client.log == {}


async def test_load_invalid_log_file(tmp_path: Path) -> None:
    """A corrupt log file is ignored."""
    (tmp_path / "byd_log.json").write_text("{invalid")
    c = BydBoxClient("h", 8080, 1, 5, log_path=str(tmp_path))
    assert not c.update_log_from_file()
    assert c.log == {}


async def test_load_creates_folder(tmp_path: Path) -> None:
    """The log folder is created when missing."""
    path = tmp_path / "sub"
    c = BydBoxClient("h", 8080, 1, 5, log_path=str(path))
    assert not c.update_log_from_file()
    assert path.is_dir()


async def test_log_history_depth(client: BydBoxClient) -> None:
    """Log history reads stop when a page is not full."""
    assert await client.update_log_data(0, log_depth=5)
    writes = [r for r in fake_byd.DEVICE.requests if r == ("write", 0x05A0)]
    assert len(writes) == 1


async def test_bms_invalid_voltage(client: BydBoxClient) -> None:
    """Implausible BMS values are rejected."""
    fake_byd.DEVICE.cell_mv = 6000
    assert not await client.update_bms_status_data(1)


async def test_wait_for_response_timeout(client: BydBoxClient) -> None:
    """No ready response from the battery."""
    with patch.object(fake_byd.FakeBydDevice, "read", return_value=fake_byd._Response([0x1234])):
        assert not await client._wait_for_response(0x0551)


async def test_init_unknown_serial(tmp_path: Path) -> None:
    """Unknown battery types are reported but do not crash."""
    fake_byd.DEVICE.serial = "X99XXXXXXXXXXXXXXXX"
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await c.init_data()
    assert c.data["bat_type"] == "NA"
    assert c.data["model"] == "NA"


async def test_init_lv_battery(tmp_path: Path) -> None:
    """LV batteries count towers from 0."""
    fake_byd.DEVICE.serial = "P021XXXXXXXXXXXXXXX"
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await c.init_data()
    assert c.data["bat_type"] == "LV"
    assert c.data["towers"] == 3


async def test_init_fails_when_offline(tmp_path: Path) -> None:
    """Connection errors are raised."""
    fake_byd.DEVICE.online = False
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    with pytest.raises(Exception, match="Failed to connect"):  # noqa: B017
        await c.init_data()


async def test_init_fails_on_read_error(tmp_path: Path) -> None:
    """Read errors during init are raised."""
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    with (
        patch.object(fake_byd.FakeBydDevice, "read", return_value=fake_byd._Response([], error=True)),
        pytest.raises(Exception, match="base info"),
    ):
        await c.init_data()


async def test_read_retries(client: BydBoxClient) -> None:
    """IO errors are retried and finally give up."""
    with patch.object(
        fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(side_effect=ModbusIOException("io"))
    ) as read:
        assert await client.read_holding_registers(1, 0, 1, retries=2) is None
    assert read.call_count == 3

    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(side_effect=RuntimeError("x"))):
        assert await client.read_holding_registers(1, 0, 1) is None

    with patch.object(
        fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(return_value=fake_byd._Response([], error=True))
    ):
        assert await client.read_holding_registers(1, 0, 1, retries=1) is None
        assert await client.get_registers(0, 1) is None

    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(return_value=fake_byd._Response([]))):
        assert await client.get_registers(0, 1) is None


@pytest.mark.parametrize(
    ("error", "match"),
    [
        (ModbusIOException("io"), "IO error"),
        (ConnectionException("conn"), "no connection"),
        (RuntimeError("other"), "unknown error"),
    ],
)
async def test_write_errors(client: BydBoxClient, error: Exception, match: str) -> None:
    """Write errors are raised with a description."""
    with (
        patch.object(fake_byd.FakeModbusTcpClient, "write_registers", AsyncMock(side_effect=error)),
        pytest.raises(Exception, match=match),
    ):
        await client.write_registers(1, 0x0550, [1, 0x8100])


async def test_write_error_response(client: BydBoxClient) -> None:
    """Error responses of writes are raised."""
    with (
        patch.object(
            fake_byd.FakeModbusTcpClient, "write_registers", AsyncMock(return_value=fake_byd._Response([], error=True))
        ),
        pytest.raises(Exception, match="data error"),
    ):
        await client.write_registers(1, 0x0550, [1, 0x8100])


async def test_reconnect(client: BydBoxClient) -> None:
    """A lost connection is re-established before reading."""
    client.close()
    assert not client.connected
    assert await client.get_registers(0x0010, 2) is not None
    assert client.connected


async def test_connection_metrics(client: BydBoxClient) -> None:
    """Latency measurement updates the connection metrics."""
    assert client.get_connection_metrics()["connection_health"] == "unhealthy"
    assert await client.health_monitor.health_check()
    metrics = client.get_connection_metrics()
    assert metrics["connection_health"] == "healthy"
    assert metrics["consecutive_failures"] == 0

    client.busy = True
    assert await client.health_monitor.measure_latency() is None
    client.busy = False

    with patch.object(client, "read_holding_registers", AsyncMock(side_effect=RuntimeError("x"))):
        assert await client.health_monitor.measure_latency() is None
    assert client.get_connection_metrics()["consecutive_failures"] == 1


async def test_bitmask_helpers(client: BydBoxClient) -> None:
    """Bitmask and string helpers."""
    mapping = {0: "a", 1: "b", 2: "c"}
    assert client.bitmask_to_strings(0b101, mapping) == ["a", "c"]
    assert client.bitmask_to_string(0, mapping, "Normal") == "Normal"
    assert client.strings_to_string(["x" * 10, "y" * 10], max_length=15).startswith("x")
    assert client.get_value_from_dict({1: "x"}, 2, "d") == "d"
    assert client.strip_escapes("a\x00b") == "ab"


def test_log_files_constant() -> None:
    """The json file is the primary storage."""
    from custom_components.byd_battery_box.bydboxclient import LOG_FILES

    assert "byd_log.json" in LOG_FILES
    assert os.path.splitext(LOG_FILES[0])[1] == ".csv"
    assert json.dumps(LOG_FILES)
