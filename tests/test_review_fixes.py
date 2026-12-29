"""Regression tests: pymodbus versions, closing the connection, reconfigure, log files."""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
import os
import threading
import traceback
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException, ModbusIOException
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.byd_battery_box import bydboxclient, extmodbusclient
from custom_components.byd_battery_box.bydboxclient import BydBoxClient

from . import fake_byd
from .conftest import get_state, setup_integration
from .test_client import _crc16

ROOT = Path(__file__).parent.parent
DOMAIN = "byd_battery_box"


@pytest.fixture
async def client(tmp_path: Path) -> BydBoxClient:
    """Connected client talking to the simulated battery."""
    c = BydBoxClient(fake_byd.DEFAULT_HOST, 8080, 1, 5, log_path=str(tmp_path))
    await c.init_data()
    return c


async def _wait_for(event: asyncio.Event) -> None:
    async with asyncio.timeout(5):
        await event.wait()


# ----------------------------------------------------------------------
# pymodbus versions
# ----------------------------------------------------------------------
# public names that exist in all supported pymodbus versions (3.11 to 3.17)
PYMODBUS_NAMES = {
    ("pymodbus", "FramerType"),
    ("pymodbus.client", "AsyncModbusTcpClient"),
    ("pymodbus.exceptions", "ConnectionException"),
    ("pymodbus.exceptions", "ModbusIOException"),
}


