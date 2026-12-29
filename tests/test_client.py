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
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from modbus_connection import (
    ClientClosedError,
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusDesyncError,
    ModbusTimeoutError,
    ModbusUnit,
)
from modbus_connection.tmodbus import ModbusConnection

from custom_components.byd_battery_box import extmodbusclient
from custom_components.byd_battery_box.bydboxclient import LOG_FILES, BydBoxClient, BydBoxInitError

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


async def test_decode_stop_balancing_without_value(client: BydBoxClient) -> None:
    """Code 18 of an LVL holds 0xFFFF instead of the min cell voltage: no value.

    Real entries: LVL (BMS 1.17) and HVS (BMS 3.32), which reports the value.
    """
    lvl = bytes.fromhex("f70cf50c0000ffffffffffffffffffffffffffffffffff")
    _, decoded = client.decode_log_data(1, datetime(2024, 1, 1), 18, bytearray(lvl))
    assert "c_min_v" not in decoded
    # the other bytes are unknown for the LVL: shown as raw data
    assert decoded["desc"] == f"Not decoded: {lvl.hex()}"
    hvs = bytes.fromhex("000000000000000000000000000000000000000000910c")
    _, decoded = client.decode_log_data(1, datetime(2024, 1, 1), 18, bytearray(hvs))
    assert decoded["c_min_v"] == 3217
    assert "Cell min voltage: 3217 mV." in decoded["desc"]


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
    """Connection errors are raised (the connection is opened by the first request since 0.3.0)."""
    fake_byd.DEVICE.online = False
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    with pytest.raises(BydBoxInitError, match="base info"):
        await c.init_data()


async def test_init_fails_on_read_error(tmp_path: Path) -> None:
    """Read errors during init are raised."""
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    with (
        patch.object(fake_byd.FakeBydDevice, "read", return_value=fake_byd._Response([], error=True)),
        pytest.raises(BydBoxInitError, match="base info"),
    ):
        await c.init_data()


async def test_read_retries(client: BydBoxClient) -> None:
    """Errors are retried and finally give up."""
    unit = fake_byd.FakeModbusUnit
    with patch.object(unit, "read_holding_registers", AsyncMock(side_effect=ModbusDesyncError("desync"))) as read:
        assert await client.read_holding_registers(0, 1, retries=2) is None
    assert read.call_count == 3

    with patch.object(unit, "read_holding_registers", AsyncMock(side_effect=IllegalDataAddressError(message="error response"))):
        assert await client.read_holding_registers(0, 1, retries=1) is None
        assert await client.get_registers(0, 1) is None

    with patch.object(unit, "read_holding_registers", AsyncMock(return_value=[])):
        assert await client.get_registers(0, 1) is None

    with patch.object(unit, "read_holding_registers", AsyncMock(side_effect=ClientClosedError("closed"))) as read:
        assert await client.read_holding_registers(0, 1) is None
    assert read.call_count == 1


async def test_unexpected_errors_are_raised(client: BydBoxClient) -> None:
    """Errors that are not Modbus errors are bugs: not hidden by the retries."""
    with patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", AsyncMock(side_effect=RuntimeError("x"))), pytest.raises(RuntimeError):
        await client.read_holding_registers(0, 1)


@pytest.mark.parametrize(
    ("error", "calls"),
    [
        (IllegalDataAddressError(message="error response"), 1),
        (ModbusConnectionError("refused"), 1),
    ],
)
async def test_write_errors(client: BydBoxClient, error: Exception, calls: int) -> None:
    """Write errors are raised with a description and not repeated."""
    with (
        patch.object(fake_byd.FakeModbusUnit, "write_registers", AsyncMock(side_effect=error)) as write,
        pytest.raises(extmodbusclient.ModbusRequestError, match="write 0x0550"),
    ):
        await client.write_registers(0x0550, [1, 0x8100])
    assert write.call_count == calls


async def test_write_repeated_after_pause(client: BydBoxClient) -> None:
    """A write without answer is repeated when the battery answers again."""
    write = AsyncMock(side_effect=[ModbusTimeoutError("no answer"), None])
    with patch.object(fake_byd.FakeModbusUnit, "write_registers", write):
        await client.write_registers(0x0550, [1, 0x8100])
    assert write.call_count == 2


async def test_reconnect(client: BydBoxClient) -> None:
    """A dropped connection is opened again by the next request."""
    await client.disconnect()
    assert not client.connected
    assert await client.get_registers(0x0010, 2) is not None
    assert client.connected


