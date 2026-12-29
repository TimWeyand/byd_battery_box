"""Tests for the BYD Battery Box integration.

The test helpers are imported from ``pytest_homeassistant``, the test package
of Home Assistant since 2026.11. The oldest supported Home Assistant (2026.10)
only has its predecessor ``pytest-homeassistant-custom-component``; its
modules are made available under the new name.
"""

import importlib
import importlib.util
import sys

if importlib.util.find_spec("pytest_homeassistant") is None:  # pragma: no cover
    for _name in ("", ".common", ".components", ".components.diagnostics", ".typing"):
        sys.modules[f"pytest_homeassistant{_name}"] = importlib.import_module(f"pytest_homeassistant_custom_component{_name}")