def test_pymodbus_imports() -> None:
    """Only names that exist in all supported pymodbus versions are imported.

    The PDU classes and helpers (pymodbus.pdu) were moved and renamed several
    times, so the integration must not depend on them. A list, because the
    installed version may still have a name that a newer one removed.
    """
    found = set()
    for path in [*(ROOT / "custom_components" / DOMAIN).glob("*.py"), *(ROOT / "scripts").glob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert not [a.name for a in node.names if a.name.split(".")[0] == "pymodbus"], path.name
            if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "pymodbus":
                found |= {(node.module, alias.name) for alias in node.names}
    assert found == PYMODBUS_NAMES
    for module, name in PYMODBUS_NAMES:
        assert hasattr(importlib.import_module(module), name), f"{module}: {name}"


async def test_new_connection_uses_new_pymodbus_client(client: BydBoxClient) -> None:
    """Pymodbus 3.17 lets a request wait for the answer of a cancelled one, even on a new connection."""
    old = client._client
    client._client.close()  # connection lost
    assert await client.get_registers(0x0010, 2) is not None
    assert client._client is not old


# ----------------------------------------------------------------------
# closing the connection
# ----------------------------------------------------------------------
class _Pause:
    """State of a simulated pause of the battery."""

    def __init__(self) -> None:
        self.ended = asyncio.Event()
        self.attempts = 0
        self.attempted = asyncio.Event()


@contextmanager
def _pause() -> Generator[_Pause]:
    """Let the battery ignore requests until ``ended``; a waiting connection attempt is accepted then."""
    pause = _Pause()
    real_connect = fake_byd.FakeModbusTcpClient.connect
    real_read = fake_byd.FakeModbusTcpClient.read_holding_registers

    async def connect(self: fake_byd.FakeModbusTcpClient) -> bool:
        pause.attempts += 1
        pause.attempted.set()
        await pause.ended.wait()
        return await real_connect(self)

    async def read(self: fake_byd.FakeModbusTcpClient, address: int, **kwargs: Any) -> fake_byd._Response:
        if not pause.ended.is_set():
            raise ModbusIOException("no response")
        return await real_read(self, address, **kwargs)

    with (
        patch.object(fake_byd.FakeModbusTcpClient, "connect", connect),
        patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", read),
    ):
        yield pause


async def test_close_ends_reconnect(client: BydBoxClient) -> None:
    """A read that waits for the end of a pause does not reconnect after close()."""
    with _pause() as pause:
        read = asyncio.create_task(client.get_registers(0x0500, 21))
        await _wait_for(pause.attempted)
        client.close()
        pause.ended.set()
        with pytest.raises(ConnectionError):
            await read
        assert pause.attempts == 1
        # later operations of the old client do not connect either
        with pytest.raises(ConnectionError):
            await client.update_bmu_status_data()
        with pytest.raises(ConnectionError):
            await client.write_registers(1, 0x0550, [1, 0x8100])
        assert await client.health_monitor.measure_latency() is None
        assert pause.attempts == 1
    assert not client.connected
    assert fake_byd.DEVICE.connection is None

    # only the owner opens the connection again
    assert await client.connect()
    assert await client.update_bmu_status_data()


async def test_close_while_attempt_expires(client: BydBoxClient) -> None:
    """Closing at the moment a connection attempt times out works like at any other time."""
    attempts = 0

    async def connect(self: fake_byd.FakeModbusTcpClient) -> bool:
        nonlocal attempts
        attempts += 1
        try:
            await asyncio.Event().wait()
        finally:
            client.close()
        return False  # pragma: no cover

    client._client.close()  # connection lost
    with (
        patch.object(extmodbusclient, "RECONNECT_ATTEMPT", 0.02),
        patch.object(fake_byd.FakeModbusTcpClient, "connect", connect),
        pytest.raises(ConnectionError),
    ):
        await client.get_registers(0x0500, 21)
    assert attempts == 1


async def test_close_when_attempt_succeeds(client: BydBoxClient) -> None:
    """Closing in the same moment in which the battery accepts the connection does not count as connected."""
    client._client.close()  # connection lost
    with _pause() as pause:
        connect = asyncio.create_task(client.connect())
        await _wait_for(pause.attempted)
        pause.ended.set()  # the attempt continues after close(), but before its cancellation
        client.close()
        with pytest.raises(ConnectionError):
            await connect
        assert pause.attempts == 1
    assert not client.connected


async def test_updates_after_close_log_no_errors(client: BydBoxClient, caplog: pytest.LogCaptureFixture) -> None:
    """Updates that are cut off by an unload end quietly."""
    client.close()
    assert not await client.update_all_bms_status_data()
    assert not await client.update_all_log_data()
    assert not await client._wait_for_response(0x0551)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_unload_during_health_check(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A health check that is still reconnecting leaves no connection after the unload."""
    await setup_integration(hass, mock_entry)
    client = mock_entry.runtime_data.client
    with _pause() as pause, patch("custom_components.byd_battery_box.coordinator.CLOSE_TIMEOUT", 0.05):
        check = asyncio.create_task(client.health_monitor.measure_latency())
        await _wait_for(pause.attempted)
        assert await hass.config_entries.async_unload(mock_entry.entry_id)
        pause.ended.set()
        assert await check is None
        assert pause.attempts == 1
        assert fake_byd.DEVICE.connection is None
        # the battery is free for the reloaded entry
        fake_byd.DEVICE.single_connection = True
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    assert mock_entry.state is ConfigEntryState.LOADED


class _SilentServer:
    """Battery that accepts connections but never answers."""

    def __init__(self) -> None:
        self.port = 0
        self.connections = 0
        self.open = 0
        self.requested = asyncio.Event()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self.open += 1
        try:
            while await reader.read(256):
                self.requested.set()
        except ConnectionError:
            pass
        finally:
            self.open -= 1
            writer.close()


@asynccontextmanager
async def _silent_server() -> AsyncGenerator[tuple[_SilentServer, extmodbusclient.ExtModbusClient]]:
    """Real pymodbus client connected to a silent server."""
    state = _SilentServer()
    server = await asyncio.start_server(state.handle, "127.0.0.1", 0)
    with patch.object(extmodbusclient, "AsyncModbusTcpClient", AsyncModbusTcpClient):
        client = extmodbusclient.ExtModbusClient("127.0.0.1", server.sockets[0].getsockname()[1], 1, 0.3, "rtu")
    try:
        await client.connect()
        yield state, client
    finally:
        client.close()
        server.close()
        await server.wait_closed()


@pytest.mark.usefixtures("socket_enabled")
async def test_cancelled_read_stays_cancelled() -> None:
    """Pymodbus up to 3.13 turns a cancellation into ModbusIOException: no retry on a new connection."""
    async with _silent_server() as (server, client):
        read = asyncio.create_task(client.read_holding_registers(1, 0, 2))
        await _wait_for(server.requested)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        assert server.connections == 1


@pytest.mark.usefixtures("socket_enabled")
async def test_close_during_request_with_real_pymodbus() -> None:
    """Closing while a request is unanswered closes the socket for good."""
    async with _silent_server() as (server, client):
        read = asyncio.create_task(client.read_holding_registers(1, 0, 2))
        await _wait_for(server.requested)
        client.close()
        with pytest.raises(ConnectionError):
            await read
        await asyncio.sleep(0.3)  # pymodbus reconnects by itself after 0.1 s
        assert server.connections == 1
        assert server.open == 0
        assert not client.connected


# ----------------------------------------------------------------------
# log history download
# ----------------------------------------------------------------------
async def test_log_history_locks_client(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """No health check runs during a log history download, the lock is released afterwards."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    client = coordinator.client
    latencies: list[float | None] = []

    async def download(unit_id: int, log_depth: int = 1) -> bool:
        latencies.append(await client.health_monitor.measure_latency())
        assert client.busy
        return True

    coordinator.start_update_log_history(0, 5)
    with patch.object(client, "update_log_data", download):
        await coordinator.async_refresh()
    assert latencies == [None]
    assert not client.busy
    await coordinator.async_refresh()
    assert coordinator.last_update_success


async def test_log_history_ends_after_close(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A running download does not reconnect after the connection was closed."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    real_read = fake_byd.FakeBydDevice.read
    closed = False

    def read(self: fake_byd.FakeBydDevice, address: int, count: int) -> fake_byd._Response:
        nonlocal closed
        if address == 0x05A8 and not closed:
            closed = True
            coordinator.client.close()
        return real_read(self, address, count)

    coordinator.start_update_log_history(0, 5)
    with patch.object(fake_byd.FakeBydDevice, "read", read):
        await coordinator.async_refresh()
    assert not coordinator.log_history_pending
    assert not coordinator.client.connected
    assert fake_byd.DEVICE.connection is None


# ----------------------------------------------------------------------
# new battery without charged energy
# ----------------------------------------------------------------------
async def test_no_charged_energy(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The efficiency is unknown while the charged energy is 0, everything else is available."""
    real_bmu = fake_byd.FakeBydDevice.bmu_status_regs
    real_bms = fake_byd.FakeBydDevice.bms_status_regs

    def bmu(self: fake_byd.FakeBydDevice) -> list[int]:
        regs = real_bmu(self)
        regs[17:21] = [0, 0, 0, 0]
        return regs

    def bms(self: fake_byd.FakeBydDevice, bms_id: int) -> list[int]:
        regs = real_bms(self, bms_id)
        if bms_id == 1:
            regs[15:19] = [0, 0, 0, 0]
        return regs

    with patch.object(fake_byd.FakeBydDevice, "bmu_status_regs", bmu), patch.object(fake_byd.FakeBydDevice, "bms_status_regs", bms):
        await setup_integration(hass, mock_entry)
    assert mock_entry.state is ConfigEntryState.LOADED
    assert get_state(hass, "sensor.efficiency").state == "unknown"
    assert float(get_state(hass, "sensor.charge_total_energy").state) == 0
    assert get_state(hass, "sensor.state_of_charge").state == "87"
    assert get_state(hass, "sensor.bms_1_efficiency").state == "unknown"
    assert get_state(hass, "sensor.bms_1_state_of_charge").state == "87.0"
    assert get_state(hass, "sensor.bms_2_efficiency").state == "90.0"


# ----------------------------------------------------------------------
# reconfigure
# ----------------------------------------------------------------------
async def _start_reconfigure(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    assert result["type"] is FlowResultType.FORM
    return str(result["flow_id"])


async def _assert_works(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert get_state(hass, "sensor.state_of_charge").state == "87"
    assert fake_byd.DEVICE.connection is not None
    assert entry.runtime_data.client.connected
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success


async def test_reconfigure_single_connection(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The running connection is released before the new settings are checked."""
    fake_byd.DEVICE.single_connection = True
    fake_byd.DEVICES["battery.local"] = fake_byd.DEVICE
    await setup_integration(hass, mock_entry)
    flow_id = await _start_reconfigure(hass, mock_entry)
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "battery.local", "port": 8080, "unit_id": 1})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await _assert_works(hass, mock_entry)
    assert mock_entry.data["host"] == "battery.local"


async def test_reconfigure_failure_keeps_entry_working(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """After a failed check the entry works again, and the form can be corrected right away."""
    fake_byd.DEVICE.single_connection = True
    fake_byd.DEVICES["battery.local"] = fake_byd.DEVICE
    fake_byd.DEVICES["offline.local"] = fake_byd.FakeBydDevice(online=False)
    await setup_integration(hass, mock_entry)
    flow_id = await _start_reconfigure(hass, mock_entry)
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "offline.local", "port": 8080, "unit_id": 1})
    assert result["errors"] == {"base": "cannot_connect"}
    await _assert_works(hass, mock_entry)

    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "offline.local", "port": 8080, "unit_id": 1})
    assert result["errors"] == {"base": "cannot_connect"}
    # while the entry is still loading again
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "battery.local", "port": 8080, "unit_id": 1})
    assert result["reason"] == "reconfigure_successful"
    await _assert_works(hass, mock_entry)


