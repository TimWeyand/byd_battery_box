[![CI](https://github.com/TimWeyand/byd_battery_box/actions/workflows/ci.yaml/badge.svg)](https://github.com/TimWeyand/byd_battery_box/actions/workflows/ci.yaml)
[![GitHub Release](https://img.shields.io/github/v/release/TimWeyand/byd_battery_box)](https://github.com/TimWeyand/byd_battery_box/releases/latest)
[![Marketplace](https://img.shields.io/badge/Marketplace%20%2F%20HACS-Default-orange.svg)](https://hacs.xyz/docs/marketplace/)
[![License](https://img.shields.io/github/license/TimWeyand/byd_battery_box)](LICENSE.md)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2026.10%2B-blue.svg)](https://www.home-assistant.io/)
[![GitHub Issues](https://img.shields.io/github/issues/TimWeyand/byd_battery_box)](https://github.com/TimWeyand/byd_battery_box/issues)

# BYD Battery Box

Home Assistant custom integration for BYD Battery Box systems (HVS, HVM, HVL, LVS). It reads the battery locally via Modbus TCP, no cloud connection is needed.

It provides the main values of the battery management unit (BMU), detailed data of every tower (BMS) down to single cell voltages, temperatures and balancing, the event log and the health of the Modbus connection.

> [!NOTE]
> This is a fork of [redpomodoro/byd_battery_box](https://github.com/redpomodoro/byd_battery_box). It has diverged from the original project and includes additional features, bug fixes and improvements that are not available upstream.

> [!CAUTION]
> This is an unofficial implementation and not supported by BYD. It might stop working at any time.
> You use this integration and its dependencies at your own risk. Neither the author nor any contributor to this or any dependent project is responsible for any damage caused by it.

> [!IMPORTANT]
> Connect the battery by LAN cable: the wireless connection disables itself after a timeout. The default IP address of the battery is `192.168.16.254`. Newer firmware versions support DHCP and use the assigned address, which you need to look up in your router. Depending on your network a static route might be required. To test the connection, open the address of the battery in a browser (e.g. `http://192.168.16.254`); a login page should appear.

> [!IMPORTANT]
> The battery accepts only one Modbus connection. The integration opens it for each update and closes it afterwards. Other applications reading at the same time cause read errors and unexpected results.

# Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Supported devices](#supported-devices)
  - [Tested with real batteries](#tested-with-real-batteries)
  - [Share your battery data](#share-your-battery-data)
- [Data updates](#data-updates)
- [Entities](#entities)
- [Log data](#log-data)
- [Use cases](#use-cases)
- [Known limitations](#known-limitations)
- [Troubleshooting](#troubleshooting)
- [Testing beta versions](#testing-beta-versions)
- [Removal](#removal)
- [Dashboards](#dashboards)
- [Development](#development)
- [References](#references)

# Requirements

- Home Assistant 2026.10 or newer (the integration uses the shared Modbus connection of Home Assistant, which needs no configuration)
- BYD Battery Box with BMU reachable via LAN (Modbus TCP, default port 8080)

# Installation

## Marketplace (recommended)

Since Home Assistant 2026.11 the community store is built in as **Marketplace** (formerly [HACS](https://hacs.xyz/)).

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TimWeyand&repository=byd_battery_box&category=integration)

1. Open the link above, or go to **Settings → Marketplace** and search for **BYD Battery Box**.
2. Download the integration and restart Home Assistant.

If the repository is not listed, add it with **Add from link** (upper right corner) and `TimWeyand/byd_battery_box`.

On Home Assistant 2026.10, install [HACS](https://hacs.xyz/) first. The link above works the same; a missing repository is added with **⋮ → Custom repositories**.

## Manual installation

1. Download the [latest release](https://github.com/TimWeyand/byd_battery_box/releases/latest) and copy the folder `custom_components/byd_battery_box` into the `custom_components` folder of your Home Assistant configuration.
2. Restart Home Assistant.

# Configuration

Go to **Settings → Devices & services → Add integration** and search for **BYD Battery Box**.

| Parameter | Default | Description |
|---|---|---|
| Name | BYD Battery Box | Title of the integration entry. |
| Host / IP address | – | IP address or host name of the BMU (factory default `192.168.16.254`). |
| Port | 8080 | Modbus TCP port of the BMU. |
| Modbus Unit/Slave ID | 1 | Modbus unit ID of the BMU. |
| Scan interval BMU | 30 s | Main values (SoC, power, voltages). Minimum 10 s. |
| Scan interval BMS | 600 s | Tower details (cell voltages/temperatures). Minimum 60 s. |
| Scan interval log | 600 s | New log entries. Minimum 120 s. |

The connection is tested before the entry is created. Each battery box (identified by its serial number) can only be added once.

## Options

The polling intervals can be changed later via **Settings → Devices & services → BYD Battery Box → Configure**. The entry is reloaded automatically after saving.

| Option | Default | Description |
|---|---|---|
| Scan interval BMU / BMS / log | as configured | See above. |
| Record cell details in the history | on | Stores the attributes with the single cell voltages (`cell_voltages`, `cell_voltages_max_history`, `cell_voltages_min_history`), cell temperatures, balancing information and the last log entries in the recorder database. Keep it enabled if you analyze single cells over time. Disable it to reduce the database size: the attributes stay available in the current state (dashboards, templates), only their history is no longer stored. |

## Reconfigure

If the IP address or port of the battery changes, select **Reconfigure** in the menu of the integration entry. Entities and their history are kept. Only the same battery (same serial number) can be configured.

## Multiple battery boxes

Several battery boxes can be added. Each box gets entity IDs prefixed with its entry name and device (e.g. `sensor.garage_battery_management_unit_state_of_charge`). Installations upgraded from 0.1.x keep the entity IDs used in this documentation (e.g. `sensor.state_of_charge`).

## Upgrading to 0.3.0

Version 0.3.0 reads the battery through the shared Modbus connection of Home Assistant and needs Home Assistant 2026.10 or newer. Entities, their IDs and history, the settings and the log files stay as they are; nothing has to be configured.

Installations from 0.1.x: on the first start with a connection to the battery, the internal identifiers (unique IDs of the entities and identifiers of the devices) move to the serial number of the battery, as for every other box. Entity IDs, device IDs, device names and therefore history, statistics, dashboards and automations stay. After that, versions before 0.3.0 cannot load the entry any more (Home Assistant shows a migration error instead of creating duplicate entities); restore a backup to go back.

New installations get entity IDs from the entry name and device, e.g. `sensor.byd_battery_box_battery_management_unit_state_of_charge` instead of `sensor.state_of_charge`. Entities you remove and add again within 30 days keep their entity ID.

## Upgrading from 0.1.x

Existing installations are migrated automatically. Entity IDs and therefore the history and long term statistics are preserved (see [Upgrading to 0.3.0](#upgrading-to-030)). The displayed (friendly) names of the entities now include the device name, e.g. *Battery Management Unit State of charge*; names you customized are kept.

# Supported devices

| Series | Type | Status |
|---|---|---|
| Battery-Box Premium HVS / HVM | HV | Supported, cell voltages and temperatures per module (HVS with 5 modules: all 160 cells, see below) |
| Battery-Box Premium HVL | HV | Basic data (no cell details) |
| Battery-Box Premium LVS | LV | Supported |
| Battery-Box Premium LVL | LV | Supported, one BMS device per battery (cell voltages and temperatures per battery) |
| Battery-Box LV Flex | LV | Basic data, may report an unknown battery type |

Up to 3 towers (BMS) are supported per BMU. LVL: every battery is shown as its own BMS device ("tower") with one module.

> [!NOTE]
> LVL owners upgrading from an older version: the lifetime energy of the BMU was reported 100 times too high and is corrected (Home Assistant treats the drop as a meter reset), and additional BMS devices are created for every battery.

> [!NOTE]
> HVS owners upgrading from an older version: the cell voltages, balancing flags and temperatures of the modules were assigned as if a module had 16 cells and 8 sensors (HVM). An HVS module has 32 cells and 12 sensors, so module 2 and the following showed the values of other cells. The min/max cell voltage history (and its values per cell) is therefore reset once after the update, as with **Reset history cell voltage**; the log notes it at info level. The history of other models stays.
>
> One answer of the BMS holds 128 cells. For an HVS with 5 modules (160 cells), the integration requests the cells 129–160 in a second round, the same way BYD's own tool does it (it writes `DEBUG` to register `0x0100` first). If the BMU does not answer it, the first 128 cells are shown, the list of module 5 stays empty and a warning is logged once.

## Tested with real batteries

Every release is tested automatically against register dumps of real batteries: the test suite replays the recorded Modbus data and compares every entity value with the expected one (`tests/fixtures/devices/`).

| Model | Capacity | Towers × modules | BMU / BMS firmware | Inverter | Test data |
|---|---|---|---|---|---|
| HVM | 22.08 kWh | 1 × 8 | 3.26 / 3.31 | Fronius HV | `hvm_1x8` |
| HVS | 12.8 kWh | 1 × 5 | 3.27 / 3.32 | SMA STP 5.0-10.0 SE HV | `hvs_1x5` (0.2.0: cells 1–128), `hvs_1x5_r2` (0.3.0: all 160 cells) |
| HVL | | | | | wanted |
| LVS | | | | | wanted |
| LVL | 122.88 kWh | 8 × 1 (8 × LVL 15.4) | 1.38 / 1.17 | Victron LV | `lvl_8x1` |
| HVM+ / HVS+ | | | | | wanted |
| Several towers (any model) | | | | | wanted |

Models without test data are supported, but changes can only be checked on real hardware by their owners.

## Share your battery data

Your battery is missing or has a different configuration (number of towers, modules, firmware, inverter)? Share your diagnostics: every dump becomes an automatic test, so future versions are checked against **your** battery before they are released.

1. Install version **0.2.0** or newer (0.2.0b2 or newer as beta, see [Testing beta versions](#testing-beta-versions)).
2. Restart Home Assistant and wait **15 minutes**, so the tower (BMS) data and the battery log are read at least once.
3. Go to **Settings → Devices & services → BYD Battery Box**, click **⋮** on the entry and **Download diagnostics**.
4. Open a [battery data issue](https://github.com/TimWeyand/byd_battery_box/issues/new?template=battery_data.yml) and attach the file. Please also note the capacity and the values of SOC, voltage and cell voltages shown in the BYD app (Be Connect) at about the same time, so we can check the decoded values.

**What the file contains**: the configuration of the integration, the decoded values and the raw Modbus registers of the battery (`raw_registers`). The IP address (host) and the serial numbers of the BMU and the towers are replaced by `**REDACTED**` or `X` (the first 4 characters, e.g. `P030`, are kept: they define the battery type). The integration does not know the MAC address. The battery log entries (timestamps, events such as charging start) and the energy counters are included. You can check the file in a text editor before uploading it.

Debug logs are not redacted by Home Assistant (they contain the IP address); attach them only if asked.

# Data updates

| Data | Default interval | Content |
|---|---|---|
| BMU status | 30 s | State of charge, state of health, voltages, current, power, temperatures, energy |
| BMS status | 10 min | Per tower: cell voltages, cell temperatures, balancing, warnings, errors |
| Log | 10 min | New entries of the BMU and BMS event logs |
| Connection health | 60 s | Latency of the Modbus connection |

After a start or reload the BMU data is available first; the entities of the towers and then the log follow in the background, after a few seconds per tower. Until then they are `unknown` (the min/max cell voltage history shows its stored values).

If the BMU cannot be read, all entities become unavailable until the next successful update. If a tower cannot be read, it keeps its last values and is read once more with the next update, otherwise with the next round; the other towers are read as usual. If a tower was not read for three BMS intervals (3 minutes by default), its values become unavailable until it answers again; its "Updated" time, the cell voltage history and the log values stay. The log notes both at info level. The intervals can be changed in the [options](#options).

The battery is read through the shared Modbus connection of Home Assistant (the same one other integrations get for this device). The connection is opened for each update and closed afterwards: about every 100 seconds the battery does not answer for 10 to 20 seconds and then resets an open connection. An update that falls into such a pause waits for the battery and retries on a new connection, without errors in the log; it then takes up to 20 seconds instead of a fraction of a second.

# Entities

The integration creates one device for the battery management unit (BMU) and one device per tower (BMS). The entity IDs below are those of installations from 0.1.x; new installations prefix them with the entry and device name (see [Multiple battery boxes](#multiple-battery-boxes)); the IDs of tower 2 and 3 (LVL: battery 2, 3, ...) start with `bms_2_`, `bms_3_`, ...

## Battery Management Unit (BMU)

### Sensors

| Name | Entity ID | Description | Unit |
|---|---|---|---|
| State of charge | `sensor.state_of_charge` | State of charge of the battery | % |
| State of health | `sensor.state_of_health` | State of health of the battery | % |
| Temperature | `sensor.bmu_temperature` | BMU board temperature | °C |
| Cell temperature max / min | `sensor.bmu_cell_temperature_max` / `_min` | Highest / lowest cell temperature of all towers | °C |
| Cell voltage max / min | `sensor.bmu_cell_voltage_max` / `_min` | Highest / lowest cell voltage of all towers | V |
| Current | `sensor.bmu_current` | Battery current (positive = charging) | A |
| Battery voltage | `sensor.bmu_battery_voltage` | Battery voltage | V |
| Output voltage | `sensor.bmu_output_voltage` | Output voltage to the inverter | V |
| Power | `sensor.bmu_power` | Power (positive = charging) | W |
| Charge total energy | `sensor.charge_total_energy` | Lifetime energy charged (Energy dashboard) | kWh |
| Discharge total energy | `sensor.discharge_total_energy` | Lifetime energy discharged (Energy dashboard) | kWh |
| Efficiency | `sensor.efficiency` | Discharged / charged energy | % |

### Diagnostic

| Name | Entity ID | Description |
|---|---|---|
| Inverter | `sensor.inverter` | Configured inverter model |
| BMU version | `sensor.bmu_version` | Active BMU firmware version |
| BMU version A / B | `sensor.bmu_version_a` / `_b` | Firmware version per slot (disabled by default) |
| BMS version | `sensor.bms_version` | BMS firmware version |
| Towers | `sensor.towers` | Number of towers |
| Modules | `sensor.modules` | Number of modules per tower |
| Application | `sensor.application` | Off Grid, On Grid or Backup |
| Phase | `sensor.phase` | Single or Three (phase) |
| Errors | `sensor.errors` | Current BMU errors |
| Total capacity | `sensor.total_capacity` | Usable capacity (kWh) |
| Param table version | `sensor.param_table_version` | Parameter table version |
| Cells per module | `sensor.cells_per_module` | Number of cells per module |
| Temperature sensors per module | `sensor.temperature_sensors_per_module` | Number of temperature sensors per module |
| Updated | `sensor.updated` | Time of the last BMU update |
| Last log | `sensor.bmu_last_log` | Last BMU log entry |
| Log entries | `sensor.log_entries` | Number of stored log entries, the last 20 entries as attribute `log` |
| Connection quality | `sensor.connection_quality` | Quality of the Modbus connection derived from the latency (%) |
| Last latency / Average latency | `sensor.last_latency` / `sensor.average_latency` | Measured Modbus round trip time (ms) |
| Consecutive failures | `sensor.consecutive_failures` | Failed latency measurements in a row |
| Connection health | `sensor.connection_health` | `healthy` or `unhealthy`; unknown until the first measurement, about a minute after a start or reload |

## Battery Management System (BMS, per tower)

### Sensors

| Name | Entity ID | Description | Unit |
|---|---|---|---|
| Cell voltage max / min | `sensor.bms_1_cell_voltage_max` / `_min` | Highest / lowest cell voltage of the tower | V |
| Cell voltage max / min number | `sensor.bms_1_cell_voltage_max_number` / `_min_number` | Module and cell with the highest / lowest voltage | – |
| Cell temperature max / min | `sensor.bms_1_cell_temperature_max` / `_min` | Highest / lowest cell temperature of the tower | °C |
| Cell temperature max / min number | `sensor.bms_1_cell_temperature_max_number` / `_min_number` | Module and sensor with the highest / lowest temperature | – |
| State of charge | `sensor.bms_1_state_of_charge` | State of charge of the tower | % |
| State of health | `sensor.bms_1_state_of_health` | State of health of the tower | % |
| Current | `sensor.bms_1_current` | Current of the tower | A |
| Battery voltage | `sensor.bms_1_battery_voltage` | Battery voltage of the tower | V |
| Output voltage | `sensor.bms_1_output_voltage` | Output voltage of the tower | V |
| Charge total energy | `sensor.bms_1_charge_total_energy` | Lifetime energy charged | kWh |
| Discharge total energy | `sensor.bms_1_discharge_total_energy` | Lifetime energy discharged | kWh |
| Efficiency | `sensor.bms_1_efficiency` | Discharged / charged energy | % |
| Cells balancing | `sensor.bms_1_cells_balancing` | Number of cells currently balancing | – |
| Balancing total | `sensor.bms_1_balancing_total` | Balancing events in the stored log (last 30 days), per cell as attribute | – |
| Cells average voltage | `sensor.bms_1_cells_average_voltage` | Average cell voltage, all cell voltages as attribute | V |
| Cells average temperature | `sensor.bms_1_cells_average_temperature` | Average cell temperature, all temperatures as attribute | °C |
| Max / Min history cell voltage | `sensor.bms_1_max_history_cell_voltage` / `sensor.bms_1_min_history_cell_voltage` | Highest / lowest cell voltage since the last reset | V |

### Diagnostic

| Name | Entity ID | Description |
|---|---|---|
| Cells voltage delta | `sensor.bms_1_cells_voltage_delta` | Difference between the highest and lowest cell voltage (mV) |
| Warnings | `sensor.bms_1_warnings` | Current BMS warnings |
| Errors | `sensor.bms_1_errors` | Current BMS errors |
| Updated | `sensor.bms_1_updated` | Time of the last BMS update |
| Last log | `sensor.bms_1_last_log` | Last BMS log entry |

## Buttons

The buttons exist on the BMU device (all towers) and on every BMS device (one tower).

| Name | Entity ID | Description |
|---|---|---|
| Update last 100 / 500 / 1000 / 2000 log entries | `button.update_last_100_log_entries` … | Reads older log entries from the battery. Other updates are paused meanwhile. |
| Reset history cell voltage | `button.reset_history_cell_voltage` | Resets the min/max cell voltage history to the current values. |

## Attributes

Cell details are provided as attributes for dashboards and templates. Voltages are in mV, `m` is the module number.

| Entity | Attribute | Format |
|---|---|---|
| Cells average voltage | `cell_voltages` | `[{"m": 1, "v": [3312, 3314, ...]}, ...]` |
| Cells average voltage | `cell_voltages_max_history` / `cell_voltages_min_history` | Same format, highest / lowest value per cell since the last reset |
| Max / Min history cell voltage | `cell_voltages` | Same format, highest / lowest value per cell |
| Cells average temperature | `cell_temps` | `[{"m": 1, "t": [21, 22, ...]}, ...]` (°C); LVL adds `"x"` with the 3 other temperature sensors of the battery |
| Cells balancing | `cell_balancing` | `[{"m": 1, "b": [0, 1, ...]}, ...]` (1 = balancing) |
| Balancing total | `total_cells` | `[{"m": 1, "bct": [12, 3, ...]}, ...]` (balancing events per cell in the stored log) |
| Log entries | `log` | List of `{"ts", "u" (unit), "c" (code), "d" (description), "detail", "data", "hexdata"}` |

Whether these attributes are stored in the history is controlled by the option [Record cell details in the history](#options).

# Log data

New log entries are read every 10 minutes. They are stored in the folder `/config/byd_battery_box` (older versions used `/config/custom_components/byd_battery_box/logs`, existing files are moved automatically):

| File | Content |
|---|---|
| `byd_log.json` | Storage used by the integration |
| `byd_log.csv` | Export for spreadsheets |

Entries older than 30 days are removed. Use the [buttons](#buttons) to read older entries from the battery; progress is written as warnings to the Home Assistant log.

# Use cases

- Monitor state of charge, power and energy of the battery in the Energy dashboard (charge/discharge total energy).
- Watch the health of the battery: state of health, cell voltage spread (`Cells voltage delta`), min/max cell voltage history and balancing counts per cell.
- Get notified about warnings and errors of the BMU/BMS and read the event log without the BYD app.

## Example automation

```yaml
automation:
  - alias: "BYD cell voltage spread too high"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.bms_1_cells_voltage_delta
        above: 100
        for: "00:30:00"
    actions:
      - action: notify.notify
        data:
          message: "Cell voltage spread of tower 1 is {{ states('sensor.bms_1_cells_voltage_delta') }} mV"
```

# Known limitations

- Only one Modbus connection is accepted by the battery. Other tools (BYD Be Connect, other integrations) can connect between the updates of the integration; reading at the same time causes read errors.
- About every 100 seconds the battery does not answer for 10 to 20 seconds. Updates in such a pause take longer (see [Data updates](#data-updates)).
- The number of towers is read when the integration starts. After adding or removing a tower, reload the integration; devices of removed towers can then be deleted on the device page.
- While a log history download (buttons) is running, all other updates are paused.
- Log files keep the entries of the last 30 days.

# Troubleshooting

- **Cannot connect**: check that `http://<battery-ip>` opens the login page of the battery and that no other application is connected via Modbus.
- **Entities unavailable**: the BMU could not be read. The integration retries with every scan interval and logs one message when the connection is lost and one when it is restored.
- **Debug logging**: enable debug logging on the integration page (also covers the Modbus libraries modbus-connection and tmodbus), reproduce the problem and disable it again: Home Assistant then offers the log file for download. Or add the following to `configuration.yaml`:
  ```yaml
  logger:
    logs:
      custom_components.byd_battery_box: debug
      modbus_connection: debug
      tmodbus: debug
  ```
  Debug logs are not redacted (they contain the IP address of the battery).
- **Diagnostics**: download them on the integration page (⋮ → Download diagnostics) and attach them to an issue. Host and serial numbers are redacted. They include the raw Modbus registers, see [Share your battery data](#share-your-battery-data).
- **Changed IP address**: use [Reconfigure](#reconfigure) on the integration entry, the entities and their history are kept.

# Testing beta versions

New versions are published as **pre-release** first, so owners of other battery models (HVS, LVS, HVL, several towers or boxes) can test them before the release.

1. Create a backup of Home Assistant.
2. Go to **Settings → Devices & services → Marketplace** and open the device **BYD Battery Box**.
3. Enable the entity **Pre-release** (disabled by default) and turn it on. On HACS: **⋮ → Redownload → Show beta versions**.
4. Install the offered pre-release and restart Home Assistant.
5. Report your result in the pull request or an [issue](https://github.com/TimWeyand/byd_battery_box/issues): battery model, number of towers and modules, Home Assistant version and the [diagnostics](#share-your-battery-data).

To go back, restore the backup; do not downgrade with **Install another version**.

# Removal

1. Go to **Settings → Devices & services → BYD Battery Box**, open the menu of the entry and select **Delete**.
2. Optionally remove the integration in the Marketplace (or HACS, or delete `custom_components/byd_battery_box`) and restart Home Assistant.
3. Optionally delete the stored log files in `/config/byd_battery_box`.

# Dashboards

## BYD Battery Box Visualization (Lovelace card)

For an interactive dashboard, use the companion Lovelace card [BYD Battery Box Visualization](https://github.com/TimWeyand/byd_battery_box_visualization).

![BYD Battery Box Visualization Preview](https://raw.githubusercontent.com/TimWeyand/byd_battery_box_visualization/main/images/preview.png "BYD Battery Box Visualization")

Features:
- Visualize modules and cells with current, min/max voltages and temperatures
- Per-cell voltage bars with balancing indicators
- SOC bar with animated charge/discharge status
- Support for up to 3 battery towers
- Toggle between voltage (mV) and temperature view
- Interactive tooltips on hover/click
- Install via the Marketplace (or HACS) as a dashboard card

[![Open your Home Assistant instance and open this repository in the Marketplace (dashboard card).](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TimWeyand&repository=byd_battery_box_visualization&category=frontend)

## Markdown cards

The following examples use the [attributes](#attributes) with the built-in Markdown card.

Log

![log](images/log.png?raw=true "log")
```yaml
      - type: grid
        cards:
          - type: markdown
            style: |
              ha-card {
                width: 100%;
              }
            content: >
              {% if states('sensor.log_entries') | is_number %} {% set log =
              state_attr('sensor.log_entries','log')%} | Timestamp | Unit | Code |
              Description | Details |

              |:---|:---|---:|:---|:---|

              {% for l in log %} |{{ l['ts'] }}|{{ l['u'] }}|{{ l['c'] }}|{{
              l['d'] }}|{{ l['detail'] }}|

              {% endfor %} {% endif %}
            title: Log
            grid_options:
              columns: full
              rows: auto
        column_span: 2
```

![cell_voltages](images/cell_voltages.png?raw=true "cell_voltages")

Cell voltages in mV
```yaml
      - type: grid
        cards:
          - type: markdown
            style: |
              ha-card {
                width: 100%;
              }
            content: >
              {% if states('sensor.bms_1_cells_average_voltage') | is_number %}
              {% set
              sensors=['sensor.bms_1_cells_average_voltage','sensor.bms_2_cells_average_voltage','sensor.bms_3_cells_average_voltage']%}
              {% set cell_count = int(states('sensor.cells_per_module')) %}  {%
              for u in range(1,int(states('sensor.towers'))+1)%} 

              {% set modules = state_attr(sensors[u-1],'cell_voltages')%} | BMS
              {{u}} |{% for i in range(1,cell_count+1)%}Cell {{i}}|{%- endfor %}

              |:---|{% for i in range(1,cell_count+1) %}---:|{% endfor %}

              {% for m in modules %}{% set cells =  m['v'] %}|Module {{ m['m']
              }}|{% for v in cells %}{{ v }}|

              {%- endfor %}

              {% endfor %}

              {%- endfor %} {% endif %}
            title: Cell Voltages in mV
            grid_options:
              columns: full
              rows: auto
        column_span: 2
```
Cell voltages in V
```yaml
      - type: grid
        cards:
          - type: markdown
            style: |
              ha-card {
                width: 100%;
              }
            content: >
              {% set
              sensors=['sensor.bms_1_cells_average_voltage','sensor.bms_2_cells_average_voltage','sensor.bms_3_cells_average_voltage']%}
              {% set cell_count = int(states('sensor.cells_per_module')) %}  {%
              for u in range(1,int(states('sensor.towers'))+1)%} 

              {% set modules = state_attr(sensors[u-1],'cell_voltages')%} | BMS
              {{u}} |{% for i in range(1,cell_count+1)%}Cell {{i}}|{%- endfor %}

              |:---|{% for i in range(1,cell_count+1) %}---:|{% endfor %}

              {% for m in modules %}{% set cells =  m['v'] %}|Module {{ m['m']
              }}|{% for v in cells %}{{ '%.3f' | format(v/1000) }}|

              {%- endfor %}

              {% endfor %}

              {%- endfor %}
            title: Cell Voltages in V
            grid_options:
              columns: full
              rows: auto
        column_span: 2
```

![cell_temperatures](images/cell_temperatures.png?raw=true "cell_temperatures")

Cell temperatures
```yaml
      - type: grid
        cards:
          - type: markdown
            style: |
              ha-card {
                width: 100%;
              }
            content: >
              {% if states('sensor.bms_1_cells_average_temperature') | is_number
              %} {% set
              sensors=['sensor.bms_1_cells_average_temperature','sensor.bms_2_cells_average_temperature','sensor.bms_3_cells_average_temperature']%}
              {% set cell_count = int(int(states('sensor.cells_per_module')) /
              2) %}  {% for u in range(1,int(states('sensor.towers'))+1)%} 

              {% set modules = state_attr(sensors[u-1],'cell_temps')%} | BMS
              {{u}} |{% for i in range(1,cell_count+1)%}Cell
              {{i*2-1}}-{{i*2}}|{%- endfor %}

              |:---|{% for i in range(1,cell_count+1) %}---:|{% endfor %}

              {% for m in modules %}{% set cells =  m['t'] %}|Module {{ m['m']
              }}|{% for t in cells %}{{ t }}|

              {%- endfor %}

              {% endfor %}

              {%- endfor %}               {% endif %}
            title: Cell Temperatures in °C
            grid_options:
              columns: full
              rows: auto
        column_span: 2
```

Balancing totals per cell

![cell_balancing count](images/cell_balancing_count.png?raw=true "cell_balancing_count")

```yaml
      - type: grid
        cards:
          - type: markdown
            style: |
              ha-card {
                width: 100%;
              }
            content: >
              {% if states('sensor.bms_1_balancing_total') | is_number %} {% set
              sensors=['sensor.bms_1_balancing_total','sensor.bms_2_balancing_total','sensor.bms_3_balancing_total']%}
              {% set cell_count = int(states('sensor.cells_per_module')) %}  {%
              for u in range(1,int(states('sensor.towers'))+1)%} 

              {% set modules = state_attr(sensors[u-1],'total_cells')%} | BMS
              {{u}} |{% for i in range(1,cell_count+1)%}Cell {{i}}|{%- endfor %}

              |:---|{% for i in range(1,cell_count+1) %}---:|{% endfor %}

              {% for m in modules %}{% set cells =  m['bct'] %}|Module {{ m['m']
              }}|{% for v in cells %}{{ v }}|

              {%- endfor %}

              {% endfor %}

              {%- endfor %} {% endif %}
            title: Cell Balancing Totals
            grid_options:
              columns: full
              rows: auto
        column_span: 2
```

Cells currently balancing

![cell_balancing](images/cell_balancing.png?raw=true "cell_balancing")

```yaml
      - type: grid
        cards:
          - type: markdown
            style: |
              ha-card {
                width: 100%;
              }
            content: >
              {% if states('sensor.bms_1_cells_balancing') | is_number %} {% set
              sensors=['sensor.bms_1_cells_balancing','sensor.bms_2_cells_balancing','sensor.bms_3_cells_balancing']%}
              {% set cell_count = int(states('sensor.cells_per_module')) %}  {%
              for u in range(1,int(states('sensor.towers'))+1)%} 

              {% set modules = state_attr(sensors[u-1],'cell_balancing')%} | BMS
              {{u}} |{% for i in range(1,cell_count+1)%}Cell {{i}}|{%- endfor %}

              |:---|{% for i in range(1,cell_count+1) %}---:|{% endfor %}

              {% for m in modules %}{% set cells =  m['b'] %}|Module {{ m['m']
              }}|{% for b in cells %}{% if b == 1%}on{%else%}-{%endif%}|

              {%- endfor %}

              {% endfor %}

              {%- endfor %} {% endif %}
            title: Cells Balancing
            grid_options:
              columns: full
              rows: auto
        column_span: 2

```

## Example devices

![bmu](images/bmu.png?raw=true "bmu")

![bms](images/bms.png?raw=true "bms")

# Development

Read [AGENTS.md](AGENTS.md) first: it holds the rules of the project (compatibility, quality scale, tests) for people and AI agents. Python 3.14 (Home Assistant 2026.10+):

```bash
pip install -r requirements_test.txt -r requirements_lint.txt
pre-commit install   # optional: runs ruff, codespell and mypy before each commit
python -m pytest --cov=custom_components.byd_battery_box
ruff check . && ruff format --check . && codespell
mypy custom_components/byd_battery_box tests scripts
```

The tests simulate a battery (`tests/fake_byd.py`), no hardware is needed. `tests/test_devices.py` replays raw register dumps of real batteries from `tests/fixtures/devices/` and compares all entity states with `tests/fixtures/devices/expected/`.

**Adding a battery dump**

1. Create the dump, either
   - from a diagnostics file (issue): `python scripts/import_diagnostics.py <diagnostics.json> <model>_<towers>x<modules>` (redacts the serial numbers again and stops on readable text), or
   - directly (disable the integration first, the battery accepts only one connection):
     `python scripts/client_test.py <host> --dump tests/fixtures/devices/hvm_1x8.json`
2. Write the expected states: `BYD_UPDATE_EXPECTED=1 python -m pytest tests/test_devices.py`
3. Check the values in `tests/fixtures/devices/expected/<name>.json` against the diagnostics and the values from the BYD app, add a row to [Tested with real batteries](#tested-with-real-batteries) (a test checks that every dump is listed) and commit. `tests/test_compat.py` ensures that entity IDs, unique IDs and statistics of existing installations never change. `scripts/client_test.py <host>` reads all values of a real battery once.

CI blocks a pull request on lint, formatting, spelling, failing tests, coverage below 95 % (config flow 100 %), type errors, Bandit findings and the quality scale checks (`tests/test_quality_scale.py`). It runs the tests against the oldest supported Home Assistant (`hacs.json`) and the newest one supported by `pytest-homeassistant-custom-component` (`requirements_test.txt`), with the library versions of that release, plus a weekly scheduled run. An informational job imports and type checks the integration against the newest Home Assistant release.

# References

- https://github.com/redpomodoro/byd_battery_box - Original project (upstream)
- https://github.com/TimWeyand/byd_battery_box_visualization - Companion Lovelace visualization card
- https://github.com/sarnau/BYD-Battery-Box-Infos/blob/main/Read_Modbus.py
- https://github.com/christianh17/ioBroker.bydhvs/blob/master/docs/byd-hexstructure.md
- https://github.com/smarthomeNG/plugins/tree/develop/byd_bat
