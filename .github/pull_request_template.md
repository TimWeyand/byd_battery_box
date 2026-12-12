## What

<!-- What was changed? -->

## Why

<!-- Why was it changed? -->

## Compatibility

<!-- Entity IDs, unique IDs, units and state classes must not change (history and statistics). -->

## Beta testing

Pre-release: <!-- e.g. 0.2.0b1, created via Actions → Pre-release → Run workflow (this branch) -->

Tested with:

| Tester | Battery model | Towers / modules | Home Assistant | Result |
|---|---|---|---|---|
| | | | | |

Testers with other models (HVS, LVS, HVL, several towers or boxes) are welcome, see "Testing beta versions" in the README.

## Checklist

- [ ] Rules of [AGENTS.md](../AGENTS.md) followed (one change, a test that fails without it, edge cases)
- [ ] Tests pass (`python -m pytest`), `tests/test_compat.py` unchanged
- [ ] `quality_scale.yaml` still true (`tests/test_quality_scale.py`)
- [ ] README and translations (en/de) updated
- [ ] Pre-release created and tested on real hardware
