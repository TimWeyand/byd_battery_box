"""Diagnostics support for the BYD Battery Box integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from .const import CONF_SERIAL
from .coordinator import BydBoxConfigEntry

TO_REDACT = {CONF_HOST, CONF_SERIAL, "serial", "unique_id"}

# Large per-cell data is reduced to its size to keep the diagnostics readable.
_CELL_DETAIL_SUFFIXES = (
    "_cell_voltages",
    "_cell_voltages_max_history",
    "_cell_voltages_min_history",
    "_cell_temps",
    "_cell_balancing",
    "_b_cells_total",
    "_max_history_cell_voltage_cells",
    "_min_history_cell_voltage_cells",
)


def _summarize(data: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in data.items():
        if key.endswith(_CELL_DETAIL_SUFFIXES) and isinstance(value, list):
            result[key] = f"<{len(value)} modules>"
        elif key == "log" and isinstance(value, list):
            result[key] = value[:5]
        else:
            result[key] = value
    return result


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: BydBoxConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    return async_redact_data(
        {
            "entry": {
                "title": entry.title,
                "version": f"{entry.version}.{entry.minor_version}",
                "unique_id": entry.unique_id,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            "coordinator": {
                "last_update_success": coordinator.last_update_success,
                "update_interval": str(coordinator.update_interval),
                "legacy_ids": coordinator.legacy_ids,
                "legacy_devices": coordinator.legacy_devices,
                "log_history_pending": coordinator.log_history_pending,
            },
            "connection": coordinator.client.get_connection_metrics(),
            "log_entries_stored": len(coordinator.client.log),
            "data": _summarize(coordinator.client.data),
            # last response of every Modbus request, serial number redacted;
            # can be used as test fixture (tests/fixtures/devices)
            "raw_registers": coordinator.client.get_raw_dump(),
        },
        TO_REDACT,
    )
