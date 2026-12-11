[![CI](https://github.com/TimWeyand/byd_battery_box/actions/workflows/ci.yaml/badge.svg)](https://github.com/TimWeyand/byd_battery_box/actions/workflows/ci.yaml)
[![GitHub Release](https://img.shields.io/github/v/release/TimWeyand/byd_battery_box)](https://github.com/TimWeyand/byd_battery_box/releases/latest)
[![HACS](https://img.shields.io/badge/HACS-Default-orange.svg)](https://hacs.xyz/)
[![License](https://img.shields.io/github/license/TimWeyand/byd_battery_box)](LICENSE.md)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2025.9%2B-blue.svg)](https://www.home-assistant.io/)
[![GitHub Issues](https://img.shields.io/github/issues/TimWeyand/byd_battery_box)](https://github.com/TimWeyand/byd_battery_box/issues)

# byd_battery_box
Home assistant Custom Component for reading data from BYD Battery Box system series like HVL, HVM, HVS, LVS. This integration uses a local modbus connection.

> [!NOTE]
> This is a fork of [redpomodoro/byd_battery_box](https://github.com/redpomodoro/byd_battery_box). This fork has diverged from the original project and includes additional features, bug fixes, and improvements that are not available upstream.

> [!CAUTION]
> This is a work in progress project - it is still in early development stage, so there are still breaking changes possible.
>
> This is an unofficial implementation and not supported by BYD. It might stop working at any point in time.
> You are using this module (and it's prerequisites/dependencies) at your own risk. Not me neither any of contributors to this or any prerequired/dependency project are responsible for damage in any kind caused by this project or any of its prerequsites/dependencies.

> [!IMPORTANT]
> The battery must be connected by LAN cable as the wireless connection disables itself after a timeout. The default IP address of the BYD battery is 192.168.16.254. Later firmware versions seem to support DHCP and will use the assigned IP address. In the later case you will need to look up the address. Depending on your network configuration a static route might be added.  You can test connectivity to the battery in the browser by using the batteries address for example http://192.168.16.254 and should get a login page. 

> [!IMPORTANT]
> Note using other applications connecting to battery simulatousnely might give unexpected results. 

# Installation

## HACS (recommended) 

This card is available in [HACS](https://hacs.xyz/) (Home Assistant Community Store).

<small>*HACS is a third party community store and is not included in Home Assistant out of the box.*</small>

[![Open your Home Assistant instance and open this repository in HACS (Integration).](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TimWeyand&repository=byd_battery_box&category=integration)

## Manual install

1. Download and copy Installation to your home-assistant config/custom_components folder.

2. After reboot of Home-Assistant, this integration can be configured through the integration setup UI.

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

## Multiple battery boxes

Several battery boxes can be added. The first box keeps the entity IDs used in this documentation (e.g. `sensor.state_of_charge`). Additional boxes get entity IDs prefixed with their entry name and device (e.g. `sensor.garage_battery_management_unit_state_of_charge`).

## Upgrading from 0.1.x

Existing installations are migrated automatically. Entity IDs, unique IDs and therefore the history and long term statistics are preserved. The displayed (friendly) names of the entities now include the device name, e.g. *Battery Management Unit State of charge*; names you customized are kept.

# Removal

1. Go to **Settings → Devices & services → BYD Battery Box**, open the menu of the entry and select **Delete**.
2. Optionally uninstall the integration in HACS (or delete `custom_components/byd_battery_box`) and restart Home Assistant.
3. Optionally delete the stored log files in `/config/byd_battery_box`.

# Data Updates
The key BMU Status data will by default refreshed 30 seconds. 

Detailed BMS data will be refreshed by default every 10 minutes.

# Log data
The log data is by default updated every 10 minutes. Log data is stored in the /config/byd_battery_box folder (older versions used /config/custom_components/byd_battery_box/logs, existing files are moved automatically). The integration uses the json file for storage and for convenience a CSV file is being stored as well.

Use the buttons on the devices to retrieve additional log history, during the update all other data updates will be suspended. The integration writes warnings into log to see progress of the updates.


# Supported devices

| Series | Type | Status |
|---|---|---|
| Battery-Box Premium HVS / HVM | HV | Supported, cell voltages and temperatures per module |
| Battery-Box Premium HVL | HV | Basic data (no cell details) |
| Battery-Box Premium LVS | LV | Supported |
| Battery-Box LV Flex / LVL | LV | Basic data, may report an unknown battery type |

Up to 3 towers (BMS) are supported per BMU. The BMU must be reachable via LAN (Modbus TCP, default port 8080).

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

- Only one Modbus connection is accepted by the battery. Other tools (BYD Be Connect, other integrations) connected at the same time cause read errors.
- The number of towers is read when the integration starts. After adding or removing a tower, reload the integration; devices of removed towers can then be deleted on the device page.
- While a log history download (buttons) is running, all other updates are paused.
- Log files keep the entries of the last 30 days.
- `Last latency` / `Average latency` report the measured value in seconds although the unit is ms (kept for compatibility with existing statistics).

# Troubleshooting

- **Cannot connect**: check that `http://<battery-ip>` opens the login page of the battery and that no other application is connected via Modbus.
- **Entities unavailable**: the BMU could not be read. The integration retries with every scan interval and logs one message when the connection is lost and one when it is restored.
- **Debug logging**: add the following to `configuration.yaml` or enable debug logging on the integration page:
  ```yaml
  logger:
    logs:
      custom_components.byd_battery_box: debug
  ```
- **Diagnostics**: download them on the integration page (⋮ → Download diagnostics) and attach them to an issue. Host and serial number are redacted.
- **Changed IP address**: use **Reconfigure** on the integration entry, the entities and their history are kept.

# Usage

> FAQ: Why isn’t the dashboard under custom_components?
> The dashboard is a Lovelace frontend plugin (HACS category "plugin"). Frontend resources are JavaScript files, not Python integrations. Therefore it correctly lives under `byd_battery_box_dashboard/` and will be installed by HACS into `/www/community/byd_battery_box_dashboard/`.


### Battery Management Unit (BMU)

#### Sensors
| Entity | Description | Unit |
| --- | --- | --- |
| State of charge | Battery state of charge | % |
| State of health | Battery state of health | % |
| BMU temperature | BMU board temperature | °C |
| BMU cell temperature max | Highest cell temperature across all towers | °C |
| BMU cell temperature min | Lowest cell temperature across all towers | °C |
| BMU cell voltage max | Highest cell voltage across all towers | V |
| BMU cell voltage min | Lowest cell voltage across all towers | V |
| BMU current | Battery current (positive = charging) | A |
| BMU battery voltage | Battery bus voltage | V |
| BMU output voltage | Output voltage to inverter | V |
| BMU power | Current power (positive = charging) | W |
| Charge total energy | Lifetime total energy charged | kWh |
| Discharge total energy | Lifetime total energy discharged | kWh |
| Efficiency | Charge/discharge efficiency | % |

#### Diagnostic
| Entity | Description |
| --- | --- |
| Inverter | Connected inverter model |
| BMU version | BMU firmware version |
| BMU version A / B | BMU firmware version per slot |
| BMS version | BMS firmware version |
| Towers | Number of battery towers |
| Modules | Number of modules per tower |
| Application | Application type |
| Phase | Connection phase |
| Errors | Current error codes |
| Total capacity | Total battery capacity (kWh) |
| Param table version | Parameter table version |
| Cells per module | Number of cells per module |
| Temperature sensors per module | Number of temperature sensors per module |
| Updated | Last data update timestamp |
| BMU last log | Last BMU log entry |
| Log entries | Total log entries (with log list as attribute) |

### Battery Management System (BMS, per tower)

#### Sensors
| Entity | Description | Unit |
| --- | --- | --- |
| Cell voltage max / min | Highest/lowest cell voltage in tower | V |
| Cell voltage max/min number | Cell ID with highest/lowest voltage | - |
| Cell temperature max / min | Highest/lowest cell temperature in tower | °C |
| Cell temperature max/min number | Cell ID with highest/lowest temperature | - |
| State of charge | Tower SOC | % |
| State of health | Tower SOH | % |
| Current | Tower current | A |
| Battery voltage | Tower battery voltage | V |
| Output voltage | Tower output voltage | V |
| Charge total energy | Tower lifetime charge energy | kWh |
| Discharge total energy | Tower lifetime discharge energy | kWh |
| Efficiency | Tower charge/discharge efficiency | % |
| Cells balancing | Number of cells currently balancing | - |
| Cells average voltage | Average cell voltage | V |
| Cells average temperature | Average cell temperature | °C |
| Max/Min history cell voltage | Historical max/min cell voltage | V |
| Balancing total | Total balancing events | - |

#### Diagnostic
| Entity | Description |
| --- | --- |
| Warnings | Current warning codes |
| Errors | Current error codes |
| Updated | Last BMS data update timestamp |
| Last log | Last BMS log entry |

### Connection Health Monitoring

| Entity | Description | Unit |
| --- | --- | --- |
| Connection Quality | Modbus connection success rate | % |
| Last Latency | Last measured Modbus round-trip time | ms |
| Average Latency | Average Modbus round-trip time | ms |
| Consecutive Failures | Number of consecutive connection failures | - |
| Connection Health | Overall connection health status | - |


### BYD Battery Box Visualization (Lovelace Card)

For a rich, interactive dashboard experience, check out the companion Lovelace card: [BYD Battery Box Visualization](https://github.com/TimWeyand/byd_battery_box_visualization)

![BYD Battery Box Visualization Preview](https://raw.githubusercontent.com/TimWeyand/byd_battery_box_visualization/main/images/preview.png "BYD Battery Box Visualization")

Features:
- Visualize modules and cells with current, min/max voltages and temperatures
- Per-cell voltage bars with balancing indicators
- SOC bar with animated charge/discharge status
- Support for up to 3 battery towers
- Toggle between voltage (mV) and temperature view
- Interactive tooltips on hover/click
- Install via HACS as a Frontend/Lovelace plugin

[![Open your Home Assistant instance and open this repository in HACS (Frontend/Lovelace).](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=TimWeyand&repository=byd_battery_box_visualization&category=frontend)

---

### Markdown Cards

![log](images/log.png?raw=true "log")
```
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

Voltages Table in mV
```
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
Voltages Table in V
```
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

Temperatures Table
```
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

![cell_balancing count](images/cell_balancing_count.png?raw=true "cell_balancing_count")

```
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

![cell_balancing](images/cell_balancing.png?raw=true "cell_balancing")

```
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


# Example Devices
![bmu](images/bmu.png?raw=true "bmu")

![bms](images/bms.png?raw=true "bms")


# References
- https://github.com/redpomodoro/byd_battery_box - Original project (upstream)
- https://github.com/TimWeyand/byd_battery_box_visualization - Companion Lovelace visualization card
- https://github.com/sarnau/BYD-Battery-Box-Infos/blob/main/Read_Modbus.py
- https://github.com/christianh17/ioBroker.bydhvs/blob/master/docs/byd-hexstructure.md
- https://github.com/smarthomeNG/plugins/tree/develop/byd_bat
