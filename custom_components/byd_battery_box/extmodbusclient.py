"""Modbus client of the BYD Battery Box (independent of Home Assistant).

The requests go through a ``ModbusUnit`` of modbus-connection, the library
behind the Modbus helper of Home Assistant: in Home Assistant a unit on the
connection that Home Assistant shares between integrations, in the scripts a
connection of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from modbus_connection import (
    ClientClosedError,
    ModbusConnectionError,
    ModbusDesyncError,
    ModbusError,
    ModbusProtocolError,
    ModbusSerialParams,
    ModbusTimeoutError,
    ModbusUnit,
)
from modbus_connection.tmodbus import ModbusConnection

_LOGGER = logging.getLogger(__name__)

# The battery frames Modbus RTU over TCP, a serial line on a socket. The line
# speed only sets the gap between frames: the value Home Assistant uses for a
# socket, so the connection is the same one Home Assistant shares.
SOCKET_BAUDRATE = 115200

# After a pause of the battery (no answer to requests and connection
# attempts): a request is repeated on a new connection for up to
# RECONNECT_WINDOW seconds. Every attempt ends after the request timeout.
RECONNECT_WINDOW = 30
# A refused or failed connection is repeated after RECONNECT_ATTEMPT seconds.
RECONNECT_ATTEMPT = 2

_monotonic = time.monotonic


def modbus_params(host: str, port: int) -> ModbusSerialParams:
    """Return the connection parameters of a battery: Modbus RTU over TCP."""
    address = f"[{host}]" if ":" in host else host
    return ModbusSerialParams(device=f"socket://{address}:{port}", framer="rtu", baudrate=SOCKET_BAUDRATE)


class BydBoxError(Exception):
    """Base class of the errors of the battery client."""


class ModbusRequestError(BydBoxError):
    """A request failed after all attempts."""


class ExtModbusClient:
    """Modbus client with retries for the pauses of the battery and conversion helpers."""

    def __init__(self, host: str, port: int, unit_id: int, timeout: float, unit: ModbusUnit | None = None) -> None:
        """Initialize the client.

        ``unit`` is the unit to talk to; without one the client opens a
        connection of its own (scripts), which ``close()`` closes.
        ``timeout`` limits a request and a connection attempt.
        """
        self._host = host
        self._unit_id = unit_id
        self._stopped = False
        self._connection: ModbusConnection | None = None
        if unit is None:
            self._connection = ModbusConnection(modbus_params(host, port))
            unit = self._connection.for_unit(unit_id)
        self._unit = unit
        unit.require_timeout(timeout)
        _LOGGER.debug("client timeout %s", timeout)

    @property
    def connected(self) -> bool:
        """Return True if the Modbus connection is established."""
        return self._unit.connected

    async def disconnect(self) -> None:
        """Drop the connection, the next request opens a new one.

        The battery resets an open connection after its pause, which the
        library logs as an error; a connection that is closed between the
        updates cannot be reset.
        """
        with contextlib.suppress(ModbusError):
            await self._unit.disconnect()

    def stop(self) -> None:
        """End a running read before its next request, for an unload.

        Reading all towers takes many requests, which connect again after an
        error: neither waiting for the read nor dropping the connection ends
        it quickly. Not for use after that, the client stays stopped.
        """
        self._stopped = True

    async def close(self) -> None:
        """Close the own connection, drop a shared one."""
        if self._connection is not None:
            with contextlib.suppress(ModbusError):
                await self._connection.close()
        else:
            await self.disconnect()

    async def _request[T](self, request: Callable[[], Awaitable[T]], description: str, retries: int, wait_out_pause: bool = True) -> T:
        """Run a request, repeat it after errors and pauses of the battery.

        The battery regularly (about every 100 s) does not answer for about
        10-20 s, not even a connection request, and then resets the
        connection. A request or connection attempt without answer
        (ModbusTimeoutError) is repeated on a new connection until the battery
        answers again, for up to RECONNECT_WINDOW seconds. Other errors are
        repeated ``retries`` times. With ``wait_out_pause`` False a request
        without answer is not repeated (latency measurement). Nothing is logged
        above debug level: the coordinator reports failed updates. After stop()
        the running update is cancelled here, between two requests.
        """
        deadline: float | None = None
        attempts = 0
        failures = 0
        while True:
            if self._stopped:
                raise asyncio.CancelledError(f"{description}: client stopped")
            attempts += 1
            started = _monotonic()
            try:
                result = await request()
            except ClientClosedError as err:
                raise ModbusRequestError(f"{description}: connection closed") from err
            except ModbusTimeoutError as err:
                # silent battery: drop the connection, a late answer or the
                # reset after the pause would hit the next request
                await self.disconnect()
                if deadline is None:
                    deadline = started + RECONNECT_WINDOW
                _LOGGER.debug("No response, attempt %s: %s", attempts, err)
                if not wait_out_pause or _monotonic() >= deadline:
                    raise ModbusRequestError(f"{description}: no response after {attempts} attempts") from err
                await asyncio.sleep(0.2)
                continue
            except ModbusError as err:
                failures += 1
                _LOGGER.debug("Error, attempt %s: %s %s", attempts, type(err).__name__, err)
                if isinstance(err, (ModbusProtocolError, ModbusDesyncError)):
                    await self.disconnect()
                if failures > retries or (deadline is not None and _monotonic() >= deadline):
                    raise ModbusRequestError(f"{description}: {type(err).__name__} {err}") from err
                delay = 0.2
                if isinstance(err, ModbusConnectionError):
                    # refused or unreachable: one attempt every RECONNECT_ATTEMPT seconds
                    delay = max(delay, started + RECONNECT_ATTEMPT - _monotonic())
                await asyncio.sleep(delay)
                continue
            if attempts > 1:
                _LOGGER.debug("%s answered after %s attempts", description, attempts)
            return result

    async def read_holding_registers(self, address: int, count: int, retries: int = 3, wait_out_pause: bool = True) -> list[int] | None:
        """Read holding registers, None on errors."""
        try:
            registers = await self._request(
                lambda: self._unit.read_holding_registers(address, count),
                f"read {address:#06x} x{count}",
                retries,
                wait_out_pause,
            )
        except ModbusRequestError as err:
            _LOGGER.debug("Reading registers failed: %s", err)
            return None
        self._record_read(address, count, list(registers))
        return list(registers)

    def _record_read(self, address: int, count: int, registers: list[int]) -> None:
        """Handle the registers of a successful read (hook for subclasses)."""

    def _record_write(self, address: int, values: list[int]) -> None:
        """Handle a successful write (hook for subclasses)."""

    async def get_registers(self, address: int, count: int) -> list[int] | None:
        """Read registers of the configured unit, None on errors."""
        registers = await self.read_holding_registers(address=address, count=count)
        if registers is not None and len(registers) > 0:
            return registers
        if registers is not None:
            _LOGGER.warning("registers are empty address: %s count: %s unit id: %s", address, count, self._unit_id)
        return None

    async def write_registers(self, address: int, payload: list[int]) -> None:
        """Write registers, raise ModbusRequestError on errors.

        The BMU only accepts the request registers; a write is not repeated,
        the read of the answer fails instead.
        """
        await self._request(
            lambda: self._unit.write_registers(address, payload),
            f"write {address:#06x}",
            retries=0,
        )
        self._record_write(address, payload)

    # ------------------------------------------------------------------
    # conversion helpers
    # ------------------------------------------------------------------
    def calculate_value(self, value: float, sf: int, digits: int = 2) -> float:
        """Apply a power of ten scale factor and round."""
        return round(float(value) * float(10**sf), digits)

    def convert_from_registers_int8(self, regs: Sequence[int]) -> list[int]:
        """Split a register into its high and low byte."""
        return [int(regs[0] >> 8), int(regs[0] & 0xFF)]

    def convert_from_registers_int4(self, regs: Sequence[int]) -> list[int]:
        """Return the two low nibbles of the low byte of a register."""
        result = [int(regs[0] >> 4) & 0x0F, int(regs[0] & 0x0F)]
        return result

    def regs_uint16(self, regs: Sequence[int]) -> int:
        """Decode one register as unsigned 16 bit integer."""
        return int(struct.unpack(">H", self._to_bytes(regs[:1]))[0])

    def regs_int16(self, regs: Sequence[int]) -> int:
        """Decode one register as signed 16 bit integer."""
        return int(struct.unpack(">h", self._to_bytes(regs[:1]))[0])

    def regs_string(self, regs: Sequence[int]) -> str:
        """Decode registers as UTF-8 string without trailing NUL characters."""
        return self._to_bytes(regs).rstrip(b"\x00").decode("utf-8")

    def regs_uint32_le(self, regs: Sequence[int]) -> int:
        """Decode two registers (little endian word order) as unsigned 32 bit integer."""
        return int(struct.unpack(">I", self._to_bytes(list(reversed(regs[:2]))))[0])

    @staticmethod
    def _to_bytes(regs: Sequence[int]) -> bytes:
        """Return the registers as big endian bytes."""
        return b"".join(int(x).to_bytes(2, "big") for x in regs)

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
        except IndexError, TypeError:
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
        except IndexError, TypeError:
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
