"""Simulated BYD Battery Box Modbus device for tests.

The fake replaces the ``ModbusConnection`` of modbus-connection (the library
behind the Modbus helper of Home Assistant) and answers with register layouts
that match what ``BydBoxClient`` decodes (HVM, 2 towers, 4 modules per tower;
other models with ``bat_type_id``, ``modules``, ``cells`` and ``temps``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from modbus_connection import IllegalDataAddressError, ModbusConnectionError, ModbusSerialParams

from custom_components.byd_battery_box.bydboxclient import BMS_SECOND_ROUND_REGISTER, RAW_PAGED, RAW_READY, RAW_SELECT, BydBoxClient

SERIAL = "P030T020Z2008123456"
TOWERS = 2
MODULES = 4
CELLS = 16


@dataclass
class _Response:
    registers: list[int]
    error: bool = False


def _u16(value: int) -> int:
    return value & 0xFFFF


def _u32_little(value: int) -> list[int]:
    return [value & 0xFFFF, (value >> 16) & 0xFFFF]


@dataclass
class FakeBydDevice:
    """State of the simulated battery."""

    serial: str = SERIAL
    online: bool = True
    towers: int = TOWERS
    modules: int = MODULES
    bat_type_id: int = 1  # HVM
    cells: int = CELLS  # per module (HVS: 32)
    temps: int = 8  # temperature sensors per module (HVS: 12)
    # cell voltages and temperatures of all modules (default: a pattern)
    cell_voltages: list[int] | None = None
    cell_temps: list[int] | None = None
    balancing: tuple[int, ...] = (0, 2)  # cells (0-based) being balanced
    # the BMU answers a second round with cells 129+ after "DEBUG" in 0x0100
    second_round_supported: bool = True
    inverter_id: int = 0
    bms_log_code: int = 0
    soc: int = 87
    cell_mv: int = 3300
    requests: list[tuple[str, int]] = field(default_factory=list)
    # recorded log history of the BMU: every selection of 0x05A0 answers with
    # the next page (5 x 65 registers), an empty page after the last one
    log_history: list[list[int]] | None = None
    _log_history_page: int = 0
    _pending_bms: int = 0
    _pending_log: int = 0

    # --- register maps -------------------------------------------------
    def info_regs(self) -> list[int]:
        raw = (self.serial + "_").ljust(20, "\x00").encode()
        regs = [(raw[i] << 8) | raw[i + 1] for i in range(0, 20, 2)]
        regs += [0, 0]  # 10-11
        regs += [(3 << 8) | 28, (3 << 8) | 29, (3 << 8) | 22]  # bmu A, bmu B, bms version
        regs += [0]  # working areas
        regs += [(self.towers << 4) | self.modules]
        regs += [0, 0, 0]  # application/lvs type, phase, pad
        return regs[:20]

    def ext_info_regs(self) -> list[int]:
        return [self.inverter_id << 8, self.bat_type_id << 8]

    def bmu_status_regs(self) -> list[int]:
        regs = [
            self.soc,
            int(self.cell_mv / 10) + 1,
            int(self.cell_mv / 10) - 1,
            99,
            _u16(-52),  # -5.2 A
            40500,  # 405.00 V
            24,
            19,
            27,
            0,
            792,
            0,
            0,
            0,  # errors
            (3 << 8) | 7,
            0,
            40400,  # output voltage
        ]
        regs += _u32_little(123456)  # charge 12345.6 kWh
        regs += _u32_little(110000)  # discharge
        return regs

    def all_cell_voltages(self) -> list[int]:
        if self.cell_voltages is not None:
            return self.cell_voltages
        return [self.cell_mv + ((i % 7) - 3) for i in range(self.modules * self.cells)]

    def bms_status_regs(self, bms_id: int) -> list[int]:
        regs = [0] * 260
        regs[1] = self.cell_mv + 10
        regs[2] = self.cell_mv - 10
        regs[3] = (5 << 8) | 17
        regs[4] = 25
        regs[5] = 20
        regs[6] = (3 << 8) | 9
        for cell in self.balancing:
            if cell < 128:
                regs[7 + cell // 16] |= 1 << (cell % 16)
        regs[15:17] = _u32_little(6000000 + bms_id)
        regs[17:19] = _u32_little(5400000)
        # serial number of the tower (ASCII)
        raw = (self.serial + "_").ljust(20, "\x00").encode()
        regs[34:44] = [(raw[i] << 8) | raw[i + 1] for i in range(0, 20, 2)]
        regs[21] = 4050
        regs[23] = 1560
        regs[24] = 4040
        regs[25] = 870
        regs[26] = 99
        regs[27] = _u16(-26)
        idx = list(range(49, 65)) + list(range(66, 130)) + list(range(131, 180))
        for i, v in enumerate(self.all_cell_voltages()[:128]):
            regs[idx[i]] = _u16(v)
        tidx = list(range(180, 195)) + list(range(196, 213))
        if self.cell_temps is None:
            for i in range(self.modules * self.temps // 2):
                regs[tidx[i]] = (21 << 8) | 22
        else:
            for i in range(0, len(self.cell_temps), 2):
                regs[tidx[i // 2]] = (_u16(self.cell_temps[i]) & 0xFF) << 8 | (_u16(self.cell_temps[i + 1]) & 0xFF)
        return regs

    def bms_second_round_regs(self) -> list[int]:
        """Two parts with the cells after 128 and their balancing flags."""
        regs = [0] * 130
        regs[0] = regs[65] = 64
        regs[1] = self.cell_mv + 10
        regs[2] = self.cell_mv - 10
        for cell in self.balancing:
            if cell >= 128:
                regs[7 + (cell - 128) // 16] |= 1 << ((cell - 128) % 16)
        idx = list(range(49, 65)) + list(range(66, 130))
        for i, v in enumerate(self.all_cell_voltages()[128:]):
            regs[idx[i]] = _u16(v)
        return regs

    def load_log_history(self, pages: list[list[int]]) -> None:
        """Answer the next selections of the BMU log with recorded pages."""
        self.log_history = pages
        self._log_history_page = 0

    def log_regs(self, unit_id: int) -> list[int]:
        """Return 5 blocks of 65 registers with two log entries (or the recorded history)."""
        if unit_id == 0 and self.log_history is not None:
            page = self._log_history_page - 1
            if page < len(self.log_history):
                return self.log_history[page]
            return ([64] + [0] * 64) * 5
        entries: list[list[int]] = []
        for n in range(2):
            code = 1 if unit_id == 0 else self.bms_log_code
            entry = [
                (code << 8) | 24,  # code, year 2024
                (5 << 8) | (10 + n),  # month, day
                (12 << 8) | 30,  # hour, minute
                (15 << 8) | 0,  # second, data0
            ] + [0] * 11
            entries.append(entry)
        flat = [r for e in entries for r in e]
        flat += [0] * (320 - len(flat))
        blocks = []
        for b in range(5):
            blocks += [64] + flat[b * 64 : (b + 1) * 64]
        return blocks

    # --- request handling ---------------------------------------------
    def read(self, address: int, count: int) -> _Response:
        self.requests.append(("read", address))
        if address == 0x0000 and count == 20:
            return _Response(self.info_regs())
        if address == 0x0000:
            return _Response(self.info_regs()[:count])
        if address == 0x0010:
            return _Response(self.ext_info_regs())
        if address == 0x0500:
            return _Response(self.bmu_status_regs())
        if address in (0x0551, 0x05A1):
            return _Response([0x8801])
        if address == 0x0558:
            part = self._bms_part
            self._bms_part = (self._bms_part + 1) % 4
            if self._bms_round == 2:
                regs = self.bms_second_round_regs() + self.bms_second_round_regs()
            else:
                regs = self.bms_status_regs(self._pending_bms)
            return _Response(regs[part * 65 : part * 65 + 65])
        if address == 0x05A8:
            part = self._log_part
            self._log_part = (self._log_part + 1) % 5
            regs = self.log_regs(self._pending_log)
            return _Response(regs[part * 65 : part * 65 + 65])
        return _Response([0] * count)

    def write(self, address: int, values: list[int]) -> _Response:
        self.requests.append(("write", address))
        if address == BMS_SECOND_ROUND_REGISTER:
            self._second_round = self.second_round_supported and values == [0x4445, 0x4255, 0x4700]
        elif address == 0x0550:
            self._pending_bms = values[0]
            self._bms_part = 0
            self._bms_round = 2 if self._second_round else 1
            self._second_round = False
        elif address == 0x05A0:
            self._pending_log = values[0]
            self._log_part = 0
            if values[0] == 0:
                self._log_history_page += 1
        return _Response([])

    _bms_part: int = 0
    _bms_round: int = 1
    _second_round: bool = False
    _log_part: int = 0


class ReplayBydDevice:
    """Battery that answers with a raw register dump (``BydBoxClient.get_raw_dump``).

    Each request returns the recorded response of the same request; requests
    that were not recorded fail like a Modbus error.
    """

    def __init__(self, dump: dict[str, Any]) -> None:
        """Initialize with a dump (see tests/fixtures/devices)."""
        self.registers: dict[str, list[int]] = dump["registers"]
        self.online = True
        self.requests: list[tuple[str, int]] = []
        self.missing: list[str] = []
        self._context: dict[int, str] = {}
        self._part: dict[int, int] = {}
        self._second_round = False

    def read(self, address: int, count: int) -> _Response:
        self.requests.append(("read", address))
        select = RAW_PAGED.get(address, RAW_READY.get(address))
        context = self._context.get(select, "") if select is not None else ""
        part = None
        if address in RAW_PAGED:
            part = self._part.get(select, 0)  # type: ignore[arg-type]
            self._part[select] = part + 1  # type: ignore[index]
        key = BydBoxClient.raw_key(address, count, context, part)
        if key in self.registers:
            return _Response(list(self.registers[key]))
        self.missing.append(key)
        return _Response([], error=True)

    def write(self, address: int, values: list[int]) -> _Response:
        self.requests.append(("write", address))
        if address == BMS_SECOND_ROUND_REGISTER:
            self._second_round = True
        elif address in RAW_SELECT:
            self._context[address] = BydBoxClient.raw_context(address, values, self._second_round)
            self._part[address] = 0
            self._second_round = False
        return _Response([])


DEVICE: FakeBydDevice = FakeBydDevice()
# additional simulated batteries by host
DEVICES: dict[str, FakeBydDevice | ReplayBydDevice] = {}
DEFAULT_HOST = "192.168.16.254"


def get_device(host: str) -> FakeBydDevice | ReplayBydDevice:
    """Return the simulated battery for a host (a battery in DEVICES first)."""
    if host == DEFAULT_HOST and host not in DEVICES:
        return DEVICE
    if host not in DEVICES:
        DEVICES[host] = FakeBydDevice(serial=f"P030T020Z20089{len(DEVICES):05d}")
    return DEVICES[host]


class FakeModbusUnit:
    """``ModbusUnit`` talking to a simulated battery instead of the network."""

    def __init__(self, connection: FakeModbusConnection, unit_id: int) -> None:
        self._connection = connection
        self.unit_id = unit_id
        self.timeout: float | None = None

    @property
    def device(self) -> FakeBydDevice | ReplayBydDevice:
        """Return the simulated battery of this unit."""
        return get_device(self._connection.host)

    @property
    def connected(self) -> bool:
        return self._connection.connected and self.device.online

    def require_timeout(self, seconds: float | None) -> None:
        self.timeout = seconds

    async def disconnect(self) -> None:
        await self._connection.disconnect()

    def _open(self) -> None:
        if not self.device.online:
            raise ModbusConnectionError(f"could not connect to {self._connection.host}")
        self._connection.open()

    async def read_holding_registers(self, address: int, count: int) -> list[int]:
        self._open()
        response = self.device.read(address, count)
        if response.error:
            raise IllegalDataAddressError(message=f"read_holding_registers({address}, {count})")
        return response.registers

    async def write_registers(self, address: int, values: list[int]) -> None:
        self._open()
        if self.device.write(address, values).error:
            raise IllegalDataAddressError(message=f"write_registers({address})")


class FakeModbusConnection:
    """``ModbusConnection`` of modbus-connection to a simulated battery, by host."""

    def __init__(self, params: ModbusSerialParams, **kwargs: Any) -> None:
        assert params.framer == "rtu"
        self.params = params
        # socket://host:port
        self.host = params.device.removeprefix("socket://").rsplit(":", 1)[0].strip("[]")
        self.connected = False
        self.connects = 0
        self.disconnects = 0
        self.closed = False
        CONNECTIONS.append(self)

    def open(self) -> None:
        if self.closed:
            raise ModbusConnectionError("connection is closed")
        if not self.connected:
            self.connects += 1
            self.connected = True

    def for_unit(self, unit_id: int) -> FakeModbusUnit:
        return FakeModbusUnit(self, unit_id)

    async def disconnect(self) -> None:
        if self.connected:
            self.disconnects += 1
        self.connected = False

    async def close(self) -> None:
        self.closed = True
        await self.disconnect()


# every connection opened in a test
CONNECTIONS: list[FakeModbusConnection] = []
