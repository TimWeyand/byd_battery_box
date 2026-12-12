"""Constants for the BYD Battery Box integration."""

from __future__ import annotations

DOMAIN = "byd_battery_box"

DEFAULT_NAME = "BYD Battery Box"
DEFAULT_SCAN_INTERVAL = 30
DEFAULT_PORT = 8080
DEFAULT_UNIT_ID = 1
DEFAULT_BMS_SCAN_INTERVAL = 600
DEFAULT_LOG_SCAN_INTERVAL = 600

MIN_SCAN_INTERVAL = 10

# seconds to wait for a Modbus response: the battery answers within ~0.1 s,
# a longer timeout only delays the retry on a new connection
MODBUS_TIMEOUT = 3
MIN_BMS_SCAN_INTERVAL = 60
MIN_LOG_SCAN_INTERVAL = 120

CONF_UNIT_ID = "unit_id"
CONF_BMS_SCAN_INTERVAL = "bms_scan_interval"
CONF_LOG_SCAN_INTERVAL = "log_scan_interval"
# True for entries that use the identifier scheme of version 0.1.x
# (unique_id "bydb_<key>", device identifiers based on the name and
# entity_ids derived from the old entity names). Only one entry can use it.
CONF_LEGACY_IDS = "legacy_ids"
CONF_SERIAL = "serial"
# Store the (large) cell detail and log attributes in the recorder history.
# Users monitor single cell voltages over time, so this stays enabled by default.
CONF_RECORD_CELL_DETAILS = "record_cell_details"
DEFAULT_RECORD_CELL_DETAILS = True

ATTR_MANUFACTURER = "BYD"

# Prefix of all unique_ids of legacy entries, must never change.
LEGACY_UNIQUE_ID_PREFIX = "bydb"

# Log files are stored below the Home Assistant config directory, so they
# survive updates of the integration (the Marketplace/HACS replaces custom_components/<domain>).
LOG_DIR = "byd_battery_box"
LEGACY_LOG_DIR = "custom_components/byd_battery_box/logs"

DEVICE_TYPES = {
    0: "BMU",
    1: "BMS 1",
    2: "BMS 2",
    3: "BMS 3",
}
