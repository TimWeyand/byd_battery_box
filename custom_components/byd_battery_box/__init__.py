"""The BYD Battery Box integration."""

from __future__ import annotations

import logging
import os
import shutil

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .bydboxclient import LOG_FILES
from .const import CONF_LEGACY_IDS, CONF_SERIAL, DOMAIN, LEGACY_LOG_DIR, LOG_DIR
from .coordinator import BydBoxConfigEntry, BydBoxCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BUTTON]


async def async_setup_entry(hass: HomeAssistant, entry: BydBoxConfigEntry) -> bool:
    """Set up BYD Battery Box from a config entry."""
    await hass.async_add_executor_job(_migrate_legacy_log_files, hass.config.path(LEGACY_LOG_DIR), hass.config.path(LOG_DIR))

    coordinator = BydBoxCoordinator(hass, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        # stop the health monitor; Home Assistant closes the shared connection
        # of a failed setup (BYD batteries only allow one connection)
        await coordinator.async_close()
        raise
    entry.runtime_data = coordinator

    _async_update_entry_identity(hass, entry, coordinator)
    coordinator.async_register_bmu_device()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: BydBoxConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # Stop the health monitor; Home Assistant closes the shared connection
        # after the unload, so a reload can reconnect.
        await entry.runtime_data.async_close()
    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries."""
    if entry.version > 1:
        # downgrade from a future version
        return False

    if entry.minor_version < 2:
        # Entries created by 0.1.x use the legacy identifier scheme. Keeping it
        # preserves entity IDs, unique IDs and therefore the history.
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_LEGACY_IDS: True}, minor_version=2)
        _LOGGER.debug("Migrated config entry %s to version 1.2", entry.entry_id)

    return True


async def async_remove_config_entry_device(hass: HomeAssistant, entry: BydBoxConfigEntry, device_entry: dr.DeviceEntry) -> bool:
    """Allow removing devices of towers that no longer exist."""
    coordinator = entry.runtime_data
    current = {
        identifier for info in [coordinator.device_info_bmu] + [coordinator.device_info_bms(bms_id) for bms_id in range(1, coordinator.towers + 1)] for identifier in info.get("identifiers", set())
    }
    return not any(identifier in current for identifier in device_entry.identifiers if identifier[0] == DOMAIN)


def _async_update_entry_identity(hass: HomeAssistant, entry: BydBoxConfigEntry, coordinator: BydBoxCoordinator) -> None:
    """Store the serial number and use it as unique_id of the config entry."""
    serial = coordinator.client.data.get("serial")
    if not serial:
        return
    if entry.data.get(CONF_SERIAL) != serial:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_SERIAL: serial})
    if entry.unique_id is None:
        other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, serial)
        if other is None:
            hass.config_entries.async_update_entry(entry, unique_id=serial)


def _migrate_legacy_log_files(legacy_path: str, log_path: str) -> None:
    """Move log files from the integration folder to the config folder.

    Older versions stored the log files inside custom_components, which is
    wiped by every update via the Marketplace/HACS. Existing files are moved
    once; files already present in the new location are never overwritten.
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
