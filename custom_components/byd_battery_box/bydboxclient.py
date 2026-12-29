"""Modbus client for the BYD Battery Box (independent of Home Assistant)."""

from __future__ import annotations

import asyncio
import binascii
import csv
import json
import logging
import os
import shutil
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import datetime
from typing import Any, TextIO

from .bydbox_const import (
    APPLICATION_LIST,
    BMS_ERRORS,
    BMS_LOG_CODES,
    BMS_POWER_OFF,
    BMS_STATUS_OFF,
    BMS_STATUS_ON,
    BMS_WARNINGS,
    BMS_WARNINGS3,
    BMU_CALIBRATION,
    BMU_ERRORS,
    BMU_LOG_CODES,
    BMU_LOG_ERRORS,
    BMU_LOG_WARNINGS,
    BMU_STATUS,
    DATA_POINTS,
    HVL_INVERTER_LIST,
    INVERTER_LIST,
    LVS_INVERTER_LIST,
    MODULE_SPECS,
    MODULE_TYPE,
    PHASE_LIST,
    WORKING_AREA,
)
from .extmodbusclient import ExtModbusClient

_LOGGER = logging.getLogger(__name__)

# stored log entry: timestamp, unit id, log code and raw data (hex)
type LogEntry = dict[str, Any]

LOG_CSV_FILE = "byd_log.csv"
LOG_TXT_FILE = "byd.log"
LOG_JSON_FILE = "byd_log.json"
LOG_FILES = (LOG_CSV_FILE, LOG_TXT_FILE, LOG_JSON_FILE)
# Legacy default (relative to the Home Assistant config dir); only used when no path is given.
DEFAULT_LOG_PATH = "./custom_components/byd_battery_box/logs/"

# Raw register dump (diagnostics, scripts/client_test.py --dump, test fixtures).
RAW_DUMP_FORMAT = 1
# writing these registers selects the tower (BMS) or the unit of the log data
RAW_SELECT = {0x0550: "bms", 0x05A0: "log"}
# paged reads after a selection: register -> selection register
RAW_PAGED = {0x0558: 0x0550, 0x05A8: 0x05A0}
# "data ready" polls after a selection
RAW_READY = {0x0551: 0x0550, 0x05A1: 0x05A0}
# serial numbers (20 ASCII characters = 10 registers): BMU in the info block,
# tower in the first part of the BMS status (register 34, after the length register)
_RAW_SERIAL_REGS = 10
_RAW_BMS_SERIAL_START = 34
# characters of the serial number kept in a redacted dump (they define the battery type)
_RAW_SERIAL_KEEP = 4


def _redact_serial_regs(regs: list[int], start: int) -> list[int]:
    """Replace the serial number characters after the battery type with 'X'."""
    result = list(regs)
    for i in range(start, min(len(result), start + _RAW_SERIAL_REGS)):
        chars = [(result[i] >> 8) & 0xFF, result[i] & 0xFF]
        for j in (0, 1):
            pos = (i - start) * 2 + j
            # keep the type prefix, padding (0) and the trailing '_'
            if pos >= _RAW_SERIAL_KEEP and chars[j] not in (0, ord("_")):
                chars[j] = ord("X")
        result[i] = (chars[0] << 8) | chars[1]
    return result


def redact_raw_registers(registers: dict[str, list[int]]) -> dict[str, list[int]]:
    """Redact the serial numbers of the BMU and the towers in a raw register dump."""
    result = dict(registers)
    for key, regs in registers.items():
        if key.startswith("0000x"):
            result[key] = _redact_serial_regs(regs, 0)
        elif key.startswith("bms") and key.endswith("/0558x65/0"):
            result[key] = _redact_serial_regs(regs, _RAW_BMS_SERIAL_START)
    return result


def _now() -> datetime:
    """Return the current local time as a timezone aware datetime."""
    return datetime.now().astimezone()


# on a reload the old client may still save its log while the new one starts
_WRITE_LOCK = threading.Lock()


@contextmanager
def _replace_file(path: str, newline: str | None = None) -> Generator[TextIO]:
    """Write a new file that replaces ``path`` once it is complete (e.g. the disk is not full)."""
    path = os.path.realpath(path)  # keep a symbolic link
    temp_path = f"{path}.tmp"
    with _WRITE_LOCK:
        try:
            with suppress(FileNotFoundError):  # left over, "x" does not follow a link
                os.remove(temp_path)
            with open(temp_path, "x", newline=newline) as file:
                with suppress(OSError):  # new file, or a file system without permissions
                    shutil.copymode(path, temp_path)
                yield file
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, path)
        except BaseException:
            with suppress(OSError):
                os.remove(temp_path)
            raise


