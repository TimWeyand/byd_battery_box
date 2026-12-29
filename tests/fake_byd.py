"""Simulated BYD Battery Box Modbus device for tests.

The fake replaces pymodbus' ``AsyncModbusTcpClient`` network methods and
answers with register layouts that match what ``BydBoxClient`` decodes
(HVM, 2 towers, 4 modules per tower).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException

from custom_components.byd_battery_box.bydboxclient import RAW_PAGED, RAW_READY, RAW_SELECT, BydBoxClient

SERIAL = "P030T020Z2008123456"
TOWERS = 2
MODULES = 4
CELLS = 16


@dataclass
class _Response:
    registers: list[int]
    error: bool = False

    def isError(self) -> bool:  # noqa: N802 - pymodbus API
        return self.error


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
    inverter_id: int = 0
    bms_log_code: int = 0
    soc: int = 87
    cell_mv: int = 3300
    requests: list[tuple[str, int]] = field(default_factory=list)
    # like the real BMU: a second connection is refused until the first one is closed
    single_connection: bool = False
    connection: FakeModbusTcpClient | None = None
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

    def bms_status_regs(self, bms_id: int) -> list[int]:
        regs = [0] * 260
        regs[1] = self.cell_mv + 10
        regs[2] = self.cell_mv - 10
        regs[3] = (5 << 8) | 17
        regs[4] = 25
        regs[5] = 20
        regs[6] = (3 << 8) | 9
        for m in range(MODULES):
            regs[7 + m] = 0b101 if m == 0 else 0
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
        voltages = [self.cell_mv + ((i % 7) - 3) for i in range(MODULES * CELLS)]
        idx = list(range(49, 65)) + list(range(66, 130)) + list(range(131, 180))
        for i, v in enumerate(voltages):
            regs[idx[i]] = v
        tidx = list(range(180, 195)) + list(range(196, 213))
        for i in range(MODULES * 4):
            regs[tidx[i]] = (21 << 8) | 22
        return regs

    def log_regs(self, unit_id: int) -> list[int]:
        """Return 5 blocks of 65 registers with two log entries."""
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
        if address == 0x0550:
            self._pending_bms = values[0]
            self._bms_part = 0
        elif address == 0x05A0:
            self._pending_log = values[0]
            self._log_part = 0
        return _Response([])

    _bms_part: int = 0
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
        self.single_connection = False
        self.connection: FakeModbusTcpClient | None = None
        self._context: dict[int, str] = {}
        self._part: dict[int, int] = {}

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
        if address in RAW_SELECT:
            self._context[address] = f"{RAW_SELECT[address]}{values[0]}"
            self._part[address] = 0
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


class FakeModbusTcpClient(AsyncModbusTcpClient):
    """AsyncModbusTcpClient talking to ``DEVICE`` instead of the network."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._fake_connected = False
        self._host = kwargs.get("host", args[0] if args else DEFAULT_HOST)

    @property
    def device(self) -> FakeBydDevice | ReplayBydDevice:
        """Return the simulated battery of this client."""
        return get_device(self._host)

    async def connect(self) -> bool:  # type: ignore[override, unused-ignore]
        device = self.device
        if device.single_connection and device.connection not in (None, self):
            return False
        self._fake_connected = device.online
        if self._fake_connected:
            device.connection = self
        return self._fake_connected

    @property
    def connected(self) -> bool:  # type: ignore[override, unused-ignore]
        return self._fake_connected and self.device.online

    def close(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override, unused-ignore]
        self._fake_connected = False
        if self.device.connection is self:
            self.device.connection = None

    async def read_holding_registers(self, address: int, *, count: int = 1, **kwargs: Any) -> _Response:  # type: ignore[override]
        if not self.connected:
            raise ConnectionException(f"Not connected[{self!s}]")  # text of pymodbus
        return self.device.read(address, count)

    async def write_registers(self, address: int, values: list[int], **kwargs: Any) -> _Response:  # type: ignore[override]
        if not self.connected:
            raise ConnectionException(f"Not connected[{self!s}]")  # text of pymodbus
        return self.device.write(address, values)
