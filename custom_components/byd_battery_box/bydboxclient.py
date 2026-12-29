"""Modbus client for the BYD Battery Box (independent of Home Assistant)."""

from __future__ import annotations

import asyncio
import binascii
import csv
import json
import logging
import os
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from modbus_connection import ModbusUnit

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
from .extmodbusclient import BydBoxError, ExtModbusClient, ModbusRequestError

_LOGGER = logging.getLogger(__name__)


class BydBoxInitError(BydBoxError):
    """The static information of the battery could not be read."""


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
# cells in one answer of the BMS status (0x0558); HVS with 5 modules has 160
BMS_CELLS_PER_ROUND = 128
# "DEBUG" written to 0x0100 makes the next BMS status request answer with the
# cells after 128 (the sequence of BYD's own tool, also used by ioBroker.bydhvs)
BMS_SECOND_ROUND_REGISTER = 0x0100
# a 16-bit value the battery sends for "no value"
NO_VALUE_U16 = 0xFFFF
BMS_SECOND_ROUND_PAYLOAD = [0x4445, 0x4255, 0x4700]
# suffix of the raw dump context of the second round, e.g. "bms1r2/0558x65/0"
RAW_SECOND_ROUND = "r2"
# failed towers in a row that end a round of all towers
MAX_FAILED_TOWERS_IN_A_ROW = 2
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


def merge_cell_history(history: Any, current: list[dict[str, Any]], pick: Callable[[int, int], int]) -> list[dict[str, Any]]:
    """Return the per-cell max or min (``pick``) of a history and the current cell voltages.

    Cells missing in the current update (the second round of an HVS with 160
    cells failed) keep their history; a module whose history is no list of
    numbers starts again from the current values.
    """
    previous: dict[int, list[Any]] = {}
    for item in history if isinstance(history, list) else []:
        if isinstance(item, dict) and isinstance(item.get("m"), int) and isinstance(values := item.get("v"), list) and all(isinstance(value, (int, float)) for value in values):
            previous[item["m"]] = values
    result = []
    for module in current:
        old = previous.get(module["m"], [])
        values = list(module["v"])
        merged = [pick(value, old[i]) if i < len(old) else value for i, value in enumerate(values)]
        result.append({"m": module["m"], "v": merged + list(old[len(values) :])})
    return result


def _now() -> datetime:
    """Return the current local time as a timezone aware datetime."""
    return datetime.now().astimezone()