async def test_close_own_connection(tmp_path: Path) -> None:
    """Without a unit of Home Assistant the client closes its own connection."""
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await c.init_data()
    await c.close()
    assert fake_byd.CONNECTIONS[0].closed
    assert c.data["serial"] == fake_byd.SERIAL


async def test_close_shared_unit(tmp_path: Path) -> None:
    """A unit of Home Assistant is only dropped, Home Assistant closes the connection."""
    connection = fake_byd.FakeModbusConnection(extmodbusclient.modbus_params(fake_byd.DEFAULT_HOST, 8080))
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 3, log_path=str(tmp_path), unit=cast(ModbusUnit, connection.for_unit(1)))
    await c.init_data()
    await c.close()
    assert connection.disconnects == 1
    assert not connection.closed


def test_modbus_params() -> None:
    """RTU over TCP, in the form Home Assistant shares the connection in (IPv6 bracketed)."""
    params = extmodbusclient.modbus_params("192.168.16.254", 8080)
    assert params.device == "socket://192.168.16.254:8080"
    assert params.framer == "rtu"
    assert params.baudrate == 115200
    assert extmodbusclient.modbus_params("fe80::1", 8080).device == "socket://[fe80::1]:8080"


async def test_connection_metrics(client: BydBoxClient) -> None:
    """Latency measurement updates the connection metrics."""
    assert client.get_connection_metrics()["connection_health"] is None  # not measured yet
    assert await client.health_monitor.measure_latency() is not None
    metrics = client.get_connection_metrics()
    assert metrics["connection_health"] == "healthy"
    assert metrics["consecutive_failures"] == 0

    with patch.object(client, "read_holding_registers", AsyncMock(side_effect=RuntimeError("x"))):
        assert await client.health_monitor.measure_latency() is None
    assert client.get_connection_metrics()["consecutive_failures"] == 1


async def test_connection_health_after_failed_first_measurement(client: BydBoxClient) -> None:
    """A first measurement without answer is a result: unhealthy, not unknown."""
    with patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", AsyncMock(side_effect=ModbusTimeoutError("no answer"))):
        assert await client.health_monitor.measure_latency() is None
    assert client.get_connection_metrics()["connection_health"] == "unhealthy"


async def test_bitmask_helpers(client: BydBoxClient) -> None:
    """Bitmask and string helpers."""
    mapping = {0: "a", 1: "b", 2: "c"}
    assert client.bitmask_to_strings(0b101, mapping) == ["a", "c"]
    assert client.bitmask_to_string(0, mapping, "Normal") == "Normal"
    assert client.strings_to_string(["x" * 10, "y" * 10], max_length=15).startswith("x")
    assert client.get_value_from_dict({1: "x"}, 2, "d") == "d"


def test_log_files_constant() -> None:
    """The json file is the primary storage."""

    assert "byd_log.json" in LOG_FILES
    assert os.path.splitext(LOG_FILES[0])[1] == ".csv"
    assert json.dumps(LOG_FILES)


async def test_pause_repeats_request_on_new_connection(client: BydBoxClient, caplog: pytest.LogCaptureFixture) -> None:
    """During the pause the battery answers neither requests nor connection attempts.

    The request is repeated, each time on a new connection, until the battery
    answers again; nothing is logged above debug level.
    """
    real_read = fake_byd.FakeModbusUnit.read_holding_registers
    reads = 0

    async def read(self: fake_byd.FakeModbusUnit, address: int, count: int) -> list[int]:
        nonlocal reads
        reads += 1
        if reads <= 3:  # request, then two connection attempts without answer
            raise ModbusTimeoutError("no answer")
        return await real_read(self, address, count)

    connection = fake_byd.CONNECTIONS[0]
    disconnects = connection.disconnects
    connection.connected = True
    with patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", read):
        data = await client.read_holding_registers(0, 1)
    assert data is not None
    assert reads == 4
    # the silent connection is dropped, not reused
    assert connection.disconnects == disconnects + 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_pause_gives_up_after_window(client: BydBoxClient, caplog: pytest.LogCaptureFixture) -> None:
    """A battery that stays away ends the request after the reconnect window, without warnings."""
    clock = 0.0

    async def no_answer(address: int, count: int) -> list[int]:
        nonlocal clock
        clock += 10  # every attempt ends after the timeout
        raise ModbusTimeoutError("no answer")

    read = AsyncMock(side_effect=no_answer)
    with (
        patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", read),
        patch.object(extmodbusclient, "_monotonic", lambda: clock),
    ):
        assert await client.read_holding_registers(0, 1, retries=1) is None
    # attempts start at 0, 10 and 20 s and end at 30 s: the window ends after 30 s
    assert read.call_count == 3
    assert "no response after 3 attempts" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_latency_measurement_does_not_wait_out_pause(client: BydBoxClient, caplog: pytest.LogCaptureFixture) -> None:
    """The latency measurement makes one attempt: a pause is no latency and must not delay the next update."""
    read = AsyncMock(side_effect=ModbusTimeoutError("no answer"))
    latency = client.health_monitor.last_latency
    with patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", read):
        assert await client.health_monitor.measure_latency() is None
    assert read.call_count == 1
    assert client.health_monitor.last_latency == latency
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_refused_connection_is_tried_retries_times(client: BydBoxClient) -> None:
    """A refused connection is not repeated for the whole window, one attempt every RECONNECT_ATTEMPT seconds."""
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    read = AsyncMock(side_effect=ModbusConnectionError("refused"))
    with (
        patch.object(extmodbusclient, "RECONNECT_ATTEMPT", 2),
        patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", read),
        patch("custom_components.byd_battery_box.extmodbusclient.asyncio.sleep", sleep),
    ):
        assert await client.read_holding_registers(0, 1) is None
    assert read.call_count == 4
    assert len(sleeps) == 3
    assert all(1.9 < s <= 2 for s in sleeps)


