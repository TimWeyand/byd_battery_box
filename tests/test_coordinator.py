"""Tests for error handling of the coordinator."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.byd_battery_box.bydboxclient import BydBoxClient
from custom_components.byd_battery_box.extmodbusclient import ModbusRequestError

from . import fake_byd
from .conftest import get_state, setup_integration


async def _tick(hass: HomeAssistant, seconds: int = 31) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_bmu_read_returns_false(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A failed BMU read marks the entities unavailable."""
    await setup_integration(hass, mock_entry)
    with patch.object(mock_entry.runtime_data.client, "update_bmu_status_data", AsyncMock(return_value=False)):
        await _tick(hass)
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == STATE_UNAVAILABLE


async def test_bms_and_log_failures_keep_entities_available(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Failed BMS/log reads are retried, the BMU data stays available."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
    coordinator._last_log_update = dt_util.utcnow() - timedelta(days=1)
    with (
        patch.object(coordinator.client, "update_all_bms_status_data", AsyncMock(return_value=False)) as bms,
        patch.object(coordinator.client, "update_all_log_data", AsyncMock(return_value=False)) as log,
    ):
        await _tick(hass)
    assert bms.called
    assert log.called
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == "87"


async def test_log_history_error(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Errors during the log history download are logged and cleared."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator.start_update_log_history(0, 5)
    assert coordinator.log_history_pending
    with patch.object(coordinator.client, "update_log_data", AsyncMock(side_effect=RuntimeError)):
        await coordinator.async_refresh()
    assert not coordinator.log_history_pending


async def test_health_timer(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The connection latency is measured periodically."""
    await setup_integration(hass, mock_entry)
    with patch.object(mock_entry.runtime_data.client.health_monitor, "measure_latency", AsyncMock(return_value=0.01)) as measure:
        await _tick(hass, 61)
    assert measure.called


async def test_connection_health_unknown_until_measured(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A start or reload does not report an unhealthy connection before the first measurement."""
    entity_id = "sensor.byd_battery_box_battery_management_unit_connection_health"
    await setup_integration(hass, mock_entry)
    assert get_state(hass, entity_id).state == STATE_UNKNOWN
    await _tick(hass, 61)  # measurement
    await _tick(hass, 92)  # the next update shows it
    assert get_state(hass, entity_id).state == "healthy"


async def test_close_waits_for_running_read(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Closing waits for a running update, otherwise it could reconnect after close."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    order: list[str] = []
    await coordinator._lock.acquire()

    async def _finish_update() -> None:
        await asyncio.sleep(0)
        order.append("update")
        coordinator._lock.release()

    task = asyncio.create_task(_finish_update())
    with patch.object(coordinator.client, "disconnect", AsyncMock(side_effect=lambda: order.append("disconnect"))):
        await coordinator.async_close()
    await task
    assert order == ["update", "disconnect"]


async def test_close_does_not_hang_on_running_read(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Closing does not hang forever when an update never finishes."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    await coordinator._lock.acquire()
    with patch("custom_components.byd_battery_box.coordinator.asyncio.timeout", side_effect=TimeoutError):
        await coordinator.async_close()
    assert not coordinator.client.connected
    coordinator._lock.release()


async def test_restore_invalid_state(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Invalid restored states are ignored."""
    mock_restore_cache(
        hass,
        [
            State("sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage", "unknown", {"cell_voltages": [{"x": 1}]}),
        ],
    )
    await setup_integration(hass, mock_entry)
    state = get_state(hass, "sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage")
    assert state.state == "3.303"
    # the towers are read after the restore: the invalid cells are replaced
    assert [module["m"] for module in state.attributes["cell_voltages"]] == [1, 2, 3, 4]
    assert mock_entry.runtime_data._failures["bms"] == 0


async def test_timestamp_without_value(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """Timestamp sensors without a datetime are unknown."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    coordinator.data["updated"] = "2024-01-01"
    coordinator.async_update_listeners()
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_updated").state == "unknown"


def _our_records(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name.startswith("custom_components.byd_battery_box") and r.levelno >= level]


async def test_bms_busy_retried_once(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """A tower that does not answer in time is requested once more, without log noise."""
    await setup_integration(hass, mock_entry)
    client = mock_entry.runtime_data.client
    calls = 0
    original = client.update_bms_status_data

    async def busy_once(bms_id: int) -> bool | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return None  # wait for response timeout
        result: bool | None = await original(bms_id)
        return result

    caplog.clear()
    with patch.object(client, "update_bms_status_data", busy_once):
        assert await client.update_all_bms_status_data()
    assert calls == 3  # tower 1 twice, tower 2 once
    assert _our_records(caplog, logging.WARNING) == []


async def test_bms_failures_warn_after_repeats(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """Single failed BMS updates are logged at debug level, repeated ones once as warning."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    caplog.clear()
    with patch.object(coordinator.client, "update_all_bms_status_data", AsyncMock(return_value=False)):
        for _ in range(4):
            coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
            await _tick(hass)
    assert _our_records(caplog, logging.WARNING) == ["Updating the BMS status data failed 3 times, retrying with the next update"]
    coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
    await _tick(hass)
    assert "Updating the BMS status data works again" in _our_records(caplog, logging.INFO)
    assert coordinator._failures["bms"] == 0


async def test_connection_closed_after_each_update(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The connection is open only during an update and the health check.

    The battery resets an open connection after its pause every ~100 s; a
    closed connection cannot be reset, and other clients can connect between
    the updates.
    """
    await setup_integration(hass, mock_entry)
    client = mock_entry.runtime_data.client
    connection = fake_byd.CONNECTIONS[0]
    assert not client.connected
    connects = connection.connects

    await _tick(hass)
    assert connection.connects == connects + 1
    assert not client.connected

    await _tick(hass, 61)  # update and health check
    assert connection.connects >= connects + 2
    assert not client.connected


async def test_connection_closed_after_failed_update(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A failing update closes the connection too."""
    await setup_integration(hass, mock_entry)
    client = mock_entry.runtime_data.client
    with patch.object(client, "update_bmu_status_data", AsyncMock(side_effect=RuntimeError("x"))):
        await client.get_registers(0, 1)
        assert client.connected
        await _tick(hass)
    assert not client.connected
    assert get_state(hass, "sensor.byd_battery_box_battery_management_unit_state_of_charge").state == STATE_UNAVAILABLE


async def test_health_check_skipped_during_update(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The health check does not interleave with an update (both use the one connection)."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    with patch.object(coordinator.client.health_monitor, "measure_latency", AsyncMock(return_value=0.01)) as measure:
        async with coordinator._lock:
            await coordinator._async_measure_latency()
        measure.assert_not_called()
        await coordinator._async_measure_latency()
        measure.assert_called_once()
    assert not coordinator.client.connected


SOC_BMU = "sensor.byd_battery_box_battery_management_unit_state_of_charge"
SOC_BMS_1 = "sensor.byd_battery_box_battery_management_system_1_state_of_charge"
MAX_HISTORY = "sensor.byd_battery_box_battery_management_system_1_max_history_cell_voltage"


async def test_setup_does_not_wait_for_towers_and_logs(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """The setup ends with the BMU data; the towers and then the logs follow in the background."""
    release = asyncio.Event()
    calls: list[str] = []
    read_towers = BydBoxClient.update_all_bms_status_data
    read_logs = BydBoxClient.update_all_log_data

    async def towers(self: BydBoxClient) -> bool:
        calls.append("towers")
        await release.wait()
        return await read_towers(self)

    async def logs(self: BydBoxClient) -> bool:
        # the tower data is shown before the logs are read
        calls.append(f"logs, tower SOC {get_state(hass, SOC_BMS_1).state}")
        return await read_logs(self)

    with (
        patch.object(BydBoxClient, "update_all_bms_status_data", towers),
        patch.object(BydBoxClient, "update_all_log_data", logs),
    ):
        async with asyncio.timeout(20):
            assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        assert get_state(hass, SOC_BMU).state == "87"
        assert get_state(hass, SOC_BMS_1).state == STATE_UNKNOWN
        assert calls == ["towers"]
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == ["towers", "logs, tower SOC 87.0"]


async def test_first_tower_read_fails(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A failed first tower read keeps the BMU data and is repeated with the next update."""
    with patch.object(BydBoxClient, "update_all_bms_status_data", AsyncMock(return_value=False)):
        await setup_integration(hass, mock_entry)
    assert get_state(hass, SOC_BMU).state == "87"
    assert get_state(hass, SOC_BMS_1).state == STATE_UNKNOWN
    await _tick(hass)
    assert get_state(hass, SOC_BMS_1).state == "87.0"


async def test_reload_during_first_tower_read(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A reload ends the running read with its current request and keeps the restored cell history."""
    cells = [{"m": m, "v": [3400] * 16} for m in range(1, 5)]
    mock_restore_cache(hass, [State(MAX_HISTORY, "3.4", {"cell_voltages": cells})])
    reading = asyncio.Event()
    answer = asyncio.Event()
    read = fake_byd.FakeModbusUnit.read_holding_registers

    async def slow_read(self: fake_byd.FakeModbusUnit, address: int, count: int) -> list[int]:
        if address == 0x0551:  # first tower requested
            reading.set()
            await answer.wait()
        return await read(self, address, count)

    with patch.object(fake_byd.FakeModbusUnit, "read_holding_registers", slow_read):
        async with asyncio.timeout(20):
            assert await hass.config_entries.async_setup(mock_entry.entry_id)
            await reading.wait()
        assert get_state(hass, MAX_HISTORY).state == "3.4"
        coordinator = mock_entry.runtime_data

        unload = hass.async_create_task(hass.config_entries.async_unload(mock_entry.entry_id))
        while coordinator._unsub_health is not None:  # until async_close
            await asyncio.sleep(0)
        requests = len(fake_byd.DEVICE.requests)
        answer.set()
        assert await unload
        await hass.async_block_till_done(wait_background_tasks=True)
    connection = fake_byd.CONNECTIONS[0]
    assert len(fake_byd.DEVICE.requests) == requests + 1, "only the current request is finished"
    assert connection.connects == connection.disconnects
    assert connection.closed

    await setup_integration(hass, mock_entry)
    assert get_state(hass, SOC_BMS_1).state == "87.0"
    state = get_state(hass, MAX_HISTORY)
    assert state.state == "3.4"
    assert state.attributes["cell_voltages"] == cells


async def test_failed_tower_does_not_stop_the_others(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """A tower that cannot be read is skipped; the next update requests only it again."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    client = coordinator.client
    original = client.update_bms_status_data
    requested: list[int] = []
    broken = {1}

    async def tower(bms_id: int) -> bool | None:
        requested.append(bms_id)
        if bms_id in broken:
            return False  # broken answer
        result: bool | None = await original(bms_id)
        return result

    caplog.clear()
    with patch.object(client, "update_bms_status_data", tower):
        coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
        await _tick(hass)
        assert requested == [1, 2]
        assert client.failed_bms_ids == [1]
        # the next update reads tower 1 alone, the interval of the others stays
        requested.clear()
        broken.clear()
        await _tick(hass)
        assert requested == [1]
        assert client.failed_bms_ids == []
        requested.clear()
        await _tick(hass)
        assert requested == []
    assert _our_records(caplog, logging.WARNING) == []


async def test_lost_connection_ends_the_tower_round(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """A lost connection is no error with traceback and does not wait again for every tower."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    client = coordinator.client
    requested: list[int] = []

    async def lost(bms_id: int) -> bool | None:
        requested.append(bms_id)
        raise ModbusRequestError("write 0x0550: ModbusConnectionError Connection lost before response was received.")

    caplog.clear()
    with patch.object(client, "update_bms_status_data", lost):
        coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
        await _tick(hass)
    assert requested == [1]
    assert client.failed_bms_ids == [1, 2]
    assert _our_records(caplog, logging.WARNING) == []
    # both towers are read again with the next update
    await _tick(hass)
    assert client.failed_bms_ids == []


async def test_unexpected_tower_error_is_logged(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """An unexpected error (a bug) is logged with traceback; the other towers are still read."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    client = coordinator.client
    original = client.update_bms_status_data
    requested: list[int] = []

    async def bug(bms_id: int) -> bool | None:
        requested.append(bms_id)
        if bms_id == 1:
            raise TypeError("broken")
        result: bool | None = await original(bms_id)
        return result

    caplog.clear()
    with patch.object(client, "update_bms_status_data", bug):
        coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
        await _tick(hass)
    assert requested == [1, 2]
    assert client.failed_bms_ids == [1]
    assert _our_records(caplog, logging.ERROR) == ["Error reading BMS status data 1"]


async def test_broken_tower_does_not_hold_up_the_rounds(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A tower that never answers is retried once; all towers are still read after every interval."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    client = coordinator.client
    original = client.update_bms_status_data
    requested: list[int] = []

    async def tower(bms_id: int) -> bool | None:
        requested.append(bms_id)
        if bms_id == 1:
            return False  # never readable
        result: bool | None = await original(bms_id)
        return result

    with patch.object(client, "update_bms_status_data", tower):
        for _ in range(2):  # two intervals
            coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
            requested.clear()
            await _tick(hass)
            assert requested == [1, 2], "all towers after the interval"
            requested.clear()
            await _tick(hass)
            assert requested == [1], "one retry of the failed tower"
            requested.clear()
            await _tick(hass)
            assert requested == [], "then wait for the next interval"


TOWER_1 = "sensor.byd_battery_box_battery_management_system_1"
TOWER_2 = "sensor.byd_battery_box_battery_management_system_2"


async def test_tower_not_read_for_a_while_is_unavailable(hass: HomeAssistant, mock_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture) -> None:
    """A tower that was not read for 3 BMS intervals shows no outdated values; it is logged once."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    client = coordinator.client
    caplog.set_level(logging.INFO)
    caplog.clear()
    # last read 3 intervals (3 x 600 s) and a second ago, the tower does not answer since
    client.data["bms1_updated"] = dt_util.now() - timedelta(seconds=3 * 600 + 1)
    with patch.object(client, "update_bms_status_data", AsyncMock(return_value=False)):
        await _tick(hass)
        await _tick(hass)
    assert get_state(hass, f"{TOWER_1}_state_of_charge").state == STATE_UNAVAILABLE
    assert get_state(hass, f"{TOWER_1}_cells_average_voltage").state == STATE_UNAVAILABLE
    # still valid: the time of the last read, the history, the log values and the other tower
    assert get_state(hass, f"{TOWER_1}_updated").state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
    assert get_state(hass, f"{TOWER_1}_max_history_cell_voltage").state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
    assert get_state(hass, f"{TOWER_1}_last_log").state != STATE_UNAVAILABLE
    assert get_state(hass, f"{TOWER_2}_state_of_charge").state == "87.0"
    assert _our_records(caplog, logging.INFO) == ["BMS 1 was not read for 0:30:00, its values are unavailable until it answers again"]

    caplog.clear()
    coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
    await _tick(hass)
    assert get_state(hass, f"{TOWER_1}_state_of_charge").state == "87.0"
    assert _our_records(caplog, logging.INFO) == ["BMS 1 answers again"]


async def test_tower_never_read_is_unavailable(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A tower that was never read since the start is unknown first, unavailable after 3 intervals."""
    with patch.object(BydBoxClient, "update_bms_status_data", AsyncMock(return_value=False)):
        await setup_integration(hass, mock_entry)
        coordinator = mock_entry.runtime_data
        assert get_state(hass, f"{TOWER_1}_state_of_charge").state == STATE_UNKNOWN
        coordinator._started = dt_util.utcnow() - timedelta(seconds=3 * 600 + 1)
        await _tick(hass)
    assert get_state(hass, f"{TOWER_1}_state_of_charge").state == STATE_UNAVAILABLE
    assert get_state(hass, f"{TOWER_2}_state_of_charge").state == STATE_UNAVAILABLE


async def test_failed_read_does_not_hold_up_the_update(hass: HomeAssistant, mock_entry: MockConfigEntry) -> None:
    """A failed BMS or log read ends the update without waiting: the BMU pauses until the next update anyway."""
    await setup_integration(hass, mock_entry)
    coordinator = mock_entry.runtime_data
    client = coordinator.client
    coordinator._last_bms_update = dt_util.utcnow() - timedelta(days=1)
    coordinator._last_log_update = dt_util.utcnow() - timedelta(days=1)
    sleep = AsyncMock()
    towers = AsyncMock(return_value=False)
    logs = AsyncMock(return_value=False)
    with (
        patch.object(client, "update_all_bms_status_data", towers),
        patch.object(client, "update_all_log_data", logs),
        patch("custom_components.byd_battery_box.coordinator.asyncio.sleep", sleep),
    ):
        await _tick(hass)
    towers.assert_awaited_once()
    logs.assert_awaited_once()
    # asyncio.sleep is patched in all modules; Home Assistant itself only yields (0)
    assert [call.args for call in sleep.await_args_list if call.args and call.args[0]] == []
