"""Print the requirements of the Modbus integration of the installed Home Assistant.

The integration uses the shared Modbus connection of Home Assistant
(modbus-connection, tmodbus). Home Assistant installs these requirements with
the Modbus integration, so CI installs them in the same versions.
"""

import importlib.util
import json
import pathlib

spec = importlib.util.find_spec("homeassistant")
assert spec is not None and spec.submodule_search_locations, "Home Assistant is not installed"
manifest = pathlib.Path(spec.submodule_search_locations[0], "components", "modbus", "manifest.json")
print(" ".join(json.loads(manifest.read_text(encoding="utf-8"))["requirements"]))  # noqa: T201
