# Guide for contributors and coding agents

This file is for anyone changing this repository, people and AI agents alike.
It states the rules of the project and the knowledge that is not obvious from
the code. `CLAUDE.md` only includes this file.

## What this is

A Home Assistant custom integration for BYD Battery Box storage systems (HVS,
HVM, HVL, LVS, LVL, also the Premium variants) over the local **Modbus TCP**
interface of the BMU (port 8080). It is distributed through the
**Marketplace** (HACS, built into Home Assistant since 2026.11). The version is
kept in `custom_components/byd_battery_box/manifest.json` (and
`pyproject.toml`), the minimum Home Assistant version in `hacs.json`.

| File | Role |
|---|---|
| `__init__.py` | setup, unload, migration of config entries (0.1.x → version 2: unique IDs and device identifiers to the serial number), move of the old log folder |
| `coordinator.py` | `BydBoxCoordinator`: one update per interval (BMU every `scan_interval`, BMS and log data on their own intervals), device info and identifiers, button actions, health check every 60 s, closing the connection; the setup reads only the BMU, towers and logs follow in a background task |
| `bydboxclient.py` | `BydBoxClient`: reads and decodes the registers, stores the log, raw register dump for diagnostics; **no Home Assistant imports** (also used by `scripts/`) |
| `extmodbusclient.py` | `ExtModbusClient`: requests through a `ModbusUnit` of modbus-connection with retries for the pauses of the battery, conversion helpers; no Home Assistant imports |
| `bydbox_const.py` | hardware constants, log codes, warning and error bits |
| `config_flow.py` | setup (reads the serial number as unique ID), options, reconfiguration |
| `sensor.py`, `button.py`, `entity.py` | entities and their descriptions |
| `diagnostics.py` | diagnostics with host and serial numbers redacted, incl. the raw registers |
| `quality_scale.yaml` | the status of every rule of the integration quality scale |
| `translations/*.json`, `icons.json` | texts (`en.json` is the source) and icons |

## Rules

1. **No breaking changes.** Entity IDs, device IDs, device names, units,
   state classes and history of existing installations must stay: users
   reference entity IDs in dashboards and automations. Every entry uses
   unique IDs `bydb_<serial>_<key>` and devices `<serial>_byd_bmu` /
   `<serial>_byd_bms_<n>`; new entities get their entity ID from the device
   and entity name. Entries of 0.1.x (`legacy_ids: True`, unique IDs
   `bydb_<key>`, devices `<name>_byd_bmu`) are migrated on the first start
   with a connection (the serial number is needed) to config entry version 2
   (`legacy_devices: True`: device names without the title, log in the main
   log folder); version 2 keeps older releases from loading them.
   The option `record_cell_details` stays enabled by
   default: users analyze single cells. `tests/test_compat.py` guards this
   with the entities of release 0.1.34 (`tests/fixtures/legacy_registry.json`).
   Never loosen it; add to it.
2. **Supported Home Assistant versions** are those from `hacs.json` to the
   newest release. Code must work on all of them. When Home Assistant
   deprecates an API, use a way that works on the oldest and the newest
   version, e.g. device info built as a dict instead of reading
   `DeviceInfo` (a dataclass since 2026.12). Raising the minimum is a
   decision of its own (release notes, README, `hacs.json`, CI matrix).
3. **One change per commit**, with a message that says what was wrong and why
   the change is right. One fix or feature per branch and pull request
   (against `dev`). Every bug fix and feature comes with a test that fails
   without it; run that check before committing.
4. **Tests are quality assurance, not an obstacle.** When a test fails, first
   find out whether the code or the test is wrong. Change an expectation only
   when the behaviour changed on purpose, and say so in the commit message
   (e.g. `tests/fixtures/devices/expected/*.json` after a decoding fix). Never
   delete, skip or weaken a test to get a green run.