class BydBoxClient(ExtModbusClient):
    """Async Modbus client for the BYD Battery Box."""

    _min_response_delay = 0.2  # minimum delay in s after writing a register
    _retry_delay = 0.2

    def __init__(self, host: str, port: int, unit_id: int, timeout: int, log_path: str | None = None) -> None:
        """Initialize the client."""
        super().__init__(host=host, port=port, unit_id=unit_id, timeout=timeout, framer="rtu")

        # Per-instance state. These used to be class attributes, which made all
        # client instances (e.g. the config flow validation client and the running
        # client, or two battery boxes) share and overwrite the same dicts.
        self.initialized = False
        self._bms_qty = 0
        self._modules = 0
        self._cells = 0  # number of cells per module
        self._temps = 0  # number of temp sensors per module
        self._temps_x = 0  # temperature sensors per module that are not cell temperatures
        self._bat_type = ""
        self._new_logs: dict[str, LogEntry] = {}
        self.data: dict[str, Any] = {}
        self.log: dict[str, LogEntry] = {}
        # log files that could not be written the last time
        self._unwritable: set[str] = set()

        self.data["unit_id"] = unit_id

        if log_path is None:
            log_path = DEFAULT_LOG_PATH
        self._log_path = os.path.join(log_path, "")
        self._log_csv_path = os.path.join(self._log_path, LOG_CSV_FILE)
        self._log_txt_path = os.path.join(self._log_path, LOG_TXT_FILE)
        self._log_json_path = os.path.join(self._log_path, LOG_JSON_FILE)

        # Initialize connection health monitor
        self.health_monitor = self.ConnectionHealthMonitor(self)

        # last response of every request, see get_raw_dump()
        self.raw_registers: dict[str, list[int]] = {}
        self._raw_context: dict[int, str] = {}
        self._raw_part: dict[int, int] = {}

    @staticmethod
    def raw_key(address: int, count: int, context: str = "", part: int | None = None) -> str:
        """Return the key of a request in the raw register dump.

        Examples: ``0500x19`` (BMU status), ``bms1/0558x65/2`` (3rd part of the
        status of tower 1), ``log0/05A1x1`` (ready poll of the BMU log).
        """
        key = f"{address:04X}x{count}"
        if context:
            key = f"{context}/{key}"
        if part is not None:
            key = f"{key}/{part}"
        return key

    def _record_write(self, address: int, values: list[int]) -> None:
        if address in RAW_SELECT and values:
            self._raw_context[address] = f"{RAW_SELECT[address]}{values[0]}"
            self._raw_part[address] = 0

    def _record_read(self, address: int, count: int, registers: list[int]) -> None:
        select = RAW_PAGED.get(address, RAW_READY.get(address))
        if select is None:
            key = self.raw_key(address, count)
        elif address in RAW_PAGED:
            part = self._raw_part.get(select, 0)
            self._raw_part[select] = part + 1
            key = self.raw_key(address, count, self._raw_context.get(select, ""), part)
        else:
            key = self.raw_key(address, count, self._raw_context.get(select, ""))
        self.raw_registers[key] = registers

    def get_raw_dump(self, redact: bool = True) -> dict[str, Any]:
        """Return the last response of every request, e.g. as test fixture.

        With ``redact`` the serial numbers of the BMU and the towers are replaced
        except for the first characters that define the battery type.
        """
        registers = {key: list(regs) for key, regs in sorted(self.raw_registers.items())}
        if redact:
            registers = redact_raw_registers(registers)
        return {
            "format": RAW_DUMP_FORMAT,
            "model": self.data.get("model"),
            "towers": self.data.get("towers"),
            "modules": self.data.get("modules"),
            "bmu_v": self.data.get("bmu_v"),
            "bms_v": self.data.get("bms_v"),
            "registers": registers,
        }

    def get_connection_metrics(self) -> dict[str, Any]:
        """Return current connection health data for HA sensor."""
        # Note: This is called synchronously, so we return current state without running async health check
        health_status = (
            self.health_monitor.last_success is not None and self.health_monitor.consecutive_failures < 3 and (self.health_monitor.last_latency is None or self.health_monitor.last_latency < 5.0)
        )

        return {
            "connection_quality": round(self.health_monitor.connection_quality * 100, 1),
            # measured in seconds, the sensors report milliseconds
            "last_latency": round(self.health_monitor.last_latency * 1000, 1) if self.health_monitor.last_latency else None,
            "avg_latency": round(self.health_monitor.avg_latency * 1000, 1) if self.health_monitor.avg_latency else None,
            "consecutive_failures": self.health_monitor.consecutive_failures,
            "last_success": self.health_monitor.last_success.isoformat() if self.health_monitor.last_success else None,
            "connection_health": "healthy" if health_status else "unhealthy",
        }

    class ClientBusyLock:
        """Async context manager for managing client busy state."""

        def __init__(self, client: BydBoxClient) -> None:
            self.client = client

        async def __aenter__(self) -> BydBoxClient.ClientBusyLock:
            while self.client.busy:
                await asyncio.sleep(0.1)
            self.client.busy = True
            return self

        async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
            self.client.busy = False

    class ConnectionHealthMonitor:
        """Monitors connection health metrics and quality."""

        def __init__(self, client: BydBoxClient, update_interval: int = 60) -> None:
            self.client = client
            self.last_latency: float | None = None
            self.avg_latency: float | None = None
            self.connection_quality = 1.0  # 0.0 to 1.0
            self.last_success: datetime | None = None
            self.consecutive_failures = 0
            self.update_interval = update_interval

        async def measure_latency(self) -> float | None:
            # Skip if client is busy with a data update — health checks
            # must not queue up behind real work or cause concurrent reads.
            if self.client.busy:
                _LOGGER.debug("Health check skipped, client busy")
                return None

            async with self.client.ClientBusyLock(self.client):
                start = time.perf_counter()
                try:
                    # Quick, low-impact register read for measurement
                    result = await self.client.read_holding_registers(
                        unit_id=self.client._unit_id,
                        address=0x0000,  # Basic info register - low impact
                        count=1,
                    )
                    if result:
                        latency = time.perf_counter() - start
                        self.last_latency = latency

                        # Update rolling average
                        if self.avg_latency is None:
                            self.avg_latency = latency
                        else:
                            self.avg_latency = (self.avg_latency * 0.8) + (latency * 0.2)

                        # Calculate quality score (inverse relationship with latency)
                        self.connection_quality = max(0.0, min(1.0, 2.0 / (1.0 + latency)))

                        self.last_success = _now()
                        self.consecutive_failures = 0
                        return latency
                    # no answer or a Modbus error after all retries
                    self.consecutive_failures += 1
                except Exception as e:
                    self.consecutive_failures += 1
                    _LOGGER.debug(f"Latency measurement failed: {e}")

            return None

        async def health_check(self) -> bool:
            latency = await self.measure_latency()
            # Consider healthy if latency < 5s and not too many consecutive failures
            return latency is not None and latency < 5.0 and self.consecutive_failures < 3

    async def init_data(self, close: bool = False) -> bool:
        async with self.ClientBusyLock(self):
            if not self.connected:
                await self.connect()

            try:
                result = await self.update_info_data()
            except Exception as err:
                raise Exception(f"Error reading base info unit id: {self._unit_id}: {err}") from err
            if not result:
                raise Exception(f"Error reading base info unit id: {self._unit_id}")

            try:
                result = await self.update_ext_info_data()
            except Exception as err:
                raise Exception(f"Error reading ext info unit id: {self._unit_id}: {err}") from err
            if not result:
                raise Exception(f"Error reading ext info unit id: {self._unit_id}")

            self.initialized = True
            if close:
                self.close()
            _LOGGER.debug("init done.")
            return True

    def update_log_from_file(self) -> bool:
        if not os.path.exists(self._log_path):
            try:
                os.makedirs(self._log_path, exist_ok=True)
                # never the path: the folder of an additional box is its serial number
                _LOGGER.warning("log did not exist, created new log folder")
                return False
            except OSError as err:
                _LOGGER.error(f"Failed to create log folder: {err.strerror}")
                return False

        if os.path.isfile(self._log_json_path):
            try:
                with open(self._log_json_path) as openfile:
                    # Reading from json file
                    log = json.load(openfile)
            except Exception as e:
                _LOGGER.debug(f"Failed loading json log file {e.strerror if isinstance(e, OSError) else e}")
                return False
            self.log = log
            self.data["log_entries"] = len(self.log)
            self.data["log"] = self.get_log_list(20)
            self._update_balancing_cells_totals()
            self.save_log_csv_file()
            _LOGGER.debug(f"log entries loaded: {len(log)}")

            # TODO update last_log per unit
            # last_log = logs[-1]
            # log = {'ts': ts.timestamp(), 'u': unit_id, 'c': code, 'data': hexdata}
            # last_log_id = self._get_unit_log_sensor_id(0)
            # code_desc = self._get_log_code_desc(unit_id, code)
            # self.data[last_log_id] = f'{ts.strftime("%m/%d/%Y, %H:%M:%S")} {code} {code_desc}'
            return True

        return False

    # Failed updates are logged at debug level only: they repeat with every
    # update, the coordinator reports them once.
    async def update_all_bms_status_data(self) -> bool:
        async with self.ClientBusyLock(self):
            for bms_id in range(1, self._bms_qty + 1):
                if bms_id > 0:
                    await asyncio.sleep(0.2)
                try:
                    result = await self.update_bms_status_data(bms_id)
                    if result is None:
                        # no response (BMU busy): request the tower once more
                        await asyncio.sleep(1)
                        result = await self.update_bms_status_data(bms_id)
                except Exception:
                    _LOGGER.debug(f"Error reading BMS status data {bms_id}", exc_info=True)
                    return False
                if not result:
                    _LOGGER.debug(f"Failed updating BMS {bms_id} status data")
                    return False
            return True

    async def update_all_log_data(self) -> bool:
        async with self.ClientBusyLock(self):
            result = False
            self._new_logs = {}
            for device_id in range(self._bms_qty + 1):
                if device_id > 0:
                    await asyncio.sleep(0.2)
                try:
                    result = await self.update_log_data(device_id)
                except Exception:
                    _LOGGER.debug(f"Unknown error reading log {self._get_device_name(device_id)} data", exc_info=True)
                    return False
                if not result:
                    _LOGGER.debug(f"Failed update log {self._get_device_name(device_id)} data")
                    return False

            self.data["log"] = self.get_log_list(20)
            self._update_balancing_cells_totals()
            self.data["log_entries"] = len(self.log)
            return True

    def _update_balancing_cells_totals(self) -> None:
        try:
            if len(self.log) == 0:
                # skip until logs are available
                return
            balancing_total = [0] * (max(self._bms_qty, 3) + 1)
            b_cells_total: dict[int, dict[str, int]] = {}
            for _k, log in self.log.items():
                if log["c"] == 17:
                    ts = datetime.fromtimestamp(log["ts"])
                    decoded = self.decode_bms_log_data(ts, 17, bytearray.fromhex(log["data"]))
                    b_cells = decoded["b_cells"]
                    unit_id = log["u"]
                    if not (1 <= unit_id < len(balancing_total)):
                        continue
                    balancing_total[unit_id] += 1
                    unit_b_cells_total: dict[str, int] = b_cells_total.get(unit_id, {})
                    for cell_id in b_cells:
                        if cell_id in unit_b_cells_total:
                            unit_b_cells_total[cell_id] += 1
                        else:
                            unit_b_cells_total[cell_id] = 1
                    b_cells_total[unit_id] = unit_b_cells_total

            for bms_id in range(1, self._bms_qty + 1):
                r = None
                cells_total = b_cells_total.get(bms_id)
                if cells_total is not None:
                    r = self._get_balancings_totals_per_module(cells_total)
                self.data[f"bms{bms_id}_b_total"] = balancing_total[bms_id]
                self.data[f"bms{bms_id}_b_cells_total"] = r
        except Exception as e:
            _LOGGER.error(f"Unknown error calculation balancing totals {e}", exc_info=True)
        # _LOGGER.debug(f'balancing {balancing_total[1]} {self._b_cells_total.get(1)}')
        # _LOGGER.debug(f'balancing {balancing_total[2]} {self._b_cells_total.get(2)}')

    def _get_balancings_totals_per_module(self, t: dict[str, int]) -> list[dict[str, Any]]:
        r = []
        for m in range(self._modules):
            mct = []
            for c in range(self._cells):
                ct = t.get(str((m * self._cells) + c))
                if ct is None:
                    ct = 0
                mct.append(ct)
            r.append({"m": m, "bct": mct})
        return r

    def _get_inverter_model(self, model: str, id: int) -> str:
        inverter = None
        if model == "LVS":
            inverter = LVS_INVERTER_LIST.get(id)
        elif model == "HVL":
            inverter = HVL_INVERTER_LIST.get(id)
        else:  # HVM, HVS
            inverter = INVERTER_LIST.get(id)
        if inverter is None:
            inverter = f"Unknown: {id} {model}"
            _LOGGER.error(f"unknown inverter. model: {model} inverter id: {id}")
        return inverter

    async def update_info_data(self) -> bool:
        """Read the static information of the BMU (serial, firmware, configuration)."""
        regs = await self.get_registers(address=0x0000, count=20)
        if regs is None:
            return False

        bmuSerial = self.regs_string(regs[0:10])[:-1]
        # 10-12 ?
        _LOGGER.debug(f"bmu reg 10-12: {regs[10:12]}")
        bmu_v_A_1, bmu_v_A_2 = self.convert_from_registers_int8(regs[12:13])
        bmu_v_B_1, bmu_v_B_2 = self.convert_from_registers_int8(regs[13:14])
        bms_v1, bms_v2 = self.convert_from_registers_int8(regs[14:15])
        bmu_area, bms_area = self.convert_from_registers_int8(regs[15:16])
        towers, modules = self.convert_from_registers_int4(regs[16:17])
        application_id, lvs_type_id = self.convert_from_registers_int8(regs[17:18])
        phase_id = self.convert_from_registers_int8(regs[18:19])[0]
        # 19-21 ?
        _LOGGER.debug(f"bmu reg 19-21: {regs[19:21]}")

        bat_type = "NA"
        if bmuSerial.startswith("P03") or bmuSerial.startswith("E0P3"):
            # Modules in series
            bat_type = "HV"
            if towers > 3:
                _LOGGER.warning("BMU reports %s towers, an HV system has at most 3: using 3", towers)
                towers = 3
        elif bmuSerial.startswith("P02") or bmuSerial.startswith("P011"):
            # Modules in parallel
            bat_type = "LV"
            # LV systems count from 0; expected, so not a warning on every start
            towers += 1
            _LOGGER.debug("LV towers set to %s, BMU reported %s", towers, towers - 1)
        else:
            _LOGGER.error(f"Battery type HV/LV could not be determined. SN starts with: {bmuSerial[:4]} ")

        bmu_v_A = f"{bmu_v_A_1}.{bmu_v_A_2}"
        bmu_v_B = f"{bmu_v_B_1}.{bmu_v_B_2}"
        bms_v = f"{bms_v1}.{bms_v2}"

        if bmu_area == 0:
            bmu_v = bmu_v_A
        else:
            bmu_v = bmu_v_B

        self.data["serial"] = bmuSerial
        # self.data['serial'] = "xxxxxxxxxxxxxxxxxxx"  # for screenshots
        self.data["bat_type"] = bat_type
        self.data["bmu_v_A"] = bmu_v_A
        self.data["bmu_v_B"] = bmu_v_B
        self.data["bmu_v"] = bmu_v
        self.data["bms_v"] = bms_v
        self.data["bmu_area"] = WORKING_AREA[bmu_area]
        self.data["bms_area"] = WORKING_AREA[bms_area]
        self.data["towers"] = towers
        self.data["modules"] = modules
        self._bms_qty = towers
        self._modules = modules
        self._bat_type = bat_type

        self.data["application"] = APPLICATION_LIST[application_id]
        self.data["lvs_type"] = lvs_type_id
        self.data["phase"] = PHASE_LIST[phase_id]

        return True

    async def update_ext_info_data(self) -> bool:
        """Read the battery type and inverter, derive model and capacity."""
        regs = await self.get_registers(address=0x0010, count=2)
        if regs is None:
            return False

        inverter_id = self.convert_from_registers_int8(regs[0:1])[0]
        bat_type_id = self.convert_from_registers_int8(regs[1:2])[0]

        model, capacity_module = "NA", 0.0
        if self._bat_type == "HV":
            if bat_type_id == 0:
                model = "HVL"
            elif bat_type_id == 1:
                model = "HVM"
            elif bat_type_id == 2:
                model = "HVS"
            else:
                _LOGGER.error(f"Unknown HV battery type {bat_type_id}")
        elif self._bat_type == "LV":
            if bat_type_id == 0:
                model = "LVL"  # Assumption
            elif bat_type_id == 2:
                model = "LVS"
            else:
                # LVS Lite, LV Flex, LV Flex Lite
                _LOGGER.error(f"Unknown LV battery type {bat_type_id}")

        specs: dict[str, Any] | None = MODULE_SPECS.get(model)
        if specs is not None:
            capacity_module = specs["capacity"]
            self._cells = specs["cells"]
            self._temps = specs["sensors_t"]
            self._temps_x = specs.get("sensors_x", 0)

        if model == "LVL":
            # Every LVL battery answers as its own BMS with one 16 cell module;
            # the BMU reports them as modules of one tower.
            self._bms_qty = self._modules
            self._modules = 1
            self.data["towers"] = self._bms_qty
            self.data["modules"] = self._modules

        capacity = self._bms_qty * self._modules * capacity_module

        self.data["inverter"] = self._get_inverter_model(model, inverter_id)
        self.data["model"] = model
        self.data["capacity"] = capacity
        self.data["sensors_t"] = self._temps
        self.data["cells"] = self._cells

        return True

    async def update_bmu_status_data(self) -> bool:
        """Read the BMU status data."""
        async with self.ClientBusyLock(self):
            regs = await self.get_registers(address=0x0500, count=21)  # 1280
            if regs is None:
                _LOGGER.debug("update_bmu_status_data regs is None")
                return False

            soc = self.regs_uint16(regs[0:1])
            max_cell_voltage = round(self.regs_uint16(regs[1:2]) * 0.01, 2)
            min_cell_voltage = round(self.regs_uint16(regs[2:3]) * 0.01, 2)
            soh = self.regs_uint16(regs[3:4])
            current = round(self.regs_int16(regs[4:5]) * 0.1, 1)
            bat_voltage = round(self.regs_uint16(regs[5:6]) * 0.01, 2)
            max_cell_temp = self.regs_int16(regs[6:7])
            min_cell_temp = self.regs_int16(regs[7:8])
            bmu_temp = self.regs_int16(regs[8:9])
            # 9-12 ?
            if regs[9:13] != [0, 792, 0, 0]:
                _LOGGER.debug(f"bmu status reg 9-12: {regs[9:13]} [0, 792, 0, 0]")
            errors = self.regs_uint16(regs[13:14])
            param_t_v1, param_t_v2 = self.convert_from_registers_int8(regs[14:15])
            output_voltage = round(self.regs_uint16(regs[16:17]) * 0.01, 2)
            # TODO: change to use standard pymodbus function once HA has been upgraded to later version
            # LVL BMUs count the lifetime energy in Wh, the other models in 0.1 kWh
            lfte_scale = 0.001 if self.data.get("model") == "LVL" else 0.1
            charge_lfte = self.regs_uint32_le(regs[17:19]) * lfte_scale
            discharge_lfte = self.regs_uint32_le(regs[19:21]) * lfte_scale

            param_t_v = f"{param_t_v1}.{param_t_v2}"
            efficiency = round((discharge_lfte / charge_lfte) * 100.0, 1) if charge_lfte else None

            self.data["soc"] = soc
            self.data["max_cell_v"] = max_cell_voltage
            self.data["min_cell_v"] = min_cell_voltage
            self.data["soh"] = soh
            self.data["current"] = current
            self.data["bat_voltage"] = bat_voltage
            self.data["max_cell_temp"] = max_cell_temp
            self.data["min_cell_temp"] = min_cell_temp
            self.data["bmu_temp"] = bmu_temp
            self.data["errors"] = self.bitmask_to_string(errors, BMU_ERRORS, "Normal")
            self.data["param_t_v"] = param_t_v
            self.data["output_voltage"] = output_voltage
            self.data["power"] = current * output_voltage
            self.data["charge_lfte"] = charge_lfte
            self.data["discharge_lfte"] = discharge_lfte
            self.data["efficiency"] = efficiency
            self.data["updated"] = _now()

            return True

    async def update_bms_status_data(self, bms_id: int) -> bool | None:
        """Read the status data of one tower (BMS)."""

        await self.write_registers(unit_id=self._unit_id, address=0x0550, payload=[bms_id, 0x8100])

        response_reg = await self._wait_for_response(address=0x0551)
        if not response_reg:
            return None

        regs = []
        for i in range(4):
            new_regs = await self.get_registers(address=0x0558, count=65)
            if new_regs is None:
                _LOGGER.debug(f"Failed reading BMS {bms_id} status part {i}")
                return False
            else:
                regs += new_regs

        if len(regs) != 260:
            _LOGGER.debug(f"unexpected number of BMS {bms_id} status regs: {len(regs)}")
            return False

        # skip 1st register with length
        max_voltage = round(self.regs_int16(regs[1:2]) * 0.001, 3)
        if max_voltage > 5:
            _LOGGER.debug(f"BMS {bms_id} unexpected max voltage {max_voltage}")
            return False
        _ = round(self.regs_int16(regs[2:3]) * 0.001, 3)  # min_voltage - parsed for register completeness
        max_voltage_cell_module, min_voltage_cell_module = self.convert_from_registers_int8(regs[3:4])
        max_temp = self.regs_int16(regs[4:5])
        min_temp = self.regs_int16(regs[5:6])
        max_temp_cell_module, min_temp_cell_module = self.convert_from_registers_int8(regs[6:7])

        cell_balancing = []
        balancing_cells = 0
        for m in range(self._modules):
            flags = self.regs_uint16(regs[7 + m : 7 + m + 1])
            bl = []
            for bit in range(16):
                # b = flags & (1>>bit)
                b = flags >> bit & 1
                # _LOGGER.debug(f'bit {b} {flags} {bit} {m}')
                balancing_cells += b
                bl.append(b)
            cell_balancing.append({"m": m + 1, "b": bl})

        # TODO: change to use standard pymodbus function once HA has been upgraded to later version
        charge_lfte = self.regs_uint32_le(regs[15:17]) * 0.001
        discharge_lfte = self.regs_uint32_le(regs[17:19]) * 0.001
        # 20 ?
        reg20 = self.regs_uint16(regs[20:21])
        reg20a, reg20b = self.convert_from_registers_int8(regs[3:4])
        _LOGGER.debug(f"bms {bms_id} reg 20: uint16 {reg20} int8 a {reg20a} b {reg20b}")

        bat_voltage = round(self.regs_int16(regs[21:22]) * 0.1, 2)
        # 22 ?
        if regs[22] != 0:
            _LOGGER.debug(f"bms {bms_id} reg 22: {regs[22]} 0")
        # 23 ? Switch State ?
        if regs[23] != 1560:
            _LOGGER.debug(f"bms {bms_id} reg 23: {regs[23]} 1560")

        output_voltage = round(self.regs_int16(regs[24:25]) * 0.1, 2)
        soc = round(self.regs_int16(regs[25:26]) * 0.1, 2)
        soh = self.regs_int16(regs[26:27])
        current = round(self.regs_int16(regs[27:28]) * 0.1, 2)
        warnings1 = self.regs_uint16(regs[28:29])
        warnings2 = self.regs_uint16(regs[29:30])
        warnings3 = self.regs_uint16(regs[30:31])
        # 31-33 ?, 34-43 serial number of the tower (never logged), 44-47 ?
        if regs[31:34] != [6659, 7683, 256]:
            _LOGGER.debug(f"bms {bms_id} reg 31-33: {regs[31:34]} [6659, 7683, 256]")
        if regs[44:48] != [30840, 30840, 270, 270]:
            _LOGGER.debug(f"bms {bms_id} reg 44-48: {regs[44:48]} [30840, 30840, 270, 270]")

        errors = self.regs_uint16(regs[48:49])
        all_cell_voltages = []
        cell_voltages: list[dict[str, Any]] = []

        regs_voltages = regs[49:65] + regs[66:130] + regs[131:180]
        regs_temps = regs[180:195] + regs[196:213]

        all_cell_temps = []
        cell_temps = []  # list of dict

        temp_parts = 0
        if self._temps > 0:
            # two sensors per register
            temp_parts = (self._temps + self._temps_x + 1) // 2

        for m in range(self._modules):
            values = []
            for i in range(self._cells):
                voltage = self.regs_int16(regs_voltages[i + m * 16 : i + m * 16 + 1])
                values.append(voltage)
            all_cell_voltages += values
            cell_voltages.append({"m": m + 1, "v": values})
            values = []
            for i in range(temp_parts):
                values += self.convert_from_registers_int8(regs_temps[i + m * 4 : i + m * 4 + 1])
            # drop the unused half of the last register when the count is odd
            values = values[: self._temps + self._temps_x]
            other_temps = values[self._temps :]
            values = values[: self._temps]
            all_cell_temps += values
            if other_temps:
                cell_temps.append({"m": m + 1, "t": values, "x": other_temps})
            else:
                cell_temps.append({"m": m + 1, "t": values})

        # calculate quantity cells balancing
        # balancing_cells = 0
        # for cell in cell_flags:
        #   if cell['f'] & 1 == 1:
        #      balancing_cells += 1

        efficiency = round((discharge_lfte / charge_lfte) * 100.0, 1) if charge_lfte else None

        avg_cell_voltage = round(sum(all_cell_voltages) / len(all_cell_voltages) * 0.001, 3)
        avg_cell_temp = round(sum(all_cell_temps) / len(all_cell_temps), 1)
        # Compute actual per-update extremes by iterating through all_cell_voltages (values are in mV)
        calc_max_c_v = round(max(all_cell_voltages) * 0.001, 3)
        calc_min_c_v = round(min(all_cell_voltages) * 0.001, 3)

        warnings_list = self.bitmask_to_strings(warnings1, BMS_WARNINGS) + self.bitmask_to_strings(warnings2, BMS_WARNINGS) + self.bitmask_to_strings(warnings3, BMS_WARNINGS3)
        warnings = self.strings_to_string(strings=warnings_list, default="Normal", max_length=255)

        updated = _now()

        self.data[f"bms{bms_id}_max_c_v"] = calc_max_c_v
        self.data[f"bms{bms_id}_min_c_v"] = calc_min_c_v
        self.data[f"bms{bms_id}_max_c_v_id"] = max_voltage_cell_module
        self.data[f"bms{bms_id}_min_c_v_id"] = min_voltage_cell_module
        self.data[f"bms{bms_id}_max_c_t"] = max_temp
        self.data[f"bms{bms_id}_min_c_t"] = min_temp
        self.data[f"bms{bms_id}_max_c_t_id"] = max_temp_cell_module
        self.data[f"bms{bms_id}_min_c_t_id"] = min_temp_cell_module
        self.data[f"bms{bms_id}_balancing_qty"] = balancing_cells
        self.data[f"bms{bms_id}_soc"] = soc
        self.data[f"bms{bms_id}_soh"] = soh
        self.data[f"bms{bms_id}_current"] = current
        self.data[f"bms{bms_id}_bat_voltage"] = bat_voltage
        self.data[f"bms{bms_id}_output_voltage"] = output_voltage
        self.data[f"bms{bms_id}_charge_lfte"] = charge_lfte
        self.data[f"bms{bms_id}_discharge_lfte"] = discharge_lfte
        self.data[f"bms{bms_id}_efficiency"] = efficiency

        self.data[f"bms{bms_id}_warnings"] = warnings
        self.data[f"bms{bms_id}_errors"] = self.bitmask_to_string(errors, BMS_ERRORS, "Normal")
        self.data[f"bms{bms_id}_cell_balancing"] = cell_balancing
        self.data[f"bms{bms_id}_cell_voltages"] = cell_voltages
        self.data[f"bms{bms_id}_avg_c_v"] = avg_cell_voltage
        # Update history of cell voltage extremes (max/min of individual cells)
        # Use the per-update extremes computed from all cells above.
        max_key = f"bms{bms_id}_max_history_c_v"
        min_key = f"bms{bms_id}_min_history_c_v"
        prev_max = self.data.get(max_key)
        prev_min = self.data.get(min_key)
        try:
            if prev_max is None or calc_max_c_v > prev_max:
                self.data[max_key] = calc_max_c_v
            if prev_min is None or calc_min_c_v < prev_min:
                self.data[min_key] = calc_min_c_v
        except Exception:
            # In case previous values are not numeric, reset to current per-update extremes
            self.data[max_key] = calc_max_c_v
            self.data[min_key] = calc_min_c_v

        # Per-cell history (mV): maintain element-wise max/min for each cell across updates
        max_hist_key = f"bms{bms_id}_cell_voltages_max_history"
        min_hist_key = f"bms{bms_id}_cell_voltages_min_history"
        prev_max_hist: Any = self.data.get(max_hist_key)
        prev_min_hist: Any = self.data.get(min_hist_key)

        def same_shape(a: Any, b: Any) -> bool:
            try:
                if a is None or b is None:
                    return False
                if len(a) != len(b):
                    return False
                for i in range(len(a)):
                    if a[i].get("m") != b[i].get("m"):
                        return False
                    va = a[i].get("v") or []
                    vb = b[i].get("v") or []
                    if len(va) != len(vb):
                        return False
                return True
            except Exception:
                return False

        # initialize if first time or shape mismatch
        if not same_shape(prev_max_hist, cell_voltages) or not same_shape(prev_min_hist, cell_voltages):
            self.data[max_hist_key] = json.loads(json.dumps(cell_voltages))
            self.data[min_hist_key] = json.loads(json.dumps(cell_voltages))
        else:
            # update histories element-wise
            try:
                new_max_hist = []
                new_min_hist = []
                for idx, mod in enumerate(cell_voltages):
                    cur_vals = mod.get("v") or []
                    pm = prev_max_hist[idx].get("v") or []
                    pn = prev_min_hist[idx].get("v") or []
                    max_vals = []
                    min_vals = []
                    for j in range(len(cur_vals)):
                        v = cur_vals[j]
                        max_prev = pm[j]
                        min_prev = pn[j]
                        max_vals.append(max(v, max_prev))
                        min_vals.append(min(v, min_prev))
                    new_max_hist.append({"m": mod.get("m"), "v": max_vals})
                    new_min_hist.append({"m": mod.get("m"), "v": min_vals})
                self.data[max_hist_key] = new_max_hist
                self.data[min_hist_key] = new_min_hist
            except Exception:
                # fallback to reinit on any unexpected shape/value issues
                self.data[max_hist_key] = json.loads(json.dumps(cell_voltages))
                self.data[min_hist_key] = json.loads(json.dumps(cell_voltages))

        # Update history of per-cell min/max voltages (based on current cell_voltages in mV)
        # Initialize structures on first run to current values
        def clone_cells(src: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [{"m": item["m"], "v": list(item["v"])} for item in src]

        # Flatten helper to compute overall min/max state values in V
        def flatten_values(cells: list[dict[str, Any]]) -> list[int]:
            vals = []
            for item in cells:
                vals.extend(item["v"])
            return vals

        max_hist_key_cells = f"bms{bms_id}_max_history_cell_voltage_cells"
        min_hist_key_cells = f"bms{bms_id}_min_history_cell_voltage_cells"
        max_hist_key = f"bms{bms_id}_max_history_cell_voltage"
        min_hist_key = f"bms{bms_id}_min_history_cell_voltage"

        # also when a restored history has other modules or cells than the battery
        if not same_shape(self.data.get(max_hist_key_cells), cell_voltages):
            self.data[max_hist_key_cells] = clone_cells(cell_voltages)
        if not same_shape(self.data.get(min_hist_key_cells), cell_voltages):
            self.data[min_hist_key_cells] = clone_cells(cell_voltages)

        # Update per-cell
        for mi, module in enumerate(cell_voltages):
            cur_vals = module["v"]
            max_vals = self.data[max_hist_key_cells][mi]["v"]
            min_vals = self.data[min_hist_key_cells][mi]["v"]
            for ci, mv in enumerate(cur_vals):
                if mv > max_vals[ci]:
                    max_vals[ci] = mv
                if mv < min_vals[ci]:
                    min_vals[ci] = mv

        # Compute sensor state values (V)
        max_mv = max(flatten_values(self.data[max_hist_key_cells])) if self.data[max_hist_key_cells] else None
        min_mv = min(flatten_values(self.data[min_hist_key_cells])) if self.data[min_hist_key_cells] else None
        if max_mv is not None:
            self.data[max_hist_key] = round(max_mv * 0.001, 3)
        if min_mv is not None:
            self.data[min_hist_key] = round(min_mv * 0.001, 3)

        self.data[f"bms{bms_id}_cell_temps"] = cell_temps
        self.data[f"bms{bms_id}_avg_c_t"] = avg_cell_temp

        self.data[f"bms{bms_id}_updated"] = updated

        return True

    async def update_log_data(self, unit_id: int, log_depth: int = 1) -> bool:
        entries = 0
        if log_depth == 1:
            update_last = True
        else:
            update_last = False

        for _i in range(log_depth):
            new = await self._read_log_data_unit(unit_id, update_last=update_last)
            if new is None:
                return False
            entries += new
            if log_depth > 1:
                if new < 20:
                    break
                _LOGGER.warning(f"...updating {self._get_device_name(unit_id)} log {entries} entries.")
        if log_depth > 1:
            _LOGGER.warning(f"Finished updating {self._get_device_name(unit_id)} log; found {entries} log entries.")
        return True

    async def _wait_for_response(self, address: int, ready_response: int = 0x8801) -> bool:
        response_reg = 0
        timeout = 5
        dt: float = 0
        # j = 0
        # start = _now()
        await asyncio.sleep(self._min_response_delay)
        while response_reg != ready_response and dt < timeout and not self._closed:  # wait for the response
            await asyncio.sleep(self._retry_delay)
            dt += self._retry_delay
            try:
                data = await self.read_holding_registers(unit_id=self._unit_id, address=address, count=1)
                if data is not None:
                    if not data.isError():
                        response_reg = data.registers[0]
                    else:
                        _LOGGER.debug(f"error while waiting for response {address} {data}")
            except Exception:
                _LOGGER.debug(f"error while waiting for response {address}", exc_info=True)
            # j += 1
        if response_reg == ready_response:
            # _LOGGER.debug(f'waiting for ready response took {j} pings and {(_now() - start).total_seconds()}s {dt}')
            return True
        elif dt < timeout:
            # reported by the coordinator if it repeats
            _LOGGER.debug(f"unexpected wait response {response_reg}")
            return False
        else:
            # the BMU is busy now and then; reported by the coordinator if it repeats
            _LOGGER.debug(f"wait for response timeout. {address}")
            return False

    async def _read_log_data_unit(self, unit_id: int, update_last: bool = True) -> int | None:
        """Read 20 log entries of one unit, return the number of entries or None on errors."""
        # _LOGGER.debug(f'start updating log data {self._get_device_name(unit_id)} update_last: {update_last}')
        try:
            await self.write_registers(unit_id=self._unit_id, address=0x05A0, payload=[unit_id, 0x8100])
        except Exception:
            _LOGGER.debug(f"read {self._get_device_name(unit_id)} log data error when requesting data", exc_info=True)
            return None

        response_reg = await self._wait_for_response(address=0x05A1)
        if not response_reg:
            return None

        regs = []
        for i in range(5):
            new_regs = await self.get_registers(address=0x05A8, count=65)
            if new_regs is None:
                _LOGGER.debug(f"Failed reading {self._get_device_name(unit_id)} log part: {i}")
                return None
            else:
                regs += new_regs[1:]  # skip first byte

        if len(regs) == 0 or len(regs) != 320:
            _LOGGER.debug(f"Unexpected number of {self._get_device_name(unit_id)}  log regs: {len(regs)}")
            return None

        entries = 0
        ts: datetime | None = None
        for i in range(0, 20):
            sub_regs = regs[i * 15 : i * 15 + 15]

            data = bytearray()
            data.append(sub_regs[3] & 0xFF)
            for reg in sub_regs[4:]:
                data.append(reg >> 8 & 0xFF)
                data.append(reg & 0xFF)

            code, year = self.convert_from_registers_int8(sub_regs[0:1])
            month, day = self.convert_from_registers_int8(sub_regs[1:2])
            hour, minute = self.convert_from_registers_int8(sub_regs[2:3])
            second, dummy = self.convert_from_registers_int8(sub_regs[3:4])

            if year == 0 and month == 0 and day == 0 and code == 0:
                _LOGGER.debug(f"Reached end: {i} {year}-{month}-{day} {hour}:{minute}:{second} code: {code}")
                break
            if year in [255]:
                _LOGGER.error(f"Invalid year in log entry: {i} {year}-{month}-{day} {hour}:{minute}:{second} code: {code}")
                break

            if month in [0, 13]:
                _LOGGER.warning(f"Invalid month in log entry: {i} {year}-{month}-{day} {hour}:{minute}:{second} code: {code}")
                month = 1
            if day == 0:
                _LOGGER.warning(f"Invalid day in log entry: {i} {year}-{month}-{day} {hour}:{minute}:{second} code: {code}")
                day = 1

            try:
                year += 2000
                ts = datetime(year=year, month=month, day=day, hour=hour, minute=minute, second=second)
            except Exception as e:
                _LOGGER.error(f"Failed to derive log timestamp entry: {i} {year}-{month}-{day} {hour}:{minute}:{second} code: {code} exception: {e}")
                break

            k = f"{ts.strftime('%Y%m%d %H:%M:%S')}-{code}-{unit_id}"
            entries += 1
            # _LOGGER.debug(f'log {i} {k}')

            if k not in self.log:
                hexdata = binascii.hexlify(data).decode("ascii")
                entry = {"ts": ts.timestamp(), "u": unit_id, "c": code, "data": hexdata}
                self._new_logs[k] = entry
                self.log[k] = entry

            if update_last and i == 0:
                last_log_id = self._get_unit_log_sensor_id(unit_id)
                code_desc = self._get_log_code_desc(unit_id, code)
                self.data[last_log_id] = f"{ts.strftime('%m/%d/%Y, %H:%M:%S')} {code} {code_desc}"

        self.data["log_count"] = len(self.log)

        return entries

    def _get_unit_log_sensor_id(self, unit_id: int) -> str:
        if unit_id == 0:
            last_log_id = "bmu_last_log"
        else:
            last_log_id = f"bms{unit_id}_last_log"
        return last_log_id

    def _get_device_name(self, device_id: int) -> str:
        if device_id == 0:
            unit = "BMU"
        else:
            unit = f"BMS {device_id}"
        return unit

    def _get_log_code_desc(self, unit_id: int, code: int) -> str:
        if unit_id == 0:
            code_desc = self.get_value_from_dict(BMU_LOG_CODES, code, "Not available")
        else:
            code_desc = self.get_value_from_dict(BMS_LOG_CODES, code, "Not available")
        return code_desc

    def save_log_entries(self, append: bool = True, retention_days: int = 30) -> bool:
        """Save log entries with configurable retention to prevent unlimited growth."""
        # Apply retention policy - remove entries older than retention_days
        cutoff_timestamp = _now().timestamp() - (retention_days * 24 * 60 * 60)

        # Filter logs to only keep entries within retention period
        filtered_logs = {key: entry for key, entry in self.log.items() if entry["ts"] >= cutoff_timestamp}

        # Log removal statistics
        removed_count = len(self.log) - len(filtered_logs)
        if removed_count > 0:
            _LOGGER.info(f"Log retention: removed {removed_count} entries older than {retention_days} days")

        # Replace the stored log with the filtered entries
        self.log = dict(sorted(filtered_logs.items()))

        # Save filtered logs to files (preserving exact existing format)
        self.save_log_csv_file()
        self.save_log_json_file()

        _LOGGER.debug(f"Saved {len(self._new_logs)} new log entries. Total after retention: {len(self.log)}")
        return True

    def save_log_json_file(self) -> None:
        # log_s = dict(sorted(log.items()))
        try:
            with _replace_file(self._log_json_path) as outfile:
                json.dump(self.log, outfile, indent=1, sort_keys=False, default=str)
        except OSError as err:
            self._report_write_error(self._log_json_path, err)
        else:
            self._unwritable.discard(self._log_json_path)

    def save_log_csv_file(self) -> None:
        try:
            with _replace_file(self._log_csv_path, newline="") as file:
                writer = csv.writer(file)
                writer.writerow(["ts", "unit", "code", "description", "detail", "data"])

                for _k, entry in self.log.items():
                    unit_id, unit_name, ts, code, data = self.split_log_entry(entry)
                    code_desc, decoded = self.decode_log_data(unit_id, ts, code, data)
                    detail = decoded["desc"]
                    log_list = [ts.strftime("%Y%m%d %H:%M:%S"), unit_name, code, code_desc, detail, binascii.hexlify(data).decode("ascii")]
                    writer.writerow(log_list)
        except OSError as err:
            self._report_write_error(self._log_csv_path, err)
        else:
            self._unwritable.discard(self._log_csv_path)

    def _report_write_error(self, path: str, err: OSError) -> None:
        """Log a warning once until all log files can be written again.

        Only the file name and the reason: the folder of an additional box is
        its serial number.
        """
        _LOGGER.log(
            logging.DEBUG if self._unwritable else logging.WARNING,
            "Cannot write the battery log files (%s: %s), check the free space and the permissions of the Home Assistant configuration folder; the log entries are only kept in memory",
            os.path.basename(path),
            err.strerror,
        )
        self._unwritable.add(path)

    def split_log_entry(self, log: LogEntry) -> tuple[int, str, datetime, int, bytearray]:
        unit_id = int(log["u"])
        unit_name = self._get_device_name(unit_id)
        code = int(log["c"])
        ts = datetime.fromtimestamp(log["ts"])
        data = bytearray.fromhex(log["data"])

        return unit_id, unit_name, ts, code, data

    def get_log_list(self, max_length: int) -> list[dict[str, Any]]:
        logs = sorted(self.log.items(), reverse=True)
        log_list = []
        for _k, log in logs[:max_length]:
            unit_id, unit_name, ts, code, data = self.split_log_entry(log)
            code_desc, decoded = self.decode_log_data(unit_id, ts, code, data)
            detail = decoded.get("desc")
            hexdata = log["data"]
            decoded.pop("desc")
            log_list.append({"ts": ts, "u": unit_name, "c": code, "d": code_desc, "data": decoded, "detail": detail, "hexdata": hexdata})

        return log_list

    def decode_log_data(self, unit_id: int, ts: datetime, code: int, data: bytearray) -> tuple[str, dict[str, Any]]:
        decoded = {}
        if unit_id == 0:
            code_desc = self.get_value_from_dict(BMU_LOG_CODES, code, "Not available")
            decoded = self.decode_bmu_log_data(ts, code, data)
        else:
            code_desc = self.get_value_from_dict(BMS_LOG_CODES, code, "Not available")
            decoded = self.decode_bms_log_data(ts, code, data)

        if len(decoded) > 0:
            decoded["desc"] = self.log_data_to_str(decoded)
        else:
            decoded["desc"] = f"Not decoded: {binascii.hexlify(data).decode('ascii')}"

        return code_desc, decoded

    def decode_bmu_log_data(self, ts: datetime, code: int, data: bytearray) -> dict[str, Any]:
        datapoints: dict[str, Any] = {}

        if code == 0:
            datapoints["bootl"] = data[0]
            if data[1] == 0:
                datapoints["exec"] = "A"
            elif data[1] == 1:
                datapoints["exec"] = "B"
            else:
                datapoints["exec"] = data[1]
            datapoints["firmware_v"] = f"{data[2]:d}" + "." + f"{data[3]:d}"
        elif code == 1:
            if data[0] == 0:
                datapoints["switchoff"] = "0"
            elif data[0] == 1:
                datapoints["switchoff"] = "LED button"
            else:
                datapoints["switchoff"] = data[0]
        elif code == 2:
            if data[0] == 0:
                event = "Error/Warning cleared"
            else:
                error_code = data[1]
                if error_code != 23:
                    error = self.get_value_from_dict(BMU_LOG_ERRORS, error_code, "Undefined")
                    event = f"Error; {error.lower()}"
                else:
                    warnings = int(data[2] * 0x100 + data[3])
                    warnings_list = self.bitmask_to_strings(warnings, BMU_LOG_WARNINGS)
                    event = f"Warning; {self.strings_to_string(warnings_list).lower()}"

            datapoints["event"] = event
            datapoints["c_max_v"] = self.convert_from_byte_uint16(data, 4)
            datapoints["c_min_v"] = self.convert_from_byte_uint16(data, 6)
            datapoints["bat_max_t"] = data[8]
            datapoints["bat_min_t"] = data[9]
            datapoints["bat_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 10), -1, 1)
            datapoints["soc"] = data[12]
            datapoints["soh"] = data[13]
        elif code == 32:
            datapoints["p_status"] = self.get_value_from_dict(BMU_STATUS, data[1], "NA")
            datapoints["n_status"] = self.get_value_from_dict(BMU_STATUS, data[0], "Undefined")
        elif code == 34:
            datapoints["firmware_v"] = f"{data[1]:d}" + "." + f"{data[2]:d}"
            datapoints["mcu"] = data[4]
        elif code == 35:
            datapoints["firmware_v"] = f"{data[1]:d}" + "." + f"{data[2]:d}"
            datapoints["mcu"] = data[4]
        elif code == 36:
            running_time = data[0] * 0x01000000 + data[1] * 0x00010000 + data[2] * 0x00000100 + data[3]
            datapoints["rtime"] = running_time
            datapoints["bmu_qty_c"] = data[4]
            datapoints["bmu_qty_t"] = data[5]
            datapoints["c_max_v"] = self.convert_from_byte_uint16(data, 6)
            datapoints["c_min_v"] = self.convert_from_byte_uint16(data, 8)
            datapoints["c_max_t"] = data[10]
            datapoints["c_min_t"] = data[11]
            datapoints["out_a"] = self.calculate_value(self.convert_from_byte_int16(data, 12), -1, 1)
            datapoints["out_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 14), -1, 1)
            datapoints["acc_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 16), -1, 1)
            datapoints["bms_addr"] = data[18]
            datapoints["m_type"] = self.get_value_from_dict(MODULE_TYPE, data[19], "Undefined")
            datapoints["m_qty"] = data[20]
        elif code == 38:
            datapoints["max_charge_a"] = self.calculate_value(self.convert_from_byte_int16(data, 0), -1, 1)
            datapoints["max_discharge_a"] = self.calculate_value(self.convert_from_byte_int16(data, 2), -1, 1)
            datapoints["max_charge_v"] = self.calculate_value(self.convert_from_byte_int16(data, 4), -1, 1)
            datapoints["max_discharge_v"] = self.calculate_value(self.convert_from_byte_int16(data, 6), -1, 1)
            datapoints["status"] = [self.get_value_from_dict(BMU_STATUS, data[8], "Undefined")]
            datapoints["bat_t"] = data[9]
            datapoints["inverter"] = self.get_value_from_dict(INVERTER_LIST, data[10], "Undefined")
            datapoints["bms_qty"] = data[11]
        elif code == 40:
            datapoints["firmware_n1"] = data[0]
            datapoints["firmware_v1"] = f"{data[1]:d}" + "." + f"{data[2]:d}"
            datapoints["firmware_n2"] = data[3]
            datapoints["firmware_v2"] = f"{data[4]:d}" + "." + f"{data[5]:d}"
            if data[6] != 0xFF:
                datapoints["firmware_n3"] = data[6]
                datapoints["firmware_v3"] = f"{data[7]:d}" + "." + f"{data[8]:d}"
        elif code == 41:
            # ?
            pass
        elif code == 45:
            # status = self.get_value_from_dict(BMU_STATUS, data[0], 'Undefined')
            datapoints["status"] = f"{data[0]}"
            # 0: 0-1
            # 1: 0
            # 2: 0-1
            # 3: x02
            datapoints["out_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 4), -1, 1)
            datapoints["bat_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 6), -1, 1)
            # 8: 00
            # 9: 00
            datapoints["soc_a"] = self.calculate_value(self.convert_from_byte_uint16(data, 10), -1, 1)
            datapoints["soc_b"] = self.calculate_value(self.convert_from_byte_uint16(data, 12), -1, 1)
        elif code == 101:
            if data[0] == 0:
                datapoints["bms_updt"] = "A"
            else:
                datapoints["bms_updt"] = "B"
            datapoints["firmware_v"] = f"{data[1]:d}" + "." + f"{data[2]:d}"
        elif code == 102:
            if data[0] == 0:
                datapoints["bms_updt"] = "A"
            else:
                datapoints["bms_updt"] = "B"
            datapoints["firmware_v"] = f"{data[1]:d}" + "." + f"{data[2]:d}"
        elif code == 103:
            datapoints["firmware_n1"] = data[0]
            datapoints["firmware_v1"] = f"{data[1]:d}" + "." + f"{data[2]:d}"
            datapoints["firmware_n2"] = data[3]
            datapoints["firmware_v2"] = f"{data[4]:d}" + "." + f"{data[5]:d}"
        elif code == 105:
            if (data[0] == 0) or (data[0] == 1) or (data[0] == 2):
                # BMU Parameters table update
                # datapoints['pt_u'] = ''
                pass
            else:
                # ?
                pass
            datapoints["pt_v"] = f"{data[1]:d}" + "." + f"{data[2]:d}"
        elif code == 111:
            datapoints["dt_cal"] = self.get_value_from_dict(BMU_CALIBRATION, data[0], "Undefined")
        elif code == 118:
            status = self.get_value_from_dict(BMU_STATUS, data[0], "Undefined")
            datapoints["status"] = [status]
            if status != "Undefined":
                datapoints["env_min_t"] = data[1]
                datapoints["env_max_t"] = data[2]
                datapoints["soc"] = data[3]
                datapoints["soh"] = data[4]
                datapoints["bat_t"] = data[5]
                datapoints["bat_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 6), -1, 1)
                datapoints["c_max_v"] = self.convert_from_byte_uint16(data, 8)
                datapoints["c_min_v"] = self.convert_from_byte_uint16(data, 10)
                datapoints["bat_max_t"] = data[13]
                datapoints["bat_min_t"] = data[15]

        return datapoints

    def decode_bms_log_data(self, ts: datetime, code: int, data: bytearray) -> dict[str, Any]:
        datapoints: dict[str, Any] = {}

        if code == 0:
            datapoints["bootl"] = data[0]
            if data[1] == 0:
                datapoints["exec"] = "A"
            elif data[1] == 2:
                datapoints["exec"] = "B"
            else:
                datapoints["exec"] = data[1]
            datapoints["firmware_v"] = f"{data[3]:d}" + "." + f"{data[4]:d}"
        elif code == 1:
            datapoints["power_off"] = self.get_value_from_dict(BMS_POWER_OFF, data[1], default="NA")

            if data[2] == 0:
                datapoints["section"] = "A"
            elif data[2] == 1:
                datapoints["section"] = "B"
            else:
                datapoints["section"] = data[2]

            datapoints["firmware_v"] = f"{data[3]:d}" + "." + f"{data[4]:d}"
        elif code in [2, 3, 4, 5, 6, 7, 9, 10, 11, 13, 14, 16, 19, 20, 21]:
            warnings1 = int(data[1] * 0x100 + data[0])
            warnings2 = int(data[3] * 0x100 + data[2])
            warnings3 = int(data[5] * 0x100 + data[4])
            warnings_list = self.bitmask_to_strings(warnings1, BMS_WARNINGS) + self.bitmask_to_strings(warnings2, BMS_WARNINGS) + self.bitmask_to_strings(warnings3, BMS_WARNINGS3)
            datapoints["warnings"] = warnings_list

            errors = int(data[7] * 0x100 + data[6])
            errors_list = self.bitmask_to_strings(errors, BMS_ERRORS)
            datapoints["errors"] = errors_list

            status = int(data[8])
            if (status % 2) == 1:
                status_list = self.bitmask_to_strings(status, BMS_STATUS_OFF)
            else:
                status_list = self.bitmask_to_strings(status, BMS_STATUS_ON)
            datapoints["status"] = status_list

            if code == 9:
                datapoints["bat_idle"] = data[9]
                datapoints["target_soc"] = data[10]
            elif code == 20:
                datapoints["bmu_serial_v1"] = data[9]
                datapoints["bmu_serial_v2"] = data[10]
            else:
                datapoints["soc"] = data[9]
                datapoints["soh"] = data[10]
                datapoints["bat_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 11, "LE"), -1, 1)
                datapoints["out_v"] = self.calculate_value(self.convert_from_byte_uint16(data, 13, "LE"), -1, 1)
                datapoints["out_a"] = self.calculate_value(self.convert_from_byte_int16(data, 15, "LE"), -1, 1)

            if code == 21:
                datapoints["c_max_v_n"] = data[17]
                datapoints["c_min_v_n"] = data[18]
                datapoints["c_max_t_n"] = data[19]
                datapoints["c_min_t_n"] = data[20]
            else:
                datapoints["c_max_v"] = self.convert_from_byte_uint16(data, 17, "LE")
                datapoints["c_min_v"] = self.convert_from_byte_uint16(data, 19, "LE")
                datapoints["c_max_t"] = data[21]
                datapoints["c_min_t"] = data[22]
        elif code in [17, 18]:
            if code == 17:
                bc = []
                i = 0
                for j in range(20):
                    b = int(data[j])
                    for bit in range(8):
                        if b >> bit & 1:
                            bc.append(str(i))
                        i += 1
                datapoints["b_cells"] = bc

            c_min_v = self.convert_from_byte_uint16(data, 21, "LE")
            datapoints["c_min_v"] = c_min_v
        elif code in [101, 102]:
            if data[0] == 0:
                datapoints["area"] = "A"
            else:
                datapoints["area"] = "B"
            datapoints["firmware_p"] = f"{data[2]:d}" + "." + f"{data[1]:d}"
            datapoints["firmware_n"] = f"{data[4]:d}" + "." + f"{data[3]:d}"
        elif code == 105:
            x = self.convert_from_byte_uint16(data, 0, type="LE")
            y = self.convert_from_byte_uint16(data, 2, type="LE")
            #            datapoints['threshold']  = f"{x:d}" + "." + f"{y:d}"
            datapoints["pt_v"] = f"{x:d}" + "." + f"{y:d}"
        elif code == 106:
            datapoints["sn_change"] = 1
        elif code == 111:
            try:
                nt = datetime(year=data[0] + 2000, month=data[1], day=data[2], hour=data[3], minute=data[4], second=data[5])
                datapoints["nt"] = nt
            except Exception as e:
                _LOGGER.error(f"Failed to convert to datetime {data[0]} {data[1]} {data[2]} {data[3]} {data[4]} {data[5]} {e}")
            # datapoints['dt'] = (ts - nt).total_seconds()

        return datapoints

    def log_data_to_str(self, data: dict[str, Any]) -> str:
        strings = []
        for dp, v in data.items():
            dp_config = DATA_POINTS.get(dp)
            if dp_config is not None:
                s = f"{dp_config['label']}: "
                t = dp_config.get("type")
                if t in ["nlist", "slist"]:
                    if len(v) > 0:
                        if t == "slist":
                            s += ", ".join(v)
                        else:
                            s += ",".join(v)
                    else:
                        s += "-"
                elif t == "s":  # string
                    s = dp_config["label"].replace("{v}", f"{v}")
                else:  # 'n' numeric
                    s += f"{v}"
                    unit = dp_config.get("unit")
                    if unit:
                        s += f" {unit}"
                strings.append(s)
            else:
                _LOGGER.error(f"Datapoint {dp} not defined")
        return f"{'. '.join(strings)}."
