"""The BYD Battery Box integration."""

from __future__ import annotations

import logging
import os
import shutil

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT, CONF_SCAN_INTERVAL, Platform
from homeassistant.core import HomeAssistant

from . import hub
from .bydboxclient import LOG_FILES
from .const import CONF_BMS_SCAN_INTERVAL, CONF_LOG_SCAN_INTERVAL, CONF_UNIT_ID, DOMAIN, LEGACY_LOG_DIR, LOG_DIR

_LOGGER = logging.getLogger(__name__)

# List of platforms to support. There should be a matching .py file for each,
# eg <cover.py> and <sensor.py>
PLATFORMS = [Platform.SENSOR, Platform.BUTTON]

type HubConfigEntry = ConfigEntry[hub.Hub]

async def async_setup_entry(hass: HomeAssistant, entry: HubConfigEntry) -> bool:
    """Set up BYD Battery Box from a config entry."""

    name = entry.data[CONF_NAME]
    host = entry.data[CONF_HOST]
    port = entry.data[CONF_PORT]
    unit_id = entry.data.get(CONF_UNIT_ID, 1)
    scan_interval = entry.data[CONF_SCAN_INTERVAL]
    scan_interval_bms = entry.data[CONF_BMS_SCAN_INTERVAL]
    scan_interval_log = entry.data[CONF_LOG_SCAN_INTERVAL]

    _LOGGER.debug("Setup %s.%s", DOMAIN, name)

    # Store an instance of the "connecting" class that does the work of speaking
    # with your actual devices.
    log_path = hass.config.path(LOG_DIR)
    await hass.async_add_executor_job(_migrate_legacy_log_files, hass.config.path(LEGACY_LOG_DIR), log_path)

    entry.runtime_data = hub.Hub(hass = hass, name = name, host = host, port = port, unit_id=unit_id, scan_interval = scan_interval, scan_interval_bms = scan_interval_bms, scan_interval_log=scan_interval_log, log_path=log_path)

    try:
        await entry.runtime_data.init_data()
    except Exception:
        await entry.runtime_data.close()
        raise

    # This creates each HA object for each platform your device requires.
    # It's done by calling the `async_setup_entry` function in each platform module.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True

async def async_unload_entry(hass: HomeAssistant, entry: HubConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # BYD batteries only accept a single Modbus connection, so the
        # connection must be released before a reload can reconnect.
        await entry.runtime_data.close()
    return unload_ok


def _migrate_legacy_log_files(legacy_path: str, log_path: str) -> None:
    """Move log files from the integration folder to the config folder.

    Older versions stored the log files inside custom_components, which is
    wiped by every HACS update. Existing files are moved once; files already
    present in the new location are never overwritten.
    """
    if not os.path.isdir(legacy_path):
        return
    try:
        os.makedirs(log_path, exist_ok=True)
        for file_name in LOG_FILES:
            src = os.path.join(legacy_path, file_name)
            dst = os.path.join(log_path, file_name)
            if os.path.isfile(src) and not os.path.exists(dst):
                shutil.move(src, dst)
                _LOGGER.info("Moved log file %s to %s", src, dst)
    except OSError as err:
        _LOGGER.warning("Could not migrate log files from %s to %s: %s", legacy_path, log_path, err)


