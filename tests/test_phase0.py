"""Regression tests for bugs fixed in the quality scale bugfix phase."""

from __future__ import annotations

import json
import os
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.byd_battery_box.bydboxclient import BydBoxClient

from . import fake_byd
from .test_compat import DOMAIN, LEGACY_ENTRY_DATA


async def test_clients_do_not_share_state() -> None:
    """Data and log dicts are per instance (used to be class attributes)."""
    a = BydBoxClient("1.2.3.4", 8080, 1, 5, log_path="/tmp/a")
    b = BydBoxClient("1.2.3.5", 8080, 1, 5, log_path="/tmp/b")
    a.data["soc"] = 10
    a.log["x"] = {}
    assert "soc" not in b.data
    assert b.log == {}
    assert a.data is not b.data


async def test_unload_closes_connection(hass: HomeAssistant) -> None:
    """Unloading the entry releases the (single allowed) Modbus connection."""
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data
    client = coordinator.client
    # one connection, shared by Home Assistant, closed between the updates
    assert len(fake_byd.CONNECTIONS) == 1
    connection = fake_byd.CONNECTIONS[0]
    assert connection.connects >= 1
    assert not client.connected

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not client.connected
    assert connection.closed
    assert coordinator._unsub_health is None


async def test_updated_is_timezone_aware(hass: HomeAssistant) -> None:
    """Timestamps are timezone aware."""
    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done(wait_background_tasks=True)

    data = entry.runtime_data.data
    assert data["updated"].tzinfo is not None
    assert data["bms1_updated"].tzinfo is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


LOG_KEY = "20991231 12:30:15-1-0"


async def test_legacy_log_files_are_migrated(hass: HomeAssistant) -> None:
    """Log files move from custom_components to <config>/byd_battery_box."""
    legacy = hass.config.path("custom_components/byd_battery_box/logs")
    new = hass.config.path("byd_battery_box")

    def _prepare() -> None:
        os.makedirs(legacy, exist_ok=True)
        with open(os.path.join(legacy, "byd_log.json"), "w") as f:
            json.dump({LOG_KEY: {"ts": dt_util.now().timestamp() - 3600, "u": 0, "c": 1, "data": "00" * 21}}, f)

    await hass.async_add_executor_job(_prepare)

    entry = MockConfigEntry(domain=DOMAIN, data=LEGACY_ENTRY_DATA, version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert os.path.isfile(os.path.join(new, "byd_log.json"))
    assert not os.path.exists(os.path.join(legacy, "byd_log.json"))
    assert LOG_KEY in entry.runtime_data.client.log
    assert await hass.config_entries.async_unload(entry.entry_id)