5. **Cover the edge cases**, not only the happy path. Think about, and test
   where it applies:
   - the battery not answering, answering late, resetting the connection,
     refusing a second connection, going offline during an update;
   - Modbus error responses, short or empty register blocks, unknown codes,
     values out of range (e.g. cell voltages above 5 V);
   - HV and LV batteries, one to three towers (LVL: one BMS per battery),
     different module counts, firmware versions, inverters;
   - the first update failing; recovery after an outage; reload, reconfigure
     and removal; several boxes; upgrades from 0.1.x;
   - limits of settings (just below, at and above them);
   - time zones and frozen time for timestamps.
6. **Languages.** English in code, comments, docstrings, commit messages,
   README and other documents. User-facing texts go into
   `translations/en.json`; English (`en`) and German (`de`) are required and
   must have the same keys (`tests/test_gold.py`). Other languages are
   welcome when contributed.
7. **Spare the battery.** The BMU accepts only **one** Modbus TCP connection.
   Use the shared connection of Home Assistant (`modbus.async_get_unit` in the
   coordinator, `async_get_temporary_unit` in the config flow), never open a
   second one; it is closed after every update and health check. Keep the
   minimum intervals (BMU 10 s, BMS 60 s, log 120 s).
   The inverter talks to the BMU on its own interface (CAN/RS485); do not add
   anything that writes to the battery other than the request registers below
   (`0x0550`, `0x05A0` and the switch to the second round in `0x0100`).
8. **Quality scale.** The integration meets the
   [integration quality scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/)
   up to platinum. `quality_scale.yaml` lists every rule as `done` or `exempt`
   with a reason; `todo` is not allowed. `tests/test_quality_scale.py` checks
   the list and every rule that can be checked in code; CI enforces test
   coverage (≥ 95 %, config flow 100 %) and strict typing. Keep it true when
   you change things: a new platform needs `PARALLEL_UPDATES`, a new entity a
   translation key (en/de) and an icon in `icons.json`, a new exception for the
   user a translation in `exceptions`, a new setting a README entry.