class BydBoxClient(ExtModbusClient):
    """Async Modbus client for the BYD Battery Box."""

    _min_response_delay = 0.2  # minimum delay in s after writing a register
    _retry_delay = 0.2

    def __init__(self, host: str, port: int, unit_id: int, timeout: float, log_path: str | None = None, unit: ModbusUnit | None = None) -> None:
        """Initialize the client, see ExtModbusClient for ``unit``."""
        super().__init__(host=host, port=port, unit_id=unit_id, timeout=timeout, unit=unit)

        # Per-instance state. These used to be class attributes, which made all
        # client instances (e.g. the config flow validation client and the running
        # client, or two battery boxes) share and overwrite the same dicts.
        self._bms_qty = 0
        # towers of the last update_all_bms_status_data() that were not read
        self.failed_bms_ids: list[int] = []
        self._modules = 0
        self._cells = 0  # number of cells per module
        self._temps = 0  # number of temp sensors per module
        self._temps_x = 0  # temperature sensors per module that are not cell temperatures
        self._bat_type = ""
        self._new_logs: dict[str, LogEntry] = {}
        self.data: dict[str, Any] = {}
        self.log: dict[str, LogEntry] = {}

        self.data["unit_id"] = unit_id

        if log_path is None:
            log_path = DEFAULT_LOG_PATH
        self._log_path = os.path.join(log_path, "")
        self._log_csv_path = os.path.join(self._log_path, LOG_CSV_FILE)
        self._log_json_path = os.path.join(self._log_path, LOG_JSON_FILE)

        # Initialize connection health monitor
        self.health_monitor = self.ConnectionHealthMonitor(self)

        # last response of every request, see get_raw_dump()
        self.raw_registers: dict[str, list[int]] = {}
        self._raw_context: dict[int, str] = {}
        self._raw_part: dict[int, int] = {}
        self._raw_second_round = False
        self._second_round_failed: set[int] = set()  # towers, warned once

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
        if address == BMS_SECOND_ROUND_REGISTER:
            self._raw_second_round = True
        elif address in RAW_SELECT and values:
            self._raw_context[address] = self.raw_context(address, values, self._raw_second_round)
            self._raw_part[address] = 0
            self._raw_second_round = False

    @staticmethod
    def raw_context(address: int, values: list[int], second_round: bool) -> str:
        """Return the context of a selection, e.g. ``bms1`` or ``bms1r2``."""
        context = f"{RAW_SELECT[address]}{values[0]}"
        return f"{context}{RAW_SECOND_ROUND}" if second_round and address == 0x0550 else context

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

        connection_health = "healthy" if health_status else "unhealthy"
        return {
            "connection_quality": round(self.health_monitor.connection_quality * 100, 1),
            # measured in seconds, the sensors report milliseconds
            "last_latency": round(self.health_monitor.last_latency * 1000, 1) if self.health_monitor.last_latency else None,
            "avg_latency": round(self.health_monitor.avg_latency * 1000, 1) if self.health_monitor.avg_latency else None,
            "consecutive_failures": self.health_monitor.consecutive_failures,
            "last_success": self.health_monitor.last_success.isoformat() if self.health_monitor.last_success else None,
            # unknown until the first measurement after a start or reload
            "connection_health": connection_health if self.health_monitor.measured else None,
        }

    class ConnectionHealthMonitor:
        """Monitors connection health metrics and quality."""

        def __init__(self, client: BydBoxClient, update_interval: int = 60) -> None:
            self.client = client
            self.last_latency: float | None = None
            self.avg_latency: float | None = None
            self.connection_quality = 1.0  # 0.0 to 1.0
            self.last_success: datetime | None = None
            self.consecutive_failures = 0
            self.measured = False  # a measurement was made, successful or not
            self.update_interval = update_interval

        async def measure_latency(self) -> float | None:
            start = time.perf_counter()
            try:
                # Quick, low-impact register read for measurement. A single
                # attempt: waiting out the pause of the battery would
                # report the pause as latency and delay the next update.
                result = await self.client.read_holding_registers(
                    address=0x0000,  # Basic info register - low impact
                    count=1,
                    retries=0,
                    wait_out_pause=False,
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
            except Exception as e:
                self.consecutive_failures += 1
                _LOGGER.debug("Latency measurement failed: %s", e)
            finally:
                self.measured = True

            return None

    async def init_data(self) -> bool:
        """Read the static information, raise BydBoxInitError when it cannot be read."""
        # decoding errors of the registers count as invalid answers of the battery
        try:
            result = await self.update_info_data()
        except Exception as err:
            raise BydBoxInitError(f"Error reading base info unit id: {self._unit_id}: {err}") from err
        if not result:
            raise BydBoxInitError(f"Error reading base info unit id: {self._unit_id}")

        try:
            result = await self.update_ext_info_data()
        except Exception as err:
            raise BydBoxInitError(f"Error reading ext info unit id: {self._unit_id}: {err}") from err
        if not result:
            raise BydBoxInitError(f"Error reading ext info unit id: {self._unit_id}")

        _LOGGER.debug("init done.")
        return True

    def update_log_from_file(self) -> bool:
        if not os.path.exists(self._log_path):
            try:
                os.makedirs(self._log_path, exist_ok=True)
                _LOGGER.warning("log did not exist, created new log folder: %s", self._log_path)
                return False
            except Exception:
                _LOGGER.error("Failed to create log folder %s", self._log_path)
                return False

        if os.path.isfile(self._log_json_path):
            try:
                with open(self._log_json_path) as openfile:
                    # Reading from json file
                    log = json.load(openfile)
            except Exception as e:
                _LOGGER.debug("Failed loading json log file %s", e)
                return False
            self.log = log
            self.data["log_entries"] = len(self.log)
            self.data["log"] = self.get_log_list(20)
            self._update_balancing_cells_totals()
            self.save_log_csv_file()
            _LOGGER.debug("log entries loaded: %s", len(log))

            return True

        return False

    async def update_all_bms_status_data(self, bms_ids: list[int] | None = None) -> bool:
        """Read the status data of the towers (all, or ``bms_ids``).

        A tower that does not answer or answers with broken data does not stop
        the others; ``failed_bms_ids`` lists it for a retry. Two failed towers
        in a row (BMU overloaded, each costs about 11 s) and a lost connection
        (after all retries) end the round; the remaining towers are listed too.
        Returns True when every tower was read.
        """
        ids = list(range(1, self._bms_qty + 1)) if bms_ids is None else bms_ids
        failed: list[int] = []
        in_a_row = 0
        for index, bms_id in enumerate(ids):
            if in_a_row == MAX_FAILED_TOWERS_IN_A_ROW:
                _LOGGER.debug("BMS %s and following not requested: %s towers in a row failed", bms_id, in_a_row)
                failed += ids[index:]
                break
            await asyncio.sleep(0.2)
            try:
                result = await self.update_bms_status_data(bms_id)
                if result is None:
                    # no response (BMU busy): request the tower once more
                    await asyncio.sleep(1)
                    result = await self.update_bms_status_data(bms_id)
            except BydBoxError as err:
                # reported by the coordinator if it repeats
                _LOGGER.debug("Reading BMS %s status data failed: %s", bms_id, err)
                failed += ids[index:]
                break
            except Exception:
                _LOGGER.error("Error reading BMS status data %s", bms_id, exc_info=True)
                result = False
            if result:
                in_a_row = 0
            else:
                _LOGGER.debug("Failed updating BMS %s status data", bms_id)
                failed.append(bms_id)
                in_a_row += 1
        self.failed_bms_ids = failed
        return not failed

    async def update_all_log_data(self) -> bool:
        result = False
        self._new_logs = {}
        for device_id in range(self._bms_qty + 1):
            if device_id > 0:
                await asyncio.sleep(0.2)
            try:
                result = await self.update_log_data(device_id)
            except Exception:
                _LOGGER.error("Unknown error reading log %s data", self._get_device_name(device_id), exc_info=True)
            if not result:
                _LOGGER.debug("Failed update log %s data", self._get_device_name(device_id))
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
            _LOGGER.error("Unknown error calculation balancing totals %s", e, exc_info=True)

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
            _LOGGER.error("unknown inverter. model: %s inverter id: %s", model, id)
        return inverter

    async def update_info_data(self) -> bool:
        """Read the static information of the BMU (serial, firmware, configuration)."""
        regs = await self.get_registers(address=0x0000, count=20)
        if regs is None:
            return False

        bmuSerial = self.regs_string(regs[0:10])[:-1]
        # 10-12 ?
        _LOGGER.debug("bmu reg 10-12: %s", regs[10:12])
        bmu_v_A_1, bmu_v_A_2 = self.convert_from_registers_int8(regs[12:13])
        bmu_v_B_1, bmu_v_B_2 = self.convert_from_registers_int8(regs[13:14])
        bms_v1, bms_v2 = self.convert_from_registers_int8(regs[14:15])
        bmu_area, bms_area = self.convert_from_registers_int8(regs[15:16])
        towers, modules = self.convert_from_registers_int4(regs[16:17])
        application_id, lvs_type_id = self.convert_from_registers_int8(regs[17:18])
        phase_id = self.convert_from_registers_int8(regs[18:19])[0]
        # 19-21 ?
        _LOGGER.debug("bmu reg 19-21: %s", regs[19:21])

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
            _LOGGER.error("Battery type HV/LV could not be determined. SN starts with: %s ", bmuSerial[:4])

        bmu_v_A = f"{bmu_v_A_1}.{bmu_v_A_2}"
        bmu_v_B = f"{bmu_v_B_1}.{bmu_v_B_2}"
        bms_v = f"{bms_v1}.{bms_v2}"

        if bmu_area == 0:
            bmu_v = bmu_v_A
        else:
            bmu_v = bmu_v_B

        self.data["serial"] = bmuSerial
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
                _LOGGER.error("Unknown HV battery type %s", bat_type_id)
        elif self._bat_type == "LV":
            if bat_type_id == 0:
                model = "LVL"  # Assumption
            elif bat_type_id == 2:
                model = "LVS"
            else:
                # LVS Lite, LV Flex, LV Flex Lite
                _LOGGER.error("Unknown LV battery type %s", bat_type_id)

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
        regs = await self.get_registers(address=0x0500, count=21)  # 1280
        if regs is None:
            _LOGGER.warning("update_bmu_status_data regs is None")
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
            _LOGGER.debug("bmu status reg 9-12: %s [0, 792, 0, 0]", regs[9:13])
        errors = self.regs_uint16(regs[13:14])
        param_t_v1, param_t_v2 = self.convert_from_registers_int8(regs[14:15])
        output_voltage = round(self.regs_uint16(regs[16:17]) * 0.01, 2)
        # LVL BMUs count the lifetime energy in Wh, the other models in 0.1 kWh
        lfte_scale = 0.001 if self.data.get("model") == "LVL" else 0.1
        charge_lfte = self.regs_uint32_le(regs[17:19]) * lfte_scale
        discharge_lfte = self.regs_uint32_le(regs[19:21]) * lfte_scale

        param_t_v = f"{param_t_v1}.{param_t_v2}"
        efficiency = round((discharge_lfte / charge_lfte) * 100.0, 1)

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

        await self.write_registers(address=0x0550, payload=[bms_id, 0x8100])

        response_reg = await self._wait_for_response(address=0x0551)
        if not response_reg:
            return None

        regs = []
        for i in range(4):
            new_regs = await self.get_registers(address=0x0558, count=65)
            if new_regs is None:
                _LOGGER.debug("Failed reading BMS %s status part %s", bms_id, i)
                return False
            else:
                regs += new_regs

        if len(regs) != 260:
            _LOGGER.error("unexpected number of BMS %s status regs: %s", bms_id, len(regs))
            return False

        # skip 1st register with length
        max_voltage = round(self.regs_int16(regs[1:2]) * 0.001, 3)
        if max_voltage > 5:
            _LOGGER.warning("BMS %s unexpected max voltage %s", bms_id, max_voltage)
            return False
        _ = round(self.regs_int16(regs[2:3]) * 0.001, 3)  # min_voltage - parsed for register completeness
        max_voltage_cell_module, min_voltage_cell_module = self.convert_from_registers_int8(regs[3:4])
        max_temp = self.regs_int16(regs[4:5])
        min_temp = self.regs_int16(regs[5:6])
        max_temp_cell_module, min_temp_cell_module = self.convert_from_registers_int8(regs[6:7])

        charge_lfte = self.regs_uint32_le(regs[15:17]) * 0.001
        discharge_lfte = self.regs_uint32_le(regs[17:19]) * 0.001
        # 20 ?
        reg20 = self.regs_uint16(regs[20:21])
        reg20a, reg20b = self.convert_from_registers_int8(regs[3:4])
        _LOGGER.debug("bms %s reg 20: uint16 %s int8 a %s b %s", bms_id, reg20, reg20a, reg20b)

        bat_voltage = round(self.regs_int16(regs[21:22]) * 0.1, 2)
        # 22 ?
        if regs[22] != 0:
            _LOGGER.debug("bms %s reg 22: %s 0", bms_id, regs[22])
        # 23 ? Switch State ?
        if regs[23] != 1560:
            _LOGGER.debug("bms %s reg 23: %s 1560", bms_id, regs[23])

        output_voltage = round(self.regs_int16(regs[24:25]) * 0.1, 2)
        soc = round(self.regs_int16(regs[25:26]) * 0.1, 2)
        soh = self.regs_int16(regs[26:27])
        current = round(self.regs_int16(regs[27:28]) * 0.1, 2)
        warnings1 = self.regs_uint16(regs[28:29])
        warnings2 = self.regs_uint16(regs[29:30])
        warnings3 = self.regs_uint16(regs[30:31])
        # 31-33 ?, 34-43 serial number of the tower (never logged), 44-47 ?
        if regs[31:34] != [6659, 7683, 256]:
            _LOGGER.debug("bms %s reg 31-33: %s [6659, 7683, 256]", bms_id, regs[31:34])
        if regs[44:48] != [30840, 30840, 270, 270]:
            _LOGGER.debug("bms %s reg 44-48: %s [30840, 30840, 270, 270]", bms_id, regs[44:48])

        errors = self.regs_uint16(regs[48:49])
        all_cell_voltages = []
        cell_voltages: list[dict[str, Any]] = []

        # The cells of all modules follow each other (16 per module for HVM,
        # 32 for HVS); one answer holds the first 128 cells and their
        # balancing flags (one bit per cell, LSB first, regs 7-14).
        cell_count = self._modules * self._cells
        regs_voltages = regs[49:65] + regs[66:130] + regs[131:180]
        all_voltages = [self.regs_int16([reg]) for reg in regs_voltages[: min(cell_count, BMS_CELLS_PER_ROUND)]]
        balancing_flags = [regs[7 + i // 16] >> (i % 16) & 1 for i in range(len(all_voltages))]
        if cell_count > BMS_CELLS_PER_ROUND:
            second_round = await self._read_bms_second_round(bms_id, cell_count - BMS_CELLS_PER_ROUND, all_voltages)
            if second_round is not None:
                all_voltages += second_round[0]
                balancing_flags += second_round[1]

        cell_balancing = []
        for m in range(self._modules):
            cell_balancing.append({"m": m + 1, "b": balancing_flags[m * self._cells : (m + 1) * self._cells]})
        balancing_cells = sum(balancing_flags)

        regs_temps = regs[180:195] + regs[196:213]

        all_cell_temps = []
        cell_temps = []  # list of dict

        temp_parts = 0
        if self._temps > 0:
            # two sensors per register
            temp_parts = (self._temps + self._temps_x + 1) // 2

        for m in range(self._modules):
            values = all_voltages[m * self._cells : (m + 1) * self._cells]
            all_cell_voltages += values
            cell_voltages.append({"m": m + 1, "v": values})
            values = []
            # the sensors of all modules follow each other, two per register
            for i in range(temp_parts):
                values += self.convert_from_registers_int8(regs_temps[i + m * temp_parts : i + m * temp_parts + 1])
            # drop the unused half of the last register when the count is odd
            values = values[: self._temps + self._temps_x]
            other_temps = values[self._temps :]
            values = values[: self._temps]
            all_cell_temps += values
            if other_temps:
                cell_temps.append({"m": m + 1, "t": values, "x": other_temps})
            else:
                cell_temps.append({"m": m + 1, "t": values})

        efficiency = round((discharge_lfte / charge_lfte) * 100.0, 1)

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
        self.data[max_hist_key] = merge_cell_history(self.data.get(max_hist_key), cell_voltages, max)
        self.data[min_hist_key] = merge_cell_history(self.data.get(min_hist_key), cell_voltages, min)

        # Update history of per-cell min/max voltages (based on current cell_voltages in mV)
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

        self.data[max_hist_key_cells] = merge_cell_history(self.data.get(max_hist_key_cells), cell_voltages, max)
        self.data[min_hist_key_cells] = merge_cell_history(self.data.get(min_hist_key_cells), cell_voltages, min)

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

    async def _read_bms_second_round(self, bms_id: int, count: int, first_round: list[int]) -> tuple[list[int], list[int]] | None:
        """Read the voltages and balancing flags of the cells after 128.

        Return None when the BMU does not answer the second round; the update
        then shows the cells of the first round, the others stay empty.
        """
        failure = None
        regs: list[int] = []
        try:
            await self.write_registers(address=BMS_SECOND_ROUND_REGISTER, payload=BMS_SECOND_ROUND_PAYLOAD)
            await self.write_registers(address=0x0550, payload=[bms_id, 0x8100])
            if await self._wait_for_response(address=0x0551):
                for _ in range(2):
                    part = await self.get_registers(address=0x0558, count=65)
                    if part is None or len(part) != 65:
                        failure = "incomplete answer"
                        break
                    regs += part
            else:
                failure = "no answer"
        except ModbusRequestError as err:
            failure = str(err)
        voltages: list[int] = []
        if failure is None:
            voltages = [self.regs_int16([reg]) for reg in (regs[49:65] + regs[66:130])[:count]]
            if any(not 0 < voltage <= 5000 for voltage in voltages):
                failure = f"implausible cell voltages {voltages}"
            elif len(set(voltages)) >= 3 and voltages == first_round[: len(voltages)]:
                # a BMU that ignores the switch answers with the first round
                failure = "the answer repeats the first round"
        if failure is not None:
            if bms_id in self._second_round_failed:
                _LOGGER.debug("BMS %s: reading cells %s+ failed: %s", bms_id, BMS_CELLS_PER_ROUND + 1, failure)
            else:
                self._second_round_failed.add(bms_id)
                _LOGGER.warning(
                    "BMS %s: cells %s-%s could not be read (%s), only the first %s cells are shown",
                    bms_id,
                    BMS_CELLS_PER_ROUND + 1,
                    BMS_CELLS_PER_ROUND + count,
                    failure,
                    BMS_CELLS_PER_ROUND,
                )
            return None
        self._second_round_failed.discard(bms_id)
        flags = [regs[7 + i // 16] >> (i % 16) & 1 for i in range(count)]
        return voltages, flags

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
                _LOGGER.warning("...updating %s log %s entries.", self._get_device_name(unit_id), entries)
        if log_depth > 1:
            _LOGGER.warning("Finished updating %s log; found %s log entries.", self._get_device_name(unit_id), entries)
        return True

    async def _wait_for_response(self, address: int, ready_response: int = 0x8801) -> bool:
        response_reg = 0
        timeout = 5
        dt: float = 0
        await asyncio.sleep(self._min_response_delay)
        while response_reg != ready_response and dt < timeout:  # wait for the response
            await asyncio.sleep(self._retry_delay)
            dt += self._retry_delay
            try:
                data = await self.read_holding_registers(address=address, count=1)
                if data:
                    response_reg = data[0]
                else:
                    _LOGGER.debug("error while waiting for response %s %s", address, data)
            except Exception:
                _LOGGER.debug("error while waiting for response %s", address, exc_info=True)
        if response_reg == ready_response:
            return True
        elif dt < timeout:
            # reported by the coordinator if it repeats
            _LOGGER.debug("unexpected wait response %s", response_reg)
            return False
        else:
            # the BMU is busy now and then; reported by the coordinator if it repeats
            _LOGGER.debug("wait for response timeout. %s", address)
            return False

    async def _read_log_data_unit(self, unit_id: int, update_last: bool = True) -> int | None:
        """Read 20 log entries of one unit, return the number of entries or None on errors."""
        try:
            await self.write_registers(address=0x05A0, payload=[unit_id, 0x8100])
        except Exception:
            _LOGGER.error("read %s log data error when requesting data", self._get_device_name(unit_id), exc_info=True)
            return None

        response_reg = await self._wait_for_response(address=0x05A1)
        if not response_reg:
            return None

        regs = []
        for i in range(5):
            new_regs = await self.get_registers(address=0x05A8, count=65)
            if new_regs is None:
                _LOGGER.debug("Failed reading %s log part: %s", self._get_device_name(unit_id), i)
                return None
            else:
                regs += new_regs[1:]  # skip first byte

        if len(regs) == 0 or len(regs) != 320:
            _LOGGER.error("Unexpected number of %s  log regs: %s", self._get_device_name(unit_id), len(regs))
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
                _LOGGER.debug("Reached end: %s %s-%s-%s %s:%s:%s code: %s", i, year, month, day, hour, minute, second, code)
                break
            if year in [255]:
                _LOGGER.error("Invalid year in log entry: %s %s-%s-%s %s:%s:%s code: %s", i, year, month, day, hour, minute, second, code)
                break

            if month in [0, 13]:
                _LOGGER.warning("Invalid month in log entry: %s %s-%s-%s %s:%s:%s code: %s", i, year, month, day, hour, minute, second, code)
                month = 1
            if day == 0:
                _LOGGER.warning("Invalid day in log entry: %s %s-%s-%s %s:%s:%s code: %s", i, year, month, day, hour, minute, second, code)
                day = 1

            try:
                year += 2000
                ts = datetime(year=year, month=month, day=day, hour=hour, minute=minute, second=second)
            except Exception as e:
                _LOGGER.error("Failed to derive log timestamp entry: %s %s-%s-%s %s:%s:%s code: %s exception: %s", i, year, month, day, hour, minute, second, code, e)
                break

            k = f"{ts.strftime('%Y%m%d %H:%M:%S')}-{code}-{unit_id}"
            entries += 1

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
            _LOGGER.info("Log retention: removed %s entries older than %s days", removed_count, retention_days)

        # Replace the stored log with the filtered entries
        self.log = dict(sorted(filtered_logs.items()))

        # Save filtered logs to files (preserving exact existing format)
        self.save_log_csv_file()
        self.save_log_json_file()

        _LOGGER.debug("Saved %s new log entries. Total after retention: %s", len(self._new_logs), len(self.log))
        return True

    def save_log_json_file(self) -> None:
        with open(self._log_json_path, "w") as outfile:
            json.dump(self.log, outfile, indent=1, sort_keys=False, default=str)

    def save_log_csv_file(self) -> None:
        with open(self._log_csv_path, "w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["ts", "unit", "code", "description", "detail", "data"])

            for _k, entry in self.log.items():
                unit_id, unit_name, ts, code, data = self.split_log_entry(entry)
                code_desc, decoded = self.decode_log_data(unit_id, ts, code, data)
                detail = decoded["desc"]
                log_list = [ts.strftime("%Y%m%d %H:%M:%S"), unit_name, code, code_desc, detail, binascii.hexlify(data).decode("ascii")]
                writer.writerow(log_list)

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
            # 0xFFFF: no value (LVL fills the entry with it)
            if c_min_v != NO_VALUE_U16:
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
            datapoints["pt_v"] = f"{x:d}" + "." + f"{y:d}"
        elif code == 106:
            datapoints["sn_change"] = 1
        elif code == 111:
            try:
                nt = datetime(year=data[0] + 2000, month=data[1], day=data[2], hour=data[3], minute=data[4], second=data[5])
                datapoints["nt"] = nt
            except Exception as e:
                _LOGGER.error("Failed to convert to datetime %s %s %s %s %s %s %s", data[0], data[1], data[2], data[3], data[4], data[5], e)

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
                _LOGGER.error("Datapoint %s not defined", dp)
        return f"{'. '.join(strings)}."