async def test_reconfigure_wrong_device_keeps_entry_working(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The flow aborts for another battery, the entry works again with its settings."""
    fake_byd.DEVICE.single_connection = True
    await setup_integration(hass, mock_entry)
    flow_id = await _start_reconfigure(hass, mock_entry)
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "10.0.0.9", "port": 8080, "unit_id": 1})
    assert result["reason"] == "wrong_device"
    await _assert_works(hass, mock_entry)
    assert mock_entry.data["host"] == fake_byd.DEFAULT_HOST


# ----------------------------------------------------------------------
# connection health, log files
# ----------------------------------------------------------------------
async def test_connection_healthy_after_setup(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The first state is correct, not only the one after the first health check."""
    await setup_integration(hass, mock_entry)
    assert get_state(hass, "sensor.connection_health").state == "healthy"


async def test_connection_unhealthy_without_answers(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A battery that accepts connections but does not answer becomes unhealthy, also in the sensors."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", side_effect=ModbusIOException("no response")):
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        for failures, health in ((1, "healthy"), (2, "healthy"), (3, "unhealthy")):
            await coordinator._async_measure_latency()
            assert get_state(hass, "sensor.consecutive_failures").state == str(failures)
            assert get_state(hass, "sensor.connection_health").state == health

    await coordinator._async_measure_latency()
    assert get_state(hass, "sensor.consecutive_failures").state == "0"
    assert get_state(hass, "sensor.connection_health").state == "healthy"


def _write_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "log files" in r.getMessage()]