def _crc16(frame: bytes) -> bytes:
    crc = 0xFFFF
    for byte in frame:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "little")


async def _answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, silent: bool) -> None:
    """Answer read requests (function 3) like the BMU, or keep silent."""
    try:
        while request := await reader.readexactly(8):
            if silent:
                continue
            count = int.from_bytes(request[4:6], "big")
            pdu = bytes([request[0], 3, count * 2]) + bytes(range(count * 2))
            writer.write(pdu + _crc16(pdu))
            await writer.drain()
    except asyncio.IncompleteReadError, ConnectionError:
        pass
    finally:
        writer.close()


@pytest.mark.usefixtures("socket_enabled")
async def test_silent_connection_with_real_library(caplog: pytest.LogCaptureFixture) -> None:
    """Real modbus-connection (tmodbus) against a battery that ignores the first request.

    Like the BYD battery, the server keeps the silent connection open and
    resets it later. The read must be answered on a new connection after one
    timeout, and the reset of the dropped connection must not be logged.
    """
    connections = 0
    reset = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        silent = connections == 1
        if silent:
            # the battery resets the connection after its pause
            asyncio.get_running_loop().call_later(1, reset.set)
            asyncio.get_running_loop().call_later(1, writer.transport.abort)
        await _answer(reader, writer, silent)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    with patch.object(extmodbusclient, "ModbusConnection", ModbusConnection):
        client = extmodbusclient.ExtModbusClient("127.0.0.1", port, 1, 0.5)
    try:
        start = time.monotonic()
        data = await client.read_holding_registers(0, 2)
        elapsed = time.monotonic() - start
        await client.disconnect()
        await asyncio.wait_for(reset.wait(), 5)
        await asyncio.sleep(0.2)
    finally:
        await client.close()
        server.close()
        await server.wait_closed()
    assert data == [0x0001, 0x0203]
    assert connections == 2
    assert elapsed < 2
    # the pause of the battery every ~100 s must not fill the Home Assistant log
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.usefixtures("socket_enabled")
async def test_ignored_connection_requests_with_real_library(caplog: pytest.LogCaptureFixture) -> None:
    """Real modbus-connection (tmodbus) against a battery that ignores connection requests.

    A listening socket with a full accept queue drops connection requests
    like the battery during its pause. The attempts end silently after the
    timeout and are repeated until the battery accepts again.
    """
    import socket

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(0)
    listener.setblocking(False)
    port = listener.getsockname()[1]
    # fill the accept queue: further connection requests are dropped
    fillers = []
    for _ in range(2):
        filler = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        filler.setblocking(False)
        filler.connect_ex(("127.0.0.1", port))
        fillers.append(filler)
    await asyncio.sleep(0.1)

    server: asyncio.Server | None = None

    async def end_pause() -> None:
        nonlocal server
        await asyncio.sleep(1.5)
        server = await asyncio.start_server(lambda r, w: _answer(r, w, silent=False), sock=listener)
        for filler in fillers:
            filler.close()

    with patch.object(extmodbusclient, "ModbusConnection", ModbusConnection):
        client = extmodbusclient.ExtModbusClient("127.0.0.1", port, 1, 0.5)
    pause = asyncio.create_task(end_pause())
    try:
        data = await client.read_holding_registers(0, 1)
    finally:
        await pause
        await client.close()
        assert server is not None
        server.close()
        await server.wait_closed()
    assert data == [0x0001]
    assert "No response, attempt 2: could not open" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
