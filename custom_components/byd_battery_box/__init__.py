"""The BYD Battery Box integration."""

from __future__ import annotations

import logging
import os
import re
import shutil

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .bydboxclient import LOG_FILES
from .const import CELL_LAYOUT, CONF_CELL_LAYOUT, CONF_LEGACY_DEVICES, CONF_LEGACY_IDS, CONF_SERIAL, DOMAIN, LEGACY_LOG_DIR, LEGACY_UNIQUE_ID_PREFIX, LOG_DIR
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
    _async_migrate_legacy_ids(hass, entry)
    coordinator.async_register_bmu_device()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_store_cell_layout(hass, entry, coordinator)
    # The first refresh reads only the BMU. The towers and the logs take
    # seconds per tower, so they are read without holding up the setup.
    entry.async_create_background_task(hass, coordinator.async_refresh(), f"{DOMAIN} first tower update")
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
    if entry.version > 2:
        # downgrade from a future version
        return False

    if entry.version == 1 and entry.minor_version < 2:
        # Entries created by 0.1.x use the legacy identifier scheme until the
        # serial number is known (_async_migrate_legacy_ids).
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_LEGACY_IDS: True}, minor_version=2)
        _LOGGER.debug("Migrated config entry %s to version 1.2", entry.entry_id)

    if entry.version == 1 and not entry.data.get(CONF_LEGACY_IDS):
        # entries of 0.2.x and later already use the serial number
        hass.config_entries.async_update_entry(entry, version=2, minor_version=1)
        _LOGGER.debug("Migrated config entry %s to version 2.1", entry.entry_id)

    return True


# device identifiers of 0.1.x: "<name>_byd_bmu", "<name>_byd_bms_<n>"
_LEGACY_DEVICE_IDENTIFIER = re.compile(r"^(?P<base>.*)_byd_(?P<device>bmu|bms_\d+)$")


@callback
def _async_migrate_legacy_ids(hass: HomeAssistant, entry: BydBoxConfigEntry) -> None:
    """Move the unique_ids and device identifiers of 0.1.x to the serial number.

    Entity IDs, device IDs, device names and therefore history, statistics,
    dashboards and automations stay; the entry moves to version 2, so older
    versions of the integration refuse it instead of creating duplicates.
    Needs the serial number, so it runs after the first connection.
    """
    serial = entry.data.get(CONF_SERIAL)
    if not entry.data.get(CONF_LEGACY_IDS) or not serial:
        return

    ent_reg = er.async_get(hass)
    legacy_prefix = f"{LEGACY_UNIQUE_ID_PREFIX}_"
    new_prefix = f"{LEGACY_UNIQUE_ID_PREFIX}_{serial}_"
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if not entity.unique_id.startswith(legacy_prefix) or entity.unique_id.startswith(new_prefix):
            continue
        new_unique_id = new_prefix + entity.unique_id.removeprefix(legacy_prefix)
        if ent_reg.async_get_entity_id(entity.domain, DOMAIN, new_unique_id) is not None:
            _LOGGER.warning("Cannot migrate %s: unique_id %s already exists", entity.entity_id, new_unique_id)
            continue
        ent_reg.async_update_entity(entity.entity_id, new_unique_id=new_unique_id)

    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        identifiers = set()
        for domain, identifier in device.identifiers:
            match = _LEGACY_DEVICE_IDENTIFIER.match(identifier) if domain == DOMAIN else None
            if match is not None and match["base"] != serial:
                identifier = f"{serial}_byd_{match['device']}"
            identifiers.add((domain, identifier))
        if identifiers != device.identifiers:
            dev_reg.async_update_device(device.id, new_identifiers=identifiers)

    data = {key: value for key, value in entry.data.items() if key != CONF_LEGACY_IDS}
    hass.config_entries.async_update_entry(entry, data={**data, CONF_LEGACY_DEVICES: True}, version=2, minor_version=1)
    _LOGGER.info("Migrated the identifiers of %s to the serial number", entry.title)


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


def _async_store_cell_layout(hass: HomeAssistant, entry: BydBoxConfigEntry, coordinator: BydBoxCoordinator) -> None:
    """Note that the cell history is recorded with the current cell layout.

    Called after the sensors restored their state: an HVS history of the old
    layout was dropped then (see ``discard_restored_cell_history``).
    """
    if entry.data.get(CONF_CELL_LAYOUT, 0) >= CELL_LAYOUT:
        return
    if coordinator.discard_restored_cell_history:
        _LOGGER.info("Reset the cell voltage history of %s: it was recorded with the old cell layout of HVS modules", entry.title)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CELL_LAYOUT: CELL_LAYOUT})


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
