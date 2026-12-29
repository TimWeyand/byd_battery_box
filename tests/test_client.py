"""Tests for the Modbus client (decoding, log storage, error handling)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException, ModbusIOException

from custom_components.byd_battery_box import extmodbusclient
from custom_components.byd_battery_box.bydboxclient import LOG_FILES, BydBoxClient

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
    _, decoded = client.decode_log_data(1, datetime(2024, 1, 1), 21, bytearray(data))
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


async def test_init_lv_battery(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """LV batteries count towers from 0, which is expected and not logged as warning."""
    fake_byd.DEVICE.serial = "P021XXXXXXXXXXXXXXX"
    fake_byd.DEVICE.bat_type_id = 2  # LVS
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await c.init_data()
    assert c.data["bat_type"] == "LV"
    assert c.data["model"] == "LVS"
    assert c.data["towers"] == 3
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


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
    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(side_effect=ModbusIOException("io"))) as read:
        assert await client.read_holding_registers(1, 0, 1, retries=2) is None
    assert read.call_count == 3

    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(side_effect=RuntimeError("x"))):
        assert await client.read_holding_registers(1, 0, 1) is None

    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(return_value=fake_byd._Response([], error=True))):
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
        patch.object(fake_byd.FakeModbusTcpClient, "write_registers", AsyncMock(return_value=fake_byd._Response([], error=True))),
        pytest.raises(Exception, match="data error"),
    ):
        await client.write_registers(1, 0x0550, [1, 0x8100])


async def test_reconnect(client: BydBoxClient) -> None:
    """A lost connection is re-established before reading."""
    client._client.close()  # lost; after client.close() nothing reconnects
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

    assert "byd_log.json" in LOG_FILES
    assert os.path.splitext(LOG_FILES[0])[1] == ".csv"
    assert json.dumps(LOG_FILES)


async def test_unanswered_read_retried_on_new_connection(client: BydBoxClient) -> None:
    """A request the battery does not answer is retried on a new connection.

    The battery regularly stops answering on its connection and resets it
    10-20 s later; resending into the silent connection only waits for that.
    """
    real_read = fake_byd.FakeModbusTcpClient.read_holding_registers
    calls: list[bool] = []

    async def read(self: fake_byd.FakeModbusTcpClient, address: int, **kwargs: object) -> fake_byd._Response:
        calls.append(self.connected)
        if len(calls) == 1:
            raise ModbusIOException("no response")
        return await real_read(self, address, **kwargs)  # type: ignore[arg-type]

    with (
        patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", read),
        patch.object(fake_byd.FakeModbusTcpClient, "close", autospec=True, side_effect=fake_byd.FakeModbusTcpClient.close) as close,
    ):
        data = await client.read_holding_registers(1, 0, 1)
    assert data is not None
    assert close.call_count == 1
    assert calls == [True, True]


async def test_reconnect_repeats_short_attempts(client: BydBoxClient, caplog: pytest.LogCaptureFixture) -> None:
    """During the pause the battery ignores connection requests: attempts are cancelled and repeated silently."""
    real_read = fake_byd.FakeModbusTcpClient.read_holding_registers
    real_connect = fake_byd.FakeModbusTcpClient.connect
    reads = 0
    connects = 0

    async def read(self: fake_byd.FakeModbusTcpClient, address: int, **kwargs: Any) -> fake_byd._Response:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise ModbusIOException("no response")
        return await real_read(self, address, **kwargs)

    async def connect(self: fake_byd.FakeModbusTcpClient) -> bool:
        nonlocal connects
        connects += 1
        if connects <= 2:  # request lost, would wait for the TCP retransmission
            await asyncio.Event().wait()
        return await real_connect(self)

    with (
        patch.object(extmodbusclient, "RECONNECT_ATTEMPT", 0.05),
        patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", read),
        patch.object(fake_byd.FakeModbusTcpClient, "connect", connect),
    ):
        data = await client.read_holding_registers(1, 0, 1)
    assert data is not None
    assert connects == 3
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_reconnect_gives_up_after_window(client: BydBoxClient, caplog: pytest.LogCaptureFixture) -> None:
    """A battery that stays away ends the read after the reconnect window, without warnings from the client."""

    async def hang(self: fake_byd.FakeModbusTcpClient) -> bool:
        await asyncio.Event().wait()
        return False  # pragma: no cover

    with (
        patch.object(extmodbusclient, "RECONNECT_ATTEMPT", 0.02),
        patch.object(extmodbusclient, "RECONNECT_WINDOW", 0.1),
        patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", AsyncMock(side_effect=ModbusIOException("io"))),
        patch.object(fake_byd.FakeModbusTcpClient, "connect", hang),
    ):
        assert await client.read_holding_registers(1, 0, 1, retries=1) is None
    assert "Connection failed after" in caplog.text
    assert not [r for r in caplog.records if r.name.startswith("custom_components") and r.levelno >= logging.WARNING]


async def test_connect_repeats_short_attempts(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The first connection falls into a pause of the battery: short attempts, no warnings."""
    real_connect = fake_byd.FakeModbusTcpClient.connect
    connects = 0

    async def connect(self: fake_byd.FakeModbusTcpClient) -> bool:
        nonlocal connects
        connects += 1
        if connects <= 2:  # request ignored, would wait for the TCP retransmission
            await asyncio.Event().wait()
        return await real_connect(self)

    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    with (
        patch.object(extmodbusclient, "RECONNECT_ATTEMPT", 0.05),
        patch.object(fake_byd.FakeModbusTcpClient, "connect", connect),
    ):
        async with asyncio.timeout(5):
            assert await c.init_data()
    assert connects == 3
    assert "Connected after 3 attempts" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_connect_refused_is_tried_three_times(tmp_path: Path) -> None:
    """A refused connection is logged by pymodbus: three attempts, not one per pause for the whole window."""
    connect = AsyncMock(return_value=False)
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    with patch.object(fake_byd.FakeModbusTcpClient, "connect", connect), pytest.raises(Exception, match="Failed to connect"):  # noqa: B017
        await c.init_data()
    assert connect.await_count == 3


