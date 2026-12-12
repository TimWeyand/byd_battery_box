# BYD Battery Box - Home Assistant Custom Integration

## Project Overview

This is a **Home Assistant Custom Component** for monitoring BYD Battery Box energy storage systems (HVL, HVM, HVS, LVS, LVL series) via local **Modbus TCP** connection. It is distributed through the **Marketplace** (HACS, built into Home Assistant since 2026.11).

- **Domain:** `byd_battery_box`
- **Current Version:** `0.2.0` (defined in `custom_components/byd_battery_box/manifest.json`)
- **License:** Apache 2.0
- **Original Author:** @redpomodoro
- **Current Maintainer:** @TimWeyand
- **IoT Class:** Local Polling (no cloud dependency)
- **Repository:** https://github.com/TimWeyand/byd_battery_box (fork of `redpomodoro/byd_battery_box`)

## Tech Stack

| Component | Version / Details |
|---|---|
| Python | 3.13+ (tests of the newest HA: 3.14) |
| Home Assistant | >= 2025.10.0 (see `hacs.json`) |
| pymodbus | >= 3.11.2 (see `manifest.json`) |
| Communication | Modbus TCP, default port 8080 |
| Default Battery IP | 192.168.16.254 |

## Project Structure

```
byd_battery_box/
├── custom_components/byd_battery_box/   # Main integration code
│   ├── __init__.py                      # Setup/unload/migration of config entries
│   ├── config_flow.py                   # UI-based configuration flow
│   ├── const.py                         # Constants
│   ├── coordinator.py                   # DataUpdateCoordinator: polling, device info, actions
│   ├── entity.py                        # Base entity (unique_id, device, legacy entity_id)
│   ├── sensor.py                        # Sensor entity descriptions
│   ├── button.py                        # Button entity descriptions (log history, reset)
│   ├── diagnostics.py                   # Config entry diagnostics (host/serial redacted)
│   ├── icons.json                       # Entity icons (by translation_key)
│   ├── bydboxclient.py                  # Core Modbus client: data reading & decoding
│   ├── extmodbusclient.py               # Base Modbus TCP client (pymodbus wrapper)
│   ├── bydbox_const.py                  # Hardware constants, error/log code decoders
│   ├── manifest.json                    # HA integration metadata (version, requirements)
│   ├── quality_scale.yaml               # HA Quality Scale rule status (done / exempt)
│   └── translations/en.json, de.json    # UI strings, entity names, exception messages
├── tests/                               # pytest suite (simulated battery)
├── scripts/client_test.py               # Manual read of a real battery, --dump writes the raw registers (developer tool)
├── scripts/import_diagnostics.py        # Diagnostics file → test fixture (tests/fixtures/devices)
├── .github/
│   ├── workflows/ci.yaml                # All CI: lint, syntax, HACS, hassfest, mypy, version bump & release
│   ├── workflows/prerelease.yaml        # Manual beta (pre-release) of a branch
│   ├── ISSUE_TEMPLATE/battery_data.yml  # Issue form for diagnostics of new battery models (test data)
│   └── pull_request_template.md         # PR template incl. beta testing
├── images/                              # README screenshots (BMU, BMS, cells, balancing)
├── pyproject.toml                       # ruff + mypy configuration
├── hacs.json                            # HACS distribution config
├── README.md                            # User-facing documentation
├── LICENSE.md                           # Apache 2.0
└── .gitignore                           # Ignores: __pycache__, .DS_Store, .codegpt
```

## Architecture

### Data Flow

```
User Config (config_flow.py)
    → async_setup_entry (__init__.py) creates BydBoxCoordinator (coordinator.py)
        → first refresh: BydBoxClient.init_data() (static info), logs, BMS, BMU
          (failure → ConfigEntryNotReady, connection is closed)
        → every scan_interval: _async_update_data()
            → log data / BMS data when their own interval is due
            → BMU status (failure → UpdateFailed → entities unavailable)
    → Sensor/Button entities (CoordinatorEntity) read coordinator.data
```

### Backwards compatibility (must never break)

