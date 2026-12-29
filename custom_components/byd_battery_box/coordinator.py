"""Data update coordinator for the BYD Battery Box."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .bydboxclient import BydBoxClient
from .const import (
    ATTR_MANUFACTURER,
    CELL_LAYOUT,
    CONF_BMS_SCAN_INTERVAL,
    CONF_CELL_LAYOUT,
    CONF_LEGACY_DEVICES,
    CONF_LEGACY_IDS,
    CONF_LOG_SCAN_INTERVAL,
    CONF_SERIAL,
    CONF_UNIT_ID,
    DEFAULT_BMS_SCAN_INTERVAL,
    DEFAULT_LOG_SCAN_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_UNIT_ID,
    DEVICE_TYPES,
    DOMAIN,
    LEGACY_UNIQUE_ID_PREFIX,
    LOG_DIR,
    MODBUS_TIMEOUT,
)
from .extmodbusclient import BydBoxError, modbus_params

_LOGGER = logging.getLogger(__name__)

# a failed BMS/log update is logged as warning when it fails this many times in a row
FAILURES_BEFORE_WARNING = 3

type BydBoxConfigEntry = ConfigEntry[BydBoxCoordinator]

# Delay after a failed BMS/log read, gives the battery time to recover.
FAILED_READ_DELAY = 5
# a tower that was not read for this many BMS intervals is unavailable
TOWER_STALE_INTERVALS = 3

_NEVER = datetime(2000, 1, 1, tzinfo=dt_util.UTC)


def get_option(entry: ConfigEntry, key: str, default: Any) -> Any:
    """Return a setting from the options, falling back to the entry data."""
    return entry.options.get(key, entry.data.get(key, default))


def _device_info(info: dict[str, Any]) -> DeviceInfo:
    """Create a DeviceInfo: a TypedDict up to Home Assistant 2026.11, a dataclass since 2026.12."""
    device_info: DeviceInfo = DeviceInfo(**info)  # type: ignore[misc, typeddict-item, unused-ignore]
    return device_info


class BydBoxCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll the battery and keep the decoded data."""

    config_entry: BydBoxConfigEntry

    def __init__(self, hass: HomeAssistant, entry: BydBoxConfigEntry) -> None:
        """Initialize the coordinator."""
        scan_interval = int(get_option(entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(seconds=scan_interval),
            always_update=True,
        )
        self.name_prefix: str = entry.data.get(CONF_NAME, DEFAULT_NAME)
        self._scan_interval_bms = timedelta(seconds=int(get_option(entry, CONF_BMS_SCAN_INTERVAL, DEFAULT_BMS_SCAN_INTERVAL)))
        self._scan_interval_log = timedelta(seconds=int(get_option(entry, CONF_LOG_SCAN_INTERVAL, DEFAULT_LOG_SCAN_INTERVAL)))
        self._last_bms_update = _NEVER
        self._last_log_update = _NEVER
        self._log_history_request: tuple[int, int] | None = None
        self._first_update = True
        # towers of the last round that failed, read once more with the next update
        self._bms_retry: list[int] = []
        # towers whose values are unavailable (not read for TOWER_STALE_INTERVALS)
        self._stale_towers: set[int] = set()
        self._started = dt_util.utcnow()
        self._lock = asyncio.Lock()
        self._unsub_health: CALLBACK_TYPE | None = None

        log_path = hass.config.path(LOG_DIR)
        if not self.legacy_devices and entry.data.get(CONF_SERIAL):
            # additional boxes get their own log folder
            log_path = hass.config.path(LOG_DIR, entry.data[CONF_SERIAL])

        self.bmu_device_id: str | None = None
        # consecutive failed BMS/log updates
        self._failures: dict[str, int] = {}
        host: str = entry.data[CONF_HOST]
        port: int = entry.data[CONF_PORT]
        unit_id: int = entry.data.get(CONF_UNIT_ID, DEFAULT_UNIT_ID)
        # The connection is shared by Home Assistant and closed when the
        # entry unloads (the battery accepts only one connection).
        self.client = BydBoxClient(
            host=host,
            port=port,
            unit_id=unit_id,
            timeout=MODBUS_TIMEOUT,
            log_path=log_path,
            unit=async_get_unit(hass, entry, modbus_params(host, port), unit_id),
        )

    # ------------------------------------------------------------------
    # identifiers
    # ------------------------------------------------------------------
    @property
    def serial(self) -> str | None:
        """Return the serial number of the BMU."""
        return self.client.data.get("serial") or self.config_entry.data.get(CONF_SERIAL)

    @property
    def legacy_ids(self) -> bool:
        """Return True while the identifiers of 0.1.x are not migrated yet."""
        return bool(self.config_entry.data.get(CONF_LEGACY_IDS, False))

    @property
    def legacy_devices(self) -> bool:
        """Return True for entries of 0.1.x: device names without the title, main log folder."""
        return self.legacy_ids or bool(self.config_entry.data.get(CONF_LEGACY_DEVICES, False))

    @property
    def unique_id_prefix(self) -> str:
        """Prefix of the entity unique_ids of this entry."""
        if self.legacy_ids:
            return LEGACY_UNIQUE_ID_PREFIX
        return f"{LEGACY_UNIQUE_ID_PREFIX}_{self.serial}"

    @property
    def _device_base(self) -> str:
        if self.legacy_ids:
            return self.name_prefix
        return str(self.serial)

    @property
    def _device_name_prefix(self) -> str:
        return "" if self.legacy_devices else f"{self.config_entry.title} "

    def _bmu_device(self) -> dict[str, Any]:
        return {
            "identifiers": {(DOMAIN, f"{self._device_base}_byd_bmu")},
            "name": f"{self._device_name_prefix}Battery Management Unit",
            "manufacturer": ATTR_MANUFACTURER,
            "model": self.client.data.get("model"),
            "serial_number": self.client.data.get("serial"),
            "sw_version": self.client.data.get("bmu_v"),
        }

    @property
    def device_info_bmu(self) -> DeviceInfo:
        """Device info of the battery management unit."""
        return _device_info(self._bmu_device())

    def async_register_bmu_device(self) -> None:
        """Register the BMU device, the towers are linked to it."""
        device = dr.async_get(self.hass).async_get_or_create(config_entry_id=self.config_entry.entry_id, **self._bmu_device())
        self.bmu_device_id = device.id

    def device_info_bms(self, bms_id: int) -> DeviceInfo:
        """Device info of one battery management system (tower)."""
        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, f"{self._device_base}_byd_bms_{bms_id}")},
            "name": f"{self._device_name_prefix}Battery Management System {bms_id}",
            "manufacturer": ATTR_MANUFACTURER,
            "model": self.client.data.get("model"),
            "sw_version": self.client.data.get("bms_v"),
        }
        # linked by device id; the identifier tuple (via_device) is deprecated
        # since Home Assistant 2026.8. The BMU is registered before the towers.
        if self.bmu_device_id is not None:
            info["via_device_id"] = self.bmu_device_id
        return _device_info(info)

    @property
    def towers(self) -> int:
        """Return the number of towers (BMS units)."""
        towers = self.client.data.get("towers")
        return int(towers) if towers else 0

    # ------------------------------------------------------------------
    # update logic
    # ------------------------------------------------------------------
    async def _async_setup(self) -> None:
        """Connect and read the static information once."""
        await self.hass.async_add_executor_job(self.client.update_log_from_file)
        try:
            await self.client.init_data()
        except Exception as err:
            await self.client.disconnect()
            if not isinstance(err, BydBoxError):
                raise
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"host": self.client._host, "error": str(err)},
            ) from err
        self._compute_delta_c_v()
        # Periodic latency measurement of the Modbus connection. A timer is
        # used instead of an endless task, so unloading stops it reliably.
        self._unsub_health = async_track_time_interval(
            self.hass,
            self._async_measure_latency,
            timedelta(seconds=self.client.health_monitor.update_interval),
            name=f"{DOMAIN} connection health monitor",
        )

    async def _async_measure_latency(self, _now: datetime | None = None) -> None:
        """Measure the connection latency (skipped while an update runs)."""
        if self._lock.locked():
            return
        async with self._lock:
            try:
                await self.client.health_monitor.measure_latency()
            finally:
                await self.client.disconnect()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch the data from the battery.

        The connection is closed after every update: the battery resets an
        open connection after its regular pause, and other clients (BYD Be
        Connect) can connect between the updates.
        """
        async with self._lock:
            try:
                return await self._async_update_data_locked()
            finally:
                await self.client.disconnect()

    async def _async_update_data_locked(self) -> dict[str, Any]:
        """Fetch the data, the caller holds the lock."""
        if self._log_history_request is not None:
            try:
                await self._async_update_log_history(*self._log_history_request)
            finally:
                self._log_history_request = None
            return self.client.data

        # BMU status first: if the battery is not reachable the update
        # fails once (entities become unavailable) instead of running
        # into the BMS/log timeouts.
        try:
            result = await self.client.update_bmu_status_data()
        except Exception as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if not result:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": "no data"},
            )

        if self._first_update:
            # finish the setup with the BMU data, async_setup_entry starts
            # the next update (towers and logs) in the background
            self._first_update = False
            return self.client.data

        now = dt_util.utcnow()
        if now - self._last_bms_update > self._scan_interval_bms:
            await self._async_update_towers(None)
        elif self._bms_retry:
            await self._async_update_towers(self._bms_retry)

        if now - self._last_log_update > self._scan_interval_log:
            # show the tower data before the logs, they take as long again
            self._compute_delta_c_v()
            self.async_update_listeners()
            await self._async_update_logs()

        self._compute_delta_c_v()
        self._check_stale_towers()
        return self.client.data

    async def _async_update_towers(self, retry: list[int] | None) -> None:
        """Read all towers, or once more those of the last round that failed (``retry``).

        A tower that fails gets one retry with the next update, then waits for
        the next round: a tower that never answers must neither hold up the
        rounds of the others nor be requested with every update.
        """
        read = await (self.client.update_all_bms_status_data(retry) if retry else self.client.update_all_bms_status_data())
        if retry:
            self._bms_retry = []
        else:
            if read or self.client.failed_bms_ids:
                # the next round of all towers follows after the interval
                self._last_bms_update = dt_util.utcnow()
            self._bms_retry = list(self.client.failed_bms_ids)
        if read:
            self._report_recovered("bms")
            _LOGGER.debug("updated BMS status")
        else:
            self._report_failure("bms", "Updating the BMS status data failed %s times, retrying with the next update")
            await asyncio.sleep(FAILED_READ_DELAY)

    def tower_available(self, bms_id: int) -> bool:
        """Return False when the tower was not read for TOWER_STALE_INTERVALS BMS intervals."""
        return bms_id not in self._stale_towers

    def _check_stale_towers(self) -> None:
        """Mark towers that were not read for a while; log the change once."""
        limit = self._scan_interval_bms * TOWER_STALE_INTERVALS
        now = dt_util.utcnow()
        for bms_id in range(1, self.towers + 1):
            updated = self.client.data.get(f"bms{bms_id}_updated")
            last_read = updated if isinstance(updated, datetime) else self._started
            if now - last_read > limit:
                if bms_id not in self._stale_towers:
                    self._stale_towers.add(bms_id)
                    _LOGGER.info("BMS %s was not read for %s, its values are unavailable until it answers again", bms_id, limit)
            elif bms_id in self._stale_towers:
                self._stale_towers.discard(bms_id)
                _LOGGER.info("BMS %s answers again", bms_id)

    def _report_failure(self, kind: str, message: str) -> None:
        """Log a failed BMS/log update; single failures (BMU busy) only at debug level."""
        failures = self._failures.get(kind, 0) + 1
        self._failures[kind] = failures
        if failures == FAILURES_BEFORE_WARNING:
            _LOGGER.warning(message, failures)
        else:
            _LOGGER.debug(message, failures)

    def _report_recovered(self, kind: str) -> None:
        if self._failures.get(kind, 0) >= FAILURES_BEFORE_WARNING:
            _LOGGER.info("Updating the %s data works again", "BMS status" if kind == "bms" else "log")
        self._failures[kind] = 0

    async def _async_update_logs(self) -> None:
        prev_len_log = len(self.client.log)
        result = await self.client.update_all_log_data()
        self._last_log_update = dt_util.utcnow()
        if not result:
            self._report_failure("log", "Updating the log data failed %s times, retrying with the next update")
            await asyncio.sleep(FAILED_READ_DELAY)
            return
        self._report_recovered("log")
        if prev_len_log != len(self.client.log):
            await self.hass.async_add_executor_job(self.client.save_log_entries)
        _LOGGER.debug("updated log data")

    async def _async_update_log_history(self, unit_id: int, log_depth: int) -> None:
        prev_len_log = len(self.client.log)
        _LOGGER.warning(
            "Started loading %s log history; all other data updates will be suspended!",
            DEVICE_TYPES.get(unit_id, unit_id),
        )
        try:
            await self.client.update_log_data(unit_id, log_depth=log_depth)
        except Exception:
            _LOGGER.exception("Failed updating %s log history", DEVICE_TYPES.get(unit_id, unit_id))
            return
        self._last_log_update = dt_util.utcnow()
        if prev_len_log != len(self.client.log):
            await self.hass.async_add_executor_job(self.client.save_log_entries)

    def _compute_delta_c_v(self) -> None:
        """Compute cell voltage delta (max - min) in mV for each tower."""
        data = self.client.data
        for bms_id in range(1, self.towers + 1):
            max_v = data.get(f"bms{bms_id}_max_c_v")
            min_v = data.get(f"bms{bms_id}_min_c_v")
            if max_v is not None and min_v is not None:
                data[f"bms{bms_id}_delta_c_v"] = round((max_v - min_v) * 1000)
            else:
                data[f"bms{bms_id}_delta_c_v"] = None

    # ------------------------------------------------------------------
    # actions
    # ------------------------------------------------------------------
    @property
    def log_history_pending(self) -> bool:
        """Return True while a log history download is scheduled or running."""
        return self._log_history_request is not None

    def start_update_log_history(self, unit_id: int, log_depth: int) -> None:
        """Schedule the download of the log history (20 entries per depth)."""
        if self._log_history_request is not None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="log_history_running")
        _LOGGER.info(
            "Scheduled %s log update for up to %s log entries",
            DEVICE_TYPES.get(unit_id, unit_id),
            log_depth * 20,
        )
        self._log_history_request = (unit_id, log_depth)

    def reset_history_cell_voltage(self, unit_id: int) -> None:
        """Reset stored per-cell min/max history for one BMS or all (unit_id=0)."""
        ids = range(1, self.towers + 1) if unit_id == 0 else [unit_id]
        for bms_id in ids:
            for suffix in (
                "_max_history_cell_voltage",
                "_max_history_cell_voltage_cells",
                "_min_history_cell_voltage",
                "_min_history_cell_voltage_cells",
            ):
                self.client.data.pop(f"bms{bms_id}{suffix}", None)
        self.async_update_listeners()

    @property
    def discard_restored_cell_history(self) -> bool:
        """Return True while an HVS entry has a cell history of the old cell layout.

        Before 0.3.0b2 the cells of HVS modules (32 cells) were assigned as if
        a module had 16, so the restored per-cell history belongs to other
        cells. It is dropped once, like a press of "Reset history cell voltage".
        """
        return self.client.data.get("model") == "HVS" and self.config_entry.data.get(CONF_CELL_LAYOUT, 0) < CELL_LAYOUT

    def restore_cell_history(self, key: str, value: float | None, cells: Any, use_max: bool) -> None:
        """Merge a restored min/max cell voltage history into the current data."""
        if self.discard_restored_cell_history:
            return
        pick = max if use_max else min
        data = self.client.data
        current = data.get(key)
        if value is not None:
            data[key] = value if not isinstance(current, (int, float)) else pick(current, value)

        if not isinstance(cells, list):
            return
        cells_key = f"{key}_cells"
        current_cells = data.get(cells_key)
        try:
            if isinstance(current_cells, list) and len(current_cells) == len(cells):
                data[cells_key] = [
                    {
                        "m": cur["m"],
                        "v": [pick(a, b) for a, b in zip(cur["v"], old["v"], strict=True)],
                    }
                    for cur, old in zip(current_cells, cells, strict=True)
                ]
            else:
                data[cells_key] = cells
        except KeyError, TypeError, ValueError:
            data[cells_key] = cells

    async def async_close(self) -> None:
        """Stop the health monitor and drop the Modbus connection.

        The health monitor must be stopped first, otherwise it would reconnect
        and block the next connection attempt (BYD accepts only one). Home
        Assistant closes the shared connection when the entry is unloaded.
        """
        if self._unsub_health is not None:
            self._unsub_health()
            self._unsub_health = None
        # A running update ends with its current request, otherwise it could
        # reconnect after close. The lock also waits for a running write of the
        # log files, which a reload reads again.
        self.client.stop()
        try:
            async with asyncio.timeout(10):
                async with self._lock:
                    await self.client.disconnect()
                    return
        except TimeoutError:
            _LOGGER.debug("Closing connection while a read is still running")
        await self.client.disconnect()