9. **Home Assistant integration practices.** Follow the
   `ha-integration-dev` skill of
   [aurora-smart-home](https://github.com/tonylofgren/aurora-smart-home)
   (`ha-integration-dev/SKILL.md`, its pre-completion checklist) for every
   change; the rules of this file take precedence. Deliberate deviation:
   `bydboxclient.py` uses `datetime.now().astimezone()` instead of `dt_util`,
   because it has no Home Assistant imports (`tests/test_phase0.py` checks
   that the timestamps are timezone aware). The attribute `log` of the
   sensor "Log entries" holds `ts` as a datetime (as in 0.1.34, templates
   use it); Home Assistant serializes it to ISO 8601.
10. **Documentation follows the code** in the same change: README (settings,
    defaults and limits, entities, the table "Tested with real batteries"),
    translations, `quality_scale.yaml` and this file when a rule or a piece of
    knowledge changes.
11. **Security and privacy.** No secrets in the repository. Diagnostics and
    logs end up in public bug reports: they never contain the host or a
    serial number (BMU: info registers 0–9, towers: BMS status registers
    34–43, see `redact_raw_registers()`); only the first four characters
    (the model prefix) stay. `test_diagnostics_contain_no_identifiers` checks
    it. Log at debug level what only helps debugging; a warning must be
    actionable and not repeat on every update (`FAILURES_BEFORE_WARNING`).
    Bandit runs in CI.

## Knowledge about the battery

- **Protocol:** Modbus RTU frames over TCP (framer `rtu`, with CRC, no
  MBAP header), port 8080, unit ID 1. Default address of the BMU:
  192.168.16.254.
- **Registers** (holding registers, see `bydboxclient.py`):
  - `0x0000` × 20: info (BMU serial in 0–9 as ASCII, firmware versions,
    towers/modules, application, phase); `0x0000` × 1 is the health check;
  - `0x0010` × 2: inverter and battery type;
  - `0x0500` × 21: BMU status (SOC, voltages, current, temperatures, energy);
  - **BMS status of a tower:** write `[bms_id, 0x8100]` to `0x0550`, poll
    `0x0551` until `0x8801` (ready), then read `0x0558` × 65 four times (the
    first register of each part is a length);
    The cells (voltages from register 49, balancing flags one bit per cell
    in registers 7–14) and temperature sensors (two per register from 180)
    of all modules follow each other: 16 cells and 8 sensors per module for
    HVM, LVS and LVL, 32 cells and 12 sensors for HVS. One round holds 128
    cells; for more (HVS with 5 modules) write `DEBUG` (`[0x4445, 0x4255,
    0x4700]`) to `0x0100`, then request the tower again and read two parts:
    cells 129+ from register 49, their balancing flags in 7–14 (the sequence
    of BYD's tool, as in ioBroker.bydhvs; the raw dump stores it as
    `bms<n>r2/…`). If that fails, only the first 128 cells are shown.
    Before 0.3.0b2 HVS cells were assigned as 16 per module: the entry key
    `cell_layout` (2) marks a history of the current layout, an HVS history
    without it is dropped once on restore;
  - **log entries:** the same with `0x05A0` / `0x05A1` / `0x05A8` (unit 0 =
    BMU, 1–3 = BMS), five parts, 20 entries of 15 registers.
- **Battery type** from the serial prefix: `P03…`/`E0P3…` HV (modules in
  series, max. 3 towers), `P02…`/`P011…` LV (modules in parallel).
- **Connection:** Modbus RTU over TCP is a serial line on a socket for
  modbus-connection: `ModbusSerialParams(device="socket://host:8080",
  framer="rtu", baudrate=115200)` (`modbus_params()`), the form Home
  Assistant shares RTU over TCP in. The library connects with the first
  request; `ModbusTimeoutError` means no answer (request or connection
  attempt), `ModbusConnectionError` refused or lost.
- **Pause every ~100 s:** the BMU stops answering for about 10–20 s, ignores
  connection requests during that time and then resets the open connection.
  The unit gets `MODBUS_TIMEOUT` (3 s) for requests and connection attempts.
  After a timeout `ExtModbusClient` drops the connection and repeats the
  request on a new one for up to `RECONNECT_WINDOW` (30 s); refused
  connections and error responses are repeated `retries` times, one
  connection attempt every `RECONNECT_ATTEMPT` (2 s). The latency
  measurement (health check) makes a single attempt
  (`wait_out_pause=False`): a pause is no latency and must not hold up the
  next update. tmodbus logs a reset
  connection as error, so the coordinator closes the connection after every
  update: a closed connection cannot be reset. Nothing above debug level is
  logged for a pause (`test_silent_connection_with_real_library`,
  `test_ignored_connection_requests_with_real_library`,
  `test_connection_closed_after_each_update`).
- The BMS answers the request registers late now and then (`_wait_for_response`
  times out); a tower is retried once, repeated failures are reported once.
  A tower that still fails does not stop the others (LVL: up to 8 BMS); the
  next update reads it once more alone (`failed_bms_ids`), then it waits for
  the next round of all towers, which follows the interval in any case. Two
  failed towers in a row (each costs about 11 s) and a lost connection end
  the round; the remaining towers get the retry.
- Tower values come from the BMS status: when a tower was not read for
  `TOWER_STALE_INTERVALS` (3) BMS intervals, these entities are unavailable
  (`tower_status` of the entity description; the time of the last read,
  the cell voltage history and the log values stay available).
- **Log code 21** ("Events additional info") holds cell IDs, not values:
  bytes 17/18 max/min voltage cell, 19/20 max/min temperature cell.
- Log entries are stored in `<config>/byd_battery_box/` (`byd_log.json`,
  `byd_log.csv`; a `byd.log` of old versions is only moved). Older versions
  stored them in the integration folder, which Marketplace updates wipe;
  they are moved once on setup.
- Record new test data from real batteries (diagnostics `raw_registers` or
  `scripts/client_test.py --dump`); never invent register values.

## Testing

```bash
pip install -r requirements_test.txt -r requirements_lint.txt
python -m pytest --cov=custom_components.byd_battery_box --cov-fail-under=95
mypy custom_components/byd_battery_box tests scripts
ruff check . && ruff format --check . && codespell
pre-commit install   # runs these checks before each commit
```

- `tests/fake_byd.py` simulates the battery (HVM, 2 towers, 4 modules) at the
  level of the `ModbusConnection` of modbus-connection (also the one inside
  Home Assistant, so its connection sharing is tested);
  `tests/test_client.py` also runs the real library (tmodbus) against local
  servers that behave like the battery in its pause.
- `tests/test_log_history.py` downloads the log history from pages recorded
  on a real BMU (`tests/fixtures/log_history_bmu.json`, five pages of 20
  entries) with the time frozen at the recording (the log keeps 30 days).
- `tests/test_devices.py` replays raw register dumps of real batteries
  (`tests/fixtures/devices/*.json`, `ReplayBydDevice`) and compares all entity
  states with `tests/fixtures/devices/expected/` (update with
  `BYD_UPDATE_EXPECTED=1 python -m pytest tests/test_devices.py` and review
  the diff). Diagnostics of users (issue template `battery_data.yml`) are
  added with `scripts/import_diagnostics.py <file> <model>_<towers>x<modules>`
  (redacts again); every dump is listed in the README table.
- Test helpers come from `pytest_homeassistant` (the test package of Home
  Assistant since 2026.11, same version as Home Assistant). The oldest
  supported Home Assistant only has its predecessor
  `pytest-homeassistant-custom-component`, which `tests/__init__.py` maps to
  the new name; drop it when the minimum is 2026.11 or newer. Keep
  `requirements_test.txt` at the newest Home Assistant; the CI job "HA newest"
  imports and type checks against the newest release on PyPI.
- Before a release, test a beta on real hardware (README "Testing beta
  versions", pull request template).

## CI and releases

`.github/workflows/ci.yaml`, all jobs blocking unless noted:

| Job | Checks |
|---|---|
| Lint, format & spelling | `ruff check`, `ruff format --check`, `codespell`, JSON files parse |
| Python Syntax Check | `compileall` of integration, tests and scripts |
| Pytest (HA minimum / latest) | tests incl. `test_quality_scale.py`, coverage ≥ 95 %, config flow 100 %, `mypy --strict` of integration, tests and scripts; oldest supported HA (`pytest-homeassistant-custom-component`) and newest HA (`pytest-homeassistant`, Python 3.14), libraries pinned by that release's `package_constraints.txt` and its Modbus integration (`scripts/modbus_requirements.py`) |
| HA newest (informational) | newest HA from PyPI: import all modules, mypy |
| HACS / Hassfest Validation | Marketplace and manifest metadata |
| Bandit Security Scan | medium and high findings fail |
| Version Bump & Release | push to `main` only: tags the manifest version (or the next patch) and publishes a release with the changelog |

- CI also runs weekly, so a new Home Assistant release that breaks the
  integration shows up without a commit.
- Keep the versions in `requirements_test.txt`, `requirements_lint.txt` and
  the workflows current. When raising the minimum Home Assistant version,
  update `hacs.json`, README and the `minimum` entry of the test matrix.
- Betas: `.github/workflows/prerelease.yaml` (Actions → Pre-release, on a
  branch) or a tag `<version>b<n>` on a commit that sets that version in
  `manifest.json` and `pyproject.toml`. A branch with a beta version is never
  merged into `dev`.

## References

- [Integration quality scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/) and its rules
- [Home Assistant developer documentation](https://developers.home-assistant.io/)
- [Marketplace documentation](https://contributors.home-assistant.io/marketplace/)
- `ha-integration-dev` skill of [aurora-smart-home](https://github.com/tonylofgren/aurora-smart-home)
- BYD protocol: [sarnau/BYD-Battery-Box-Infos](https://github.com/sarnau/BYD-Battery-Box-Infos/blob/main/Read_Modbus.py),
  [ioBroker.bydhvs](https://github.com/christianh17/ioBroker.bydhvs/blob/master/docs/byd-hexstructure.md),
  [smarthomeNG byd_bat](https://github.com/smarthomeNG/plugins/tree/develop/byd_bat)