- Config entries of 0.1.x are migrated to minor version 2 with `legacy_ids: True`.
- Legacy entries keep unique_ids `bydb_<key>`, device identifiers `<name>_byd_bmu` / `<name>_byd_bms_<n>`
  and the entity_ids derived from the old entity names (`legacy_name` in the entity descriptions).
- Only the first configured box uses the legacy scheme; additional boxes use `bydb_<serial>_<key>`.
- Units and state classes of existing sensors must not change (long term statistics).
- The option `record_cell_details` (default on) controls whether the cell detail/log attributes are
  recorded (`BydBoxSensorUnrecordedDetails`). It must stay enabled by default: users analyze single cells.
- `tests/test_compat.py` guards all of this.
- Entity names come from `translations/*.json` (`entity.<platform>.<translation_key>.name`); keep en/de in sync
  (`tests/test_gold.py` checks it). German texts use Swiss spelling (no ß).

### Key Classes

| Class | File | Responsibility |
|---|---|---|
| `BydBoxCoordinator` | `coordinator.py` | Polling with three intervals, device info, identifier scheme, button actions, connection lifecycle |
| `BydBoxClient` | `bydboxclient.py` | Modbus communication: connects to battery, reads registers, decodes binary data, persists logs (HA independent) |
| `ExtModbusClient` | `extmodbusclient.py` | Base class: async Modbus TCP with retry logic, connection management, pymodbus compatibility |
| `BydBoxEntity` | `entity.py` | Base entity: has_entity_name, unique_id, device, legacy entity_id |
| `BydBoxSensor` | `sensor.py` | Measurement values, cell data as attributes, restores the cell voltage history |
| `BydBoxConnectionSensor` | `sensor.py` | Connection health metrics (quality, latency, failures) |
| `BydBoxButton` | `button.py` | Log history download and cell voltage history reset |
| `BydBoxConfigFlow` | `config_flow.py` | Validates input, reads the serial number (unique_id) |
| `ConnectionHealthMonitor` | `bydboxclient.py` | Latency measurement, triggered every 60 s by the coordinator |

### Update Intervals (configurable via config flow)

| Data Type | Default Interval | Description |
|---|---|---|
| BMU Status | 30 seconds | Core battery data (voltage, current, SOC, SOH, temperature, power) |
| BMS Status | 10 minutes | Per-tower detailed data (cell voltages, temperatures, balancing) |
| Log Data | 10 minutes | Event/error log entries |

### Modbus Register Layout

- **Unit ID 0 (BMU):** Registers 2000-2100 for hardware info, 100-200 for real-time status
- **Unit ID 1-3 (BMS):** Registers 100-300 for per-tower data (cell voltages, temperatures, balancing)
- **Logs:** Registers 8000+ for event log with binary-encoded entries

## Sensor Types

### BMU Sensors (defined in `sensor.py` → `BMU_SENSORS`)

Diagnostic: inverter, BMU/BMS versions, towers, modules, application, phase, errors, capacity, param table version, cells per module, temp sensors per module, timestamps, log entries.

Measurement: SOC (%), SOH (%), BMU temperature (C), cell temp min/max (C), cell voltage min/max (V), current (A), battery voltage (V), output voltage (V), power (W), charge/discharge total energy (kWh), efficiency (%).

### BMS Sensors (defined in `sensor.py` → `BMS_SENSORS`)

Per-tower (up to 3 towers; LVL: one BMS per battery): cell voltage min/max (V) with cell IDs, cell temp min/max (C) with cell IDs, SOC (%), SOH (%), current (A), battery/output voltage (V), charge/discharge total energy (kWh), efficiency (%), cells balancing count, warnings, errors, average cell voltage (V), average cell temperature (C), max/min history cell voltage (V), balancing totals, timestamps, last log.

### Button Types (defined in `button.py` → `BUTTONS`)

- `update_log_history_100/500/1000/2000` - Fetch historical log entries
- `reset_history_cell_voltage` - Reset cell voltage history tracking

## Configuration Parameters

| Parameter | Default | Validation |
|---|---|---|
| Name | "BYD Battery Box" | Optional |
| Host (IP) | - | Required, min 3 chars |
| Port | 8080 | Required, 1-65535 |
| Unit ID | 1 | Required |
| BMU Scan Interval | 30s | Min 10s |
| BMS Scan Interval | 600s (10min) | Min 60s |
| Log Scan Interval | 600s (10min) | Min 120s |

