"""Extended async Modbus TCP client (independent of Home Assistant)."""

from __future__ import annotations

import asyncio
import errno
import logging
import struct
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from functools import partial
from typing import Any, Literal, Protocol, cast

# Only these public names: the PDU classes and helpers of pymodbus were moved
# and renamed several times between 3.11 and 3.17.
from pymodbus import FramerType
from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException, ModbusIOException

_LOGGER = logging.getLogger(__name__)

# seconds to wait for a connection: the BYD battery accepts no connection
# while it pauses (about 10 s), a shorter timeout makes pymodbus log warnings
CONNECT_TIMEOUT = 15
# after a pause of the battery: a new connection attempt every RECONNECT_ATTEMPT
# seconds for up to RECONNECT_WINDOW seconds. An attempt that waits longer only
# waits for the TCP retransmission of a lost connection request, and a pymodbus
# connect timeout logs a warning; a cancelled attempt is not logged.
RECONNECT_ATTEMPT = 2
RECONNECT_WINDOW = 30

DataType = AsyncModbusTcpClient.DATATYPE

# True while a client of this module uses pymodbus, also in the callbacks of its connection
_own_client: ContextVar[bool] = ContextVar("byd_own_client", default=False)


def _redact_pymodbus(record: logging.LogRecord) -> bool:
    """Remove the address and the serial numbers from warnings and errors of pymodbus.

    The warning about a failed connection attempt ("Repeating...." the second
    time) contains the address; the owner of the client reports the failure.
    Errors end with the last frames as hex numbers. Messages for other users
    of pymodbus are not changed.
    """
    if not _own_client.get():
        return True
    text = record.getMessage()
    if record.levelno == logging.WARNING and text.startswith(("Failed to connect", "Repeating")):
        if isinstance(exc := sys.exception(), OSError):
            # not its text, asyncio puts the address into it
            _LOGGER.debug("Connection attempt failed: %s (%s)", type(exc).__name__, errno.errorcode.get(exc.errno or 0, exc.errno))
        return False
    record.msg = text.partition("\n>>>>>")[0]
    return True


logging.getLogger("pymodbus.logging").addFilter(_redact_pymodbus)


class ModbusResponse(Protocol):
    """The part of a pymodbus response that is used here."""

    @property
    def registers(self) -> Sequence[int]:
        """Return the registers of a read response."""

    def isError(self) -> bool:  # noqa: N802 - pymodbus API
        """Return True for a Modbus error response."""