async def test_log_file_write_errors(hass: HomeAssistant, mock_entry: MockConfigEntry, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Log files that cannot be written do not fail the update and are reported once."""
    files = [tmp_path / DOMAIN / name for name in ("byd_log.csv", "byd_log.json")]
    for path in files:
        path.mkdir(parents=True)  # cannot be opened for writing
    await setup_integration(hass, mock_entry)
    assert mock_entry.state is ConfigEntryState.LOADED

    async def update() -> None:
        coordinator = mock_entry.runtime_data
        coordinator._last_log_update = dt_util.utc_from_timestamp(0)
        coordinator.client.log.clear()  # new entries
        await coordinator.async_refresh()
        assert coordinator.last_update_success

    await update()
    assert get_state(hass, "sensor.state_of_charge").state == "87"
    assert len(_write_warnings(caplog)) == 1

    # one of the files still fails: not reported again
    files[0].rmdir()
    await update()
    await update()
    assert files[0].is_file()
    assert len(_write_warnings(caplog)) == 1

    # written again, a new problem is reported again
    files[1].rmdir()
    await update()
    assert files[1].is_file()
    files[1].unlink()
    files[1].mkdir()
    await update()
    assert len(_write_warnings(caplog)) == 2


async def test_log_kept_in_memory_on_write_error(client: BydBoxClient, tmp_path: Path) -> None:
    """The log entries stay available when they cannot be stored."""
    for name in ("byd_log.csv", "byd_log.json"):
        (tmp_path / name).mkdir()
    assert await client.update_all_log_data()
    client.save_log_entries(retention_days=100000)
    assert len(client.log) == 6


async def test_full_disk_keeps_stored_log(client: BydBoxClient, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The stored log is only replaced by a completely written file."""
    assert await client.update_all_log_data()
    client.save_log_entries(retention_days=100000)
    stored = {path.name: path.read_text() for path in tmp_path.iterdir()}
    assert set(stored) == {"byd_log.csv", "byd_log.json"}
    assert all(stored.values())

    def open_full(path: str, mode: str, **kwargs: Any) -> Any:
        Path(path).write_text("")  # created or truncated like on a full disk
        return open("/dev/full", "w", **kwargs)

    client.log["new"] = dict(next(iter(client.log.values())))
    with patch("custom_components.byd_battery_box.bydboxclient.open", open_full, create=True):
        client.save_log_entries(retention_days=100000)
        client.save_log_entries(retention_days=100000)
    assert {path.name: path.read_text() for path in tmp_path.iterdir()} == stored
    assert len(client.log) == 7
    assert len(_write_warnings(caplog)) == 1
    assert "No space left on device" in _write_warnings(caplog)[0]

    client.save_log_entries(retention_days=100000)
    assert '"new"' in (tmp_path / "byd_log.json").read_text()


def test_replaced_file_keeps_link_and_mode(tmp_path: Path) -> None:
    """A linked log file stays a link, restricted permissions stay restricted."""
    target = tmp_path / "target.json"
    target.write_text("old")
    target.chmod(0o600)
    link = tmp_path / "byd_log.json"
    link.symlink_to(target)
    with bydboxclient._replace_file(str(link)) as file:
        file.write("new")
    assert link.is_symlink()
    assert target.read_text() == "new"
    assert target.stat().st_mode & 0o777 == 0o600
    assert set(tmp_path.iterdir()) == {target, link}


def test_leftover_temporary_file(tmp_path: Path) -> None:
    """A file or link left under the temporary name is replaced, not followed."""
    other = tmp_path / "other"
    other.write_text("keep")
    log = tmp_path / "byd_log.json"
    temp = tmp_path / "byd_log.json.tmp"
    for leave in (lambda: temp.symlink_to(other), lambda: temp.write_text("incomplete")):
        leave()
        with bydboxclient._replace_file(str(log)) as file:
            file.write("new")
        assert other.read_text() == "keep"
        assert not log.is_symlink()
        assert log.read_text() == "new"
        assert set(tmp_path.iterdir()) == {other, log}


def test_replaced_file_is_on_disk_first(tmp_path: Path) -> None:
    """A power cut after the replacement must not leave an empty file."""
    calls: list[str] = []
    real_replace = os.replace

    def fsync(fd: int) -> None:
        assert os.fstat(fd).st_size == 3  # flushed
        calls.append("fsync")

    def replace(src: str, dst: str) -> None:
        calls.append("replace")
        real_replace(src, dst)

    with (
        patch("custom_components.byd_battery_box.bydboxclient.os.fsync", fsync),
        patch("custom_components.byd_battery_box.bydboxclient.os.replace", replace),
        bydboxclient._replace_file(str(tmp_path / "byd_log.json")) as file,
    ):
        file.write("new")
    assert calls == ["fsync", "replace"]


def test_simultaneous_writers(tmp_path: Path) -> None:
    """The old and the new client may write the same file during a reload."""
    path = tmp_path / "byd_log.json"

    def write_second() -> None:
        with bydboxclient._replace_file(str(path)) as file:
            file.write("second")

    second = threading.Thread(target=write_second)
    with bydboxclient._replace_file(str(path)) as file:
        second.start()
        second.join(0.2)
        file.write("first")
    second.join(5)
    assert path.read_text() == "second"
    assert list(tmp_path.iterdir()) == [path]


# ----------------------------------------------------------------------
# failed setup
# ----------------------------------------------------------------------
async def test_cancelled_setup_closes_connection(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A setup that is cancelled during the first update (shutdown) does not leak the connection."""
    real_read = fake_byd.FakeModbusTcpClient.read_holding_registers
    reading = asyncio.Event()

    async def read(self: fake_byd.FakeModbusTcpClient, address: int, **kwargs: Any) -> fake_byd._Response:
        if address == 0x0500:
            reading.set()
            await asyncio.Event().wait()
        return await real_read(self, address, **kwargs)

    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", read):
        setup = asyncio.create_task(hass.config_entries.async_setup(mock_entry.entry_id))
        await _wait_for(reading)
        assert fake_byd.DEVICE.connection is not None
        setup.cancel()
        await asyncio.wait([setup])
    assert mock_entry.state is not ConfigEntryState.LOADED
    assert fake_byd.DEVICE.connection is None


async def test_failed_platform_setup_closes_connection(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """An error after the first update does not leak the connection either."""
    with patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=RuntimeError):
        assert not await hass.config_entries.async_setup(mock_entry.entry_id)
    assert mock_entry.state is ConfigEntryState.SETUP_ERROR
    assert fake_byd.DEVICE.connection is None


async def test_cancelled_close_closes_connection(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The connection is released even if the unload is cancelled while it waits for a running read."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    async with coordinator.client.ClientBusyLock(coordinator.client):
        close = asyncio.create_task(coordinator.async_close())
        await asyncio.sleep(0)
        assert fake_byd.DEVICE.connection is not None
        close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close
    assert fake_byd.DEVICE.connection is None


# ----------------------------------------------------------------------
# log messages
# ----------------------------------------------------------------------
def _messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name.startswith(f"custom_components.{DOMAIN}") and r.levelno >= level]


async def _unload_during_request(hass: HomeAssistant, entry: MockConfigEntry, method: str, register: int) -> None:
    """Unload the entry while an update waits for the answer to a request."""
    real_request = getattr(fake_byd.FakeModbusTcpClient, method)
    requested = asyncio.Event()
    unloaded = asyncio.Event()

    async def request(self: fake_byd.FakeModbusTcpClient, address: int, *args: Any, **kwargs: Any) -> fake_byd._Response:
        response: fake_byd._Response = await real_request(self, address, *args, **kwargs)
        if address == register:
            requested.set()
            await unloaded.wait()
            if register == 0x0500:
                raise ModbusIOException("no response")
        return response

    with (
        patch.object(fake_byd.FakeModbusTcpClient, method, request),
        patch("custom_components.byd_battery_box.coordinator.CLOSE_TIMEOUT", 0.05),
    ):
        update = asyncio.create_task(entry.runtime_data.async_refresh())
        await _wait_for(requested)
        assert await hass.config_entries.async_unload(entry.entry_id)
        unloaded.set()
        await update


@pytest.mark.parametrize(
    ("method", "register", "raises"),
    [("read_holding_registers", 0x05A8, True), ("write_registers", 0x05A0, False)],
)
async def test_unload_during_log_history(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture, method: str, register: int, raises: bool) -> None:
    """Unloading (reload) during a log history download is not an error, whether the download raises or returns False."""
    await setup_integration(hass, mock_entry)
    mock_entry.runtime_data.start_update_log_history(0, 5)
    await _unload_during_request(hass, mock_entry, method, register)
    assert ("Failed updating BMU log history" in _messages(caplog, logging.DEBUG)) is raises
    assert _messages(caplog, logging.ERROR) == []


async def test_unload_during_update(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """Unloading (reload) during a normal update is not an error either."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    caplog.clear()
    await _unload_during_request(hass, mock_entry, "read_holding_registers", 0x0500)
    assert not coordinator.last_update_success
    assert _messages(caplog, logging.WARNING) == []


async def test_log_history_failure_is_reported(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """A download that fails while the entry is loaded is an error."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator.start_update_log_history(0, 5)
    with patch.object(coordinator.client, "update_log_data", side_effect=RuntimeError):
        await coordinator.async_refresh()
    assert _messages(caplog, logging.ERROR) == ["Failed updating BMU log history"]

    caplog.clear()
    coordinator.start_update_log_history(0, 5)
    with patch.object(fake_byd.FakeModbusTcpClient, "write_registers", side_effect=ModbusIOException("no response")):
        await coordinator.async_refresh()
    assert _messages(caplog, logging.ERROR) == ["The BMU log history could not be loaded completely"]


BMU_FAILED = "Error fetching byd_battery_box BYD Battery Box data: Error reading the BMU status data: no data"
BMS_FAILED = "Updating the BMS status data failed 3 times, retrying with the next update"
LOG_FAILED = "Updating the log data failed 3 times, retrying with the next update"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("silent", [BMU_FAILED]),
        ("empty status", [BMU_FAILED]),
        ("requests fail", [LOG_FAILED, BMS_FAILED]),
        ("tower log request fails", [LOG_FAILED]),
        ("short blocks", [LOG_FAILED, BMS_FAILED]),
        ("cell voltage", [BMS_FAILED]),
        ("offline during update", [LOG_FAILED, BMS_FAILED]),
    ],
)
async def test_repeated_failures_reported_once(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture, failure: str, expected: list[str]) -> None:
    """A failure that repeats with every update is reported once."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    real_read = fake_byd.FakeBydDevice.read
    real_write = fake_byd.FakeBydDevice.write

    def read(self: fake_byd.FakeBydDevice, address: int, count: int) -> fake_byd._Response:
        if failure == "silent":
            raise ModbusIOException("no response")
        if failure == "empty status" and address == 0x0500:
            return fake_byd._Response([])
        if failure == "offline during update" and address == 0x05A8 and self._pending_log == self.towers:
            self.online = False
            raise ConnectionException("connection lost")
        if failure == "short blocks" and address in (0x0558, 0x05A8):
            return fake_byd._Response([0] * 10)
        return real_read(self, address, count)

    def write(self: fake_byd.FakeBydDevice, address: int, values: list[int]) -> fake_byd._Response:
        if failure == "requests fail" or (failure == "tower log request fails" and address == 0x05A0 and values[0] > 0):
            raise ModbusIOException("no response")
        return real_write(self, address, values)

    if failure == "cell voltage":
        fake_byd.DEVICE.cell_mv = 6000
    caplog.clear()
    with patch.object(fake_byd.FakeBydDevice, "read", read), patch.object(fake_byd.FakeBydDevice, "write", write):
        for _ in range(5):
            coordinator._last_log_update = coordinator._last_bms_update = dt_util.utc_from_timestamp(0)
            await coordinator.async_refresh()
            fake_byd.DEVICE.online = True
    assert _messages(caplog, logging.WARNING) == expected


async def test_log_contains_no_identifiers(hass: HomeAssistant, mock_entry: MockConfigEntry, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Neither the host nor a serial number is logged at any level, also with a second box and errors."""
    caplog.set_level(logging.DEBUG)
    host = "10.20.30.40"
    serial = "P030T020Z2008999999"
    device = fake_byd.DEVICES[host] = fake_byd.FakeBydDevice(serial=serial)
    data = {**mock_entry.data, "host": host, "name": "Garage", "serial": serial, "legacy_ids": False}
    second = MockConfigEntry(domain=DOMAIN, title="Garage", data=data, unique_id=serial, version=1, minor_version=2)
    second.add_to_hass(hass)
    log_dir = tmp_path / DOMAIN / serial

    # sets up both boxes
    await setup_integration(hass, mock_entry)
    assert log_dir.is_dir()

    # connection lost: failing reads, writes and reconnects
    client = second.runtime_data.client
    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", side_effect=ModbusIOException("no response")):
        await second.runtime_data.async_refresh()
    with patch.object(client, "_check_and_reconnect"):
        client._client.close()
        await second.runtime_data.async_refresh()
        assert not await client.update_all_bms_status_data()
        assert not await client.update_all_log_data()
    device.online = False
    await client.health_monitor.measure_latency()
    second.runtime_data.last_update_success = True
    await second.runtime_data.async_refresh()
    assert not second.runtime_data.last_update_success

    # failed setup, unreadable log file
    (log_dir / "byd_log.json").write_text("{}")
    with patch("custom_components.byd_battery_box.bydboxclient.open", side_effect=PermissionError(13, "Permission denied", str(log_dir)), create=True):
        assert not await hass.config_entries.async_reload(second.entry_id)
    assert second.state is ConfigEntryState.SETUP_RETRY

    # log folder that cannot be created
    with patch("os.path.exists", return_value=False), patch("os.makedirs", side_effect=PermissionError(13, "Permission denied", str(log_dir))):
        assert not client.update_log_from_file()

    # log files that cannot be written
    for name in ("byd_log.csv", "byd_log.json"):
        (log_dir / name).unlink(missing_ok=True)
        (log_dir / name).mkdir()
    client.save_log_entries()

    # failed connection check of the config flow
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    fake_byd.DEVICES["10.20.30.41"] = fake_byd.FakeBydDevice(online=False)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "Third", "host": "10.20.30.41", "port": 8080, "unit_id": 1})
    assert result["errors"] == {"base": "cannot_connect"}
    await hass.async_block_till_done()

    for message in (
        "created new log folder",
        "Failed to connect",
        "Not connected",
        "No response, reconnecting",
        "Failed loading json log file Permission denied",
        "Failed to create log folder: Permission denied",
        "Cannot write the battery log files (byd_log.csv: Is a directory)",
        "Cannot write the battery log files (byd_log.json: Is a directory)",
        "Cannot connect",
    ):
        assert message in caplog.text
    # the setup error names the host on purpose (it is shown to the user), nothing else does
    setup_error = "Error connecting to the battery box at 10.20.30.40: "
    lines = [line.replace(setup_error, "") for line in caplog.text.splitlines()]
    assert [line for line in caplog.text.splitlines() if setup_error in line]
    for identifier in (fake_byd.DEFAULT_HOST, fake_byd.SERIAL, "10.20.30.4", serial):
        assert not [line for line in lines if identifier in line]


@pytest.mark.usefixtures("socket_enabled")
async def test_refused_connection_without_host(caplog: pytest.LogCaptureFixture) -> None:
    """The real pymodbus client logs a refused connection as warning with the address, once per attempt."""
    server = await asyncio.start_server(lambda _reader, writer: writer.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    caplog.clear()
    caplog.set_level(logging.INFO)
    caplog.set_level(logging.DEBUG, extmodbusclient.__name__)
    with patch.object(extmodbusclient, "AsyncModbusTcpClient", AsyncModbusTcpClient):
        client = extmodbusclient.ExtModbusClient("127.0.0.1", port, 1, 0.3, "rtu")
    for _ in range(2):
        with pytest.raises(Exception, match="Failed to connect"):  # noqa: B017
            await client.connect()
    assert _messages(caplog, logging.INFO) == []
    assert not [r for r in caplog.records if r.name.startswith("pymodbus")]
    # the reason is still available for debugging
    assert "Connection attempt failed: ConnectionRefusedError (ECONNREFUSED)" in _messages(caplog, logging.DEBUG)
    assert "127.0.0.1" not in caplog.text

    # other integrations that use pymodbus keep their warnings (another port: pymodbus skips repeated texts)
    assert not await AsyncModbusTcpClient("127.0.0.1", port=1, retries=0).connect()
    assert "Failed to connect" in caplog.text


@pytest.mark.usefixtures("socket_enabled")
async def test_pymodbus_errors_without_frames(client: BydBoxClient, caplog: pytest.LogCaptureFixture) -> None:
    """The real pymodbus client appends the last frames (here the serial number) to its errors."""
    pymodbus_logger = logging.getLogger("pymodbus.logging")
    caplog.set_level(logging.INFO)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while await reader.read(256):
            data = bytes([2, 3, 20]) + fake_byd.SERIAL.encode().ljust(20, b"\0")  # unit 2 instead of 1
            writer.write(data + _crc16(data))
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    with patch.object(extmodbusclient, "AsyncModbusTcpClient", AsyncModbusTcpClient):
        real_client = extmodbusclient.ExtModbusClient("127.0.0.1", server.sockets[0].getsockname()[1], 1, 0.3, "rtu")
    try:
        assert await real_client.read_holding_registers(1, 0, 10, retries=0) is None
    finally:
        real_client.close()
        server.close()
        await server.wait_closed()
    assert "Skipping." in caplog.text  # answer of the wrong unit
    assert ">>>>>" not in caplog.text

    # an error during the request itself, not in a callback of the connection
    async def read(*args: Any, **kwargs: Any) -> None:
        pymodbus_logger.error("Cancel send\n>>>>> recv: 0x50 0x30")
        raise ModbusIOException("no response")

    with patch.object(fake_byd.FakeModbusTcpClient, "read_holding_registers", read):
        assert await client.read_holding_registers(1, 0, 10, retries=0) is None
    assert "Cancel send" in caplog.text
    assert ">>>>>" not in caplog.text

    # other users of pymodbus keep them
    pymodbus_logger.error("Other client\n>>>>> recv: 0x01")
    assert ">>>>> recv: 0x01" in caplog.text


async def test_pymodbus_error_text_without_host(client: BydBoxClient) -> None:
    """The errors of the real pymodbus client contain the host, it is removed (also from the traceback)."""
    client._client = AsyncModbusTcpClient(fake_byd.DEFAULT_HOST, port=8080)
    with patch.object(client, "_check_and_reconnect"), pytest.raises(Exception, match="Not connected") as err:
        await client.write_registers(1, 0x0550, [1, 0x8100])
    assert fake_byd.DEFAULT_HOST not in "".join(traceback.format_exception(err.value))