## Version Management

Version is tracked in **three files** (all automatically updated by CI):
- `custom_components/byd_battery_box/manifest.json` - primary source of truth
- `pyproject.toml` - for tooling (ruff, mypy)
- `CLAUDE.md` - this file

On every push to `main`, after all CI checks pass, the `release` job automatically:
1. Increments the patch version (last digit) in all three files. If the manifest version has no tag yet
   (set manually, e.g. `0.2.0` for a minor release), it is released as it is without a bump
2. Commits and tags the version bump (`v0.1.x`)
3. Creates a GitHub Release with a changelog of all commits since the last release

### Recursion Prevention (4 layers)

1. **GITHUB_TOKEN behavior** - Commits pushed by `github-actions[bot]` via `GITHUB_TOKEN` do NOT trigger new workflow runs (built-in GitHub protection)
2. **Commit message guard** - The release job skips if the commit message contains `[skip-version]` or `chore: bump version`
3. **Tag existence check** - Before bumping, checks if the target version tag already exists
4. **Commit tag check** - Checks if the current commit is already tagged with the current version

## CI/CD

All CI/CD is consolidated in a single workflow: `.github/workflows/ci.yaml`

### Jobs (on Pull Requests)

| Job | Blocking | Purpose |
|---|---|---|
| **Ruff Lint** | Yes | Syntax errors, undefined names, unused imports, code style (`pyproject.toml`) |
| **Python Syntax Check** | Yes | `py_compile` on all `.py` files |
| **HACS Validation** | Yes | Validates HACS metadata (`manifest.json`, `hacs.json`) |
| **Hassfest Validation** | Yes | Validates Home Assistant integration manifest |
| **Pytest (HA minimum / latest)** | Yes | Test suite with simulated battery, coverage >= 95 %, `mypy --strict`; oldest supported HA (`hacs.json`, Python 3.13) and newest HA of `pytest-homeassistant-custom-component` (`requirements_test.txt`, Python 3.14), libraries pinned by the HA `package_constraints.txt` of that release |
| **HA newest** | No | Newest HA release from PyPI (also before `pytest-homeassistant-custom-component` supports it): imports all modules and runs mypy, shows deprecations early |
| **Bandit Security Scan** | No | Security vulnerability scanning (`continue-on-error: true`) |

### Additional Job (on Push to main only)

| Job | Depends on | Purpose |
|---|---|---|
| **Version Bump & Release** | lint, syntax-check, tests, hacs-validation, hassfest | Bumps patch version, creates git tag, publishes GitHub Release with changelog |

CI also runs weekly (`schedule`, default branch) so a new Home Assistant release that breaks the integration is noticed without a commit.

### Dependabot

`.github/dependabot.yml`: weekly grouped PRs against `dev` for GitHub Actions and `requirements_test.txt`
(`pytest-homeassistant-custom-component` = one HA release per version, `mypy`). When raising the minimum HA version, update
`hacs.json`, README and the `minimum` entry of the test matrix in `ci.yaml` (version of `pytest-homeassistant-custom-component` for that HA release).

### Pre-releases (beta)

`.github/workflows/prerelease.yaml` (manual, Actions → Pre-release → Run workflow on a PR branch) runs the tests and publishes a
GitHub pre-release `<next version>b<n>` (e.g. `0.2.0b1`; the next version is the manifest version if it has no tag yet, otherwise the next patch). The version is only set in the tagged commit, the branch is unchanged.
Every PR should be tested as a beta by owners of other models before merging (see the PR template and README "Testing beta versions").
GitHub shows a `workflow_dispatch` workflow only once it exists on the default branch.

### Distribution

Since Home Assistant 2026.11 HACS is built in as **Marketplace** (same catalog and `hacs.json`); older versions use HACS.

### Important: Fork-specific Notes

This repo is a fork of `redpomodoro/byd_battery_box`. GitHub disables Actions on forks by default. To enable:
1. Go to https://github.com/TimWeyand/byd_battery_box/settings/actions
2. Select "Allow all actions and reusable workflows"
3. Save