class ExtModbusClient:
    """Async Modbus TCP client with retries and conversion helpers."""

    def __init__(self, host: str, port: int, unit_id: int, timeout: float, framer: str, connect_timeout: float = CONNECT_TIMEOUT) -> None:
        """Initialize the client.

        ``timeout`` limits a request, ``connect_timeout`` the connection setup.
        Pymodbus uses one timeout for both and logs an error when it expires,
        so it gets the long one and requests are limited here (see _execute).
        retries=0: a request without answer is retried by read_holding_registers
        on a new connection instead of being resent into the silent one.
        """
        self.busy = False
        self._unit_id = unit_id
        self._timeout = timeout
        self._create_client = partial(AsyncModbusTcpClient, host=host, port=port, framer=FramerType(framer), timeout=connect_timeout, retries=0)
        self._client = self._create_client()
        self._closed = False
        # the connection attempt in progress
        self._attempt: asyncio.Timeout | None = None
        _LOGGER.debug("client timeout %s, connect timeout %s", timeout, connect_timeout)

    async def _execute[T](self, request: Callable[[], Awaitable[T]]) -> T:
        """Run a request that the battery has to answer within ``timeout``.

        Pymodbus up to 3.13 turns the cancellation into ModbusIOException
        (without logging), newer versions pass it on (TimeoutError here).
        """
        token = _own_client.set(True)
        try:
            async with asyncio.timeout(self._timeout):
                return await request()
        except ConnectionException:
            # the text of pymodbus contains the host, which must not be logged
            raise ConnectionException("Not connected") from None  # type: ignore[no-untyped-call, unused-ignore]
        except ModbusIOException:
            # not a missing answer: the caller itself is being cancelled
            if (task := asyncio.current_task()) is not None and task.cancelling():
                raise asyncio.CancelledError from None
            raise
        finally:
            _own_client.reset(token)

    def close(self) -> None:
        """Disconnect and stay disconnected until the owner calls connect().

        Operations still in progress end with ConnectionError instead of
        reconnecting: the battery accepts only one connection, which now
        belongs to somebody else.
        """
        self._closed = True
        self._client.close()
        if self._attempt is not None and not self._attempt.expired():
            # pymodbus does not stop a connection attempt in close()
            self._attempt.reschedule(0)

    def _raise_if_closed(self) -> None:
        if self._closed:
            raise ConnectionError("The connection has been closed")

    async def connect(self, retries: int = 3) -> bool:
        """Connect client (also after close()), see _open for the attempts."""
        self._closed = False
        if not await self._open(retries):
            raise Exception(f"Failed to connect, unit id: {self._unit_id} retries: {retries}")
        return True

    async def _open(self, retries: int = 3) -> bool:
        """Open a new connection with short attempts.

        The BYD battery regularly (about every 100 s) does not answer for
        about 10-20 s, not even a connection request (see _reconnect); this
        also happens at setup. An attempt is cancelled after RECONNECT_ATTEMPT
        seconds (silently: a pymodbus timeout logs a warning) and repeated
        until RECONNECT_WINDOW has passed. A refused or failed connection is
        not a pause, so it is tried ``retries`` times at most, one attempt
        every RECONNECT_ATTEMPT seconds.

        Every attempt uses a new pymodbus client: since 3.17 a request first
        waits for the late answer of a cancelled one, even when that was sent
        on the previous connection.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RECONNECT_WINDOW
        attempts = 0
        failures = 0
        while True:
            self._raise_if_closed()
            attempts += 1
            started = loop.time()
            self._client.close()
            self._client = self._create_client()
            token = _own_client.set(True)
            try:
                async with asyncio.timeout(RECONNECT_ATTEMPT) as self._attempt:
                    if await self._client.connect() and not self._closed:
                        _LOGGER.debug("Connected after %s attempts", attempts)
                        return True
                failures += 1
            except TimeoutError:
                pass
            finally:
                self._attempt = None
                _own_client.reset(token)
            if failures >= retries or loop.time() >= deadline:
                _LOGGER.debug("Connection failed after %s attempts (%s refused or failed, the others not answered)", attempts, failures)
                return False
            await asyncio.sleep(max(0.2, started + RECONNECT_ATTEMPT - loop.time()))

    async def _check_and_reconnect(self) -> bool:
        self._raise_if_closed()
        if not self._client.connected:
            # logged at debug level: the coordinator reports unavailability once
            _LOGGER.debug("Modbus client is not connected, reconnecting...")
            return await self.connect()
        return self._client.connected

    async def _reconnect(self) -> None:
        """Open a new connection after a request was not answered.

        The BYD battery regularly (about every 100 s) does not answer for
        about 10-20 s, not even a connection request, and then resets the
        connection. Short connection attempts are repeated until the battery
        accepts one again (RECONNECT_WINDOW), without log entries above debug.
        """
        _LOGGER.debug("No response, reconnecting")
        await self._open()

    @property
    def connected(self) -> bool:
        """Return True if the Modbus connection is established."""
        return not self._closed and self._client.connected

    async def read_holding_registers(self, unit_id: int, address: int, count: int, retries: int = 3) -> ModbusResponse | None:
        """Read holding registers, raise ConnectionError after close()."""
        await self._check_and_reconnect()

        data: ModbusResponse | None = None
        for attempt in range(retries + 1):
            try:
                data = await self._execute(lambda: self._client.read_holding_registers(address=address, count=count, device_id=unit_id))
            except (ModbusIOException, ConnectionException, TimeoutError) as e:
                _LOGGER.debug(
                    "error reading registers attempt %s/%s: %s connected: %s address: %s count: %s unit id: %s %s",
                    attempt + 1,
                    retries + 1,
                    type(e).__name__,
                    self._client.connected,
                    address,
                    count,
                    self._unit_id,
                    e,
                )
                if attempt < retries:
                    await asyncio.sleep(0.2)
                    if isinstance(e, (ModbusIOException, TimeoutError)):
                        await self._reconnect()
                    else:
                        await self._check_and_reconnect()
                    continue
                return None
            except Exception as e:
                _LOGGER.error(
                    "error reading registers. unknown error. connected %s address: %s count: %s unit id: %s type %s error %s",
                    self._client.connected,
                    address,
                    count,
                    self._unit_id,
                    type(e),
                    e,
                )
                return None

            if data is not None and not data.isError():
                break
            _LOGGER.debug("Error response reading register retries: %s/%s address: %s %s", attempt, retries, address, data)
            await asyncio.sleep(0.2)

        if data is None or data.isError():
            _LOGGER.debug(
                "error reading registers. retries exhausted. connected %s register: %s count: %s unit id: %s retries %s error: %s",
                self._client.connected,
                address,
                count,
                self._unit_id,
                retries,
                data,
            )
            return None

        self._record_read(address, count, list(data.registers))
        return data

    def _record_read(self, address: int, count: int, registers: list[int]) -> None:
        """Handle the registers of a successful read (hook for subclasses)."""

    def _record_write(self, address: int, values: list[int]) -> None:
        """Handle a successful write (hook for subclasses)."""

    async def get_registers(self, address: int, count: int) -> list[int] | None:
        """Read registers of the configured unit, None on errors."""
        data = await self.read_holding_registers(unit_id=self._unit_id, address=address, count=count)

        if data is not None and len(data.registers) > 0:
            return list(data.registers)

        # some error happened return None
        if data is not None and len(data.registers) == 0:
            _LOGGER.debug("registers are empty address: %s count: %s unit id: %s", address, count, self._unit_id)

        return None

    async def write_registers(self, unit_id: int, address: int, payload: list[int]) -> ModbusResponse:
        """Write registers."""
        await self._check_and_reconnect()

        try:
            result = await self._execute(lambda: self._client.write_registers(address=address, values=payload, device_id=unit_id))
        except (ModbusIOException, TimeoutError) as e:
            raise Exception(f"write_registers: IO error {self._client.connected} {getattr(e, 'fcode', None)} {e}") from e
        except ConnectionException as e:
            raise Exception(f"write_registers: no connection {self._client.connected} {e} ") from e
        except Exception as e:
            raise Exception(f"write_registers: unknown error {self._client.connected} {type(e)} {e} ") from e

        if result.isError():
            raise Exception(f"write_registers: data error {self._client.connected} {type(result)} {result} ")

        self._record_write(address, payload)
        return result

    # ------------------------------------------------------------------
    # conversion helpers
    # ------------------------------------------------------------------
    def calculate_value(self, value: float, sf: int, digits: int = 2) -> float:
        """Apply a power of ten scale factor and round."""
        return round(float(value) * float(10**sf), digits)

    def strip_escapes(self, value: str | None) -> str | None:
        """Remove control characters."""
        if value is None:
            return None
        filter = "".join([chr(i) for i in range(0, 32)])
        return value.translate(str.maketrans("", "", filter)).strip()

    def convert_from_registers_int8(self, regs: Sequence[int]) -> list[int]:
        """Split a register into its high and low byte."""
        return [int(regs[0] >> 8), int(regs[0] & 0xFF)]

    def convert_from_registers_int4(self, regs: Sequence[int]) -> list[int]:
        """Return the two low nibbles of the low byte of a register."""
        result = [int(regs[0] >> 4) & 0x0F, int(regs[0] & 0x0F)]
        return result

    def regs_uint16(self, regs: list[int]) -> int:
        """Decode one register as unsigned 16 bit integer."""
        return cast(int, self._client.convert_from_registers(regs, data_type=DataType.UINT16))

    def regs_int16(self, regs: list[int]) -> int:
        """Decode one register as signed 16 bit integer."""
        return cast(int, self._client.convert_from_registers(regs, data_type=DataType.INT16))

    def regs_string(self, regs: list[int]) -> str:
        """Decode registers as string."""
        return cast(str, self._client.convert_from_registers(regs, data_type=DataType.STRING))

    def regs_uint32_le(self, regs: list[int]) -> int:
        """Decode two registers (little endian word order) as unsigned 32 bit integer."""
        return cast(int, self.convert_from_registers(regs, data_type=DataType.UINT32, word_order="little"))

    def convert_from_registers(
        self, registers: list[int], data_type: AsyncModbusTcpClient.DATATYPE, word_order: Literal["big", "little"] = "big"
    ) -> int | float | str | list[bool] | list[int] | list[float]:
        """Convert registers to int/float/str.

        Supports the word order "little" for all pymodbus versions.

        :param registers: list of registers received from e.g. read_holding_registers()
        :param data_type: data type to convert to
        :param word_order: "big"/"little" order of words/registers
        :returns: scalar or array of "data_type"
        :raises Exception: when size of registers is not a multiple of data_type
        """
        registers = list(registers)
        if not (data_len := data_type.value[1]):
            byte_list = bytearray()
            if word_order == "little":
                registers.reverse()
            for x in registers:
                byte_list.extend(int.to_bytes(x, 2, "big"))
            if data_type == DataType.STRING:
                trailing_nulls_begin = len(byte_list)
                while trailing_nulls_begin > 0 and not byte_list[trailing_nulls_begin - 1]:
                    trailing_nulls_begin -= 1
                byte_list = byte_list[:trailing_nulls_begin]
                return byte_list.decode("utf-8")
            return [bool(byte >> bit & 1) for byte in byte_list for bit in range(8)]
        if (reg_len := len(registers)) % data_len:
            raise Exception(f"Registers illegal size ({len(registers)}) expected multiple of {data_len}!")

        result: list[Any] = []
        for i in range(0, reg_len, data_len):
            regs = registers[i : i + data_len]
            if word_order == "little":
                regs.reverse()
            byte_list = bytearray()
            for x in regs:
                byte_list.extend(int.to_bytes(x, 2, "big"))
            result.append(struct.unpack(f">{data_type.value[0]}", byte_list)[0])
        if len(result) == 1:
            value: int | float = result[0]
            return value
        return result

    def get_value_from_dict(self, d: Mapping[Any, str], k: Any, default: str = "NA") -> str:
        """Return the mapped value or the default."""
        v = d.get(k)
        if v is not None:
            return v
        return f"{default}"

    def convert_from_byte_uint16(self, byteArray: bytes | bytearray, pos: int, type: str = "BE") -> int:
        """Decode two bytes as unsigned 16 bit integer (0 if out of range)."""
        try:
            if type == "BE":
                result = byteArray[pos] * 256 + byteArray[pos + 1]
            else:
                result = byteArray[pos + 1] * 256 + byteArray[pos]
        except (IndexError, TypeError):
            return 0
        return result

    def convert_from_byte_int16(self, byteArray: bytes | bytearray, pos: int, type: str = "BE") -> int:
        """Decode two bytes as signed 16 bit integer (0 if out of range)."""
        try:
            if type == "BE":
                result = byteArray[pos] * 256 + byteArray[pos + 1]
            else:
                result = byteArray[pos + 1] * 256 + byteArray[pos]
            if result > 32768:
                result -= 65536
        except (IndexError, TypeError):
            return 0
        return result

    def bitmask_to_strings(self, bitmask: int, bitmask_dict: Mapping[int, str], bits: int = 16) -> list[str]:
        """Return the names of all set bits."""
        strings = []
        for bit in range(bits):
            if bitmask & (1 << bit):
                value = bitmask_dict.get(bit)
                if value is None:
                    value = f"bit {bit} undefined"
                strings.append(value)
        return strings

    def bitmask_to_string(self, bitmask: int, bitmask_dict: Mapping[int, str], default: str = "NA", max_length: int = 255, bits: int = 16) -> str:
        """Return the names of all set bits as one string."""
        strings = self.bitmask_to_strings(bitmask=bitmask, bitmask_dict=bitmask_dict, bits=bits)
        return self.strings_to_string(strings=strings, default=default, max_length=max_length)

    def strings_to_string(self, strings: Sequence[str], default: str = "NA", max_length: int = 255) -> str:
        """Join strings, return the default for an empty list."""
        if len(strings):
            return ",".join(strings)[:max_length]
        return default