async def test_connect_paces_refused_attempts(tmp_path: Path) -> None:
    """Attempts after a refused connection start RECONNECT_ATTEMPT seconds apart."""
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    with (
        patch.object(extmodbusclient, "RECONNECT_ATTEMPT", 2),
        patch.object(fake_byd.FakeModbusTcpClient, "connect", AsyncMock(return_value=False)),
        patch("custom_components.byd_battery_box.extmodbusclient.asyncio.sleep", sleep),
        pytest.raises(Exception, match="Failed to connect"),  # noqa: B017
    ):
        await c.init_data()
    assert len(sleeps) == 2
    assert all(1.9 < s <= 2 for s in sleeps)


def _crc16(frame: bytes) -> bytes:
    crc = 0xFFFF
    for byte in frame:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "little")


@pytest.mark.usefixtures("socket_enabled")
async def test_silent_connection_with_real_pymodbus(caplog: pytest.LogCaptureFixture) -> None:
    """Real pymodbus client against a battery that ignores the first request.

    Like the BYD battery, the server keeps the silent connection open. The
    read must be answered on a new connection after one timeout instead of
    waiting for the battery to reset the connection.
    """

    connections = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        silent = connections == 1
        try:
            while request := await reader.readexactly(8):
                if silent:
                    continue
                count = int.from_bytes(request[4:6], "big")
                pdu = bytes([request[0], 3, count * 2]) + bytes(range(count * 2))
                writer.write(pdu + _crc16(pdu))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with patch.object(extmodbusclient, "AsyncModbusTcpClient", AsyncModbusTcpClient):
        client = extmodbusclient.ExtModbusClient("127.0.0.1", port, 1, 0.5, "rtu")
    try:
        await client.connect()
        start = time.monotonic()
        data = await client.read_holding_registers(1, 0, 2)
        elapsed = time.monotonic() - start
    finally:
        client.close()
        server.close()
        await server.wait_closed()
    assert data is not None
    assert data.registers == [0x0001, 0x0203]
    assert connections == 2
    assert elapsed < 2
    # the pause of the battery every ~100 s must not fill the Home Assistant log
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