### Running Checks Locally

```bash
# Lint
pip install ruff
ruff check custom_components/

# Auto-fix lint issues
ruff check --fix custom_components/

# Syntax check
python -m py_compile custom_components/byd_battery_box/*.py

# Type check (strict, blocking in CI; Python 3.14)
pip install -r requirements_test.txt
mypy custom_components/byd_battery_box
```

## Log Data Storage

Log data is persisted to `<config>/byd_battery_box/` (absolute path via `hass.config.path`):
- `byd_log.json` - Primary storage format
- `byd_log.csv` - Convenience export
- `byd.log` - Text log

Older versions stored the files in `custom_components/byd_battery_box/logs/` (wiped by Marketplace/HACS updates). On setup, existing files are moved once to the new folder.

## Tests

```bash
pip install -r requirements_test.txt
python -m pytest
```

- `tests/fake_byd.py` simulates the battery (HVM, 2 towers, 4 modules) at the pymodbus client level.
- `tests/test_devices.py` replays raw register dumps (`tests/fixtures/devices/*.json`, `ReplayBydDevice`) and compares all
  entity states with `tests/fixtures/devices/expected/` (update with `BYD_UPDATE_EXPECTED=1 python -m pytest tests/test_devices.py`,
  review the diff). Dumps come from `scripts/client_test.py <host> --dump <file>` or the `raw_registers` of the diagnostics
  (`BydBoxClient.get_raw_dump()`, key format see `BydBoxClient.raw_key()`). A change of the decoding shows up in these files.
  Diagnostics of users (issue template `battery_data.yml`) are added with `scripts/import_diagnostics.py <file> <model>_<towers>x<modules>`
  (redacts again, stops on readable text). Every dump must be listed in the README table "Tested with real batteries" (tested).
- Privacy: diagnostics and debug logs must never contain the host or serial numbers (BMU: info registers 0-9, towers: BMS status
  registers 34-43, see `redact_raw_registers()`); `test_diagnostics_contain_no_identifiers` checks it.
- `tests/test_compat.py` compares entity IDs, unique IDs, device identifiers, states, units and state classes with `tests/fixtures/legacy_registry.json`, generated from release 0.1.34. **This test must never be weakened**: existing installations have to keep their history and statistics.

## Development Notes

### Known Issues in Code

- ~~`config_flow.py:123-126` has a bug~~ — **FIXED**: `InvalidPort` and `InvalidHost` exception handlers now have correct error keys
- ~~README sensor tables are empty ("To come!")~~ — **FIXED**: All sensor tables populated
- `bydboxclient.py` — `get_log_list()` dict key renamed from duplicate `'data'` to `'hexdata'` for raw hex data

### Concurrency Safety

- `bydboxclient.py` uses a `ClientBusyLock` async context manager to prevent concurrent Modbus operations
- `coordinator.py` serializes updates with an `asyncio.Lock`
- The BYD battery pauses about every 100 s for about 10 s: it answers no request and accepts no connection,
  then resets the open connection. `ExtModbusClient` limits a request to `MODBUS_TIMEOUT` (3 s) itself
  (`_execute`), disables the retries of pymodbus and retries on a new connection (`_reconnect`); pymodbus gets
  `CONNECT_TIMEOUT` (15 s) so the connection waits for the end of the pause. A pymodbus timeout logs an error, so
  requests must not run into it (`test_silent_connection_with_real_pymodbus`)
- `BydBoxCoordinator.async_close()` stops the health timer and waits for a running read before closing the connection (BYD accepts only one connection)

### Binary Data Handling

- Modbus responses are decoded using custom binary parsing in `bydboxclient.py` and `bydbox_const.py`
- BMU/BMS log codes (0x00-0x7F) are mapped to human-readable descriptions
- Cell data is structured as nested arrays: modules -> cells -> voltages/temperatures

## References

- https://github.com/sarnau/BYD-Battery-Box-Infos/blob/main/Read_Modbus.py
- https://github.com/christianh17/ioBroker.bydhvs/blob/master/docs/byd-hexstructure.md
- https://github.com/smarthomeNG/plugins/tree/develop/byd_bat
