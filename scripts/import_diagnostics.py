"""Create a test fixture from a diagnostics file (maintainer tool).

Usage: python scripts/import_diagnostics.py <diagnostics.json> <name>

Writes tests/fixtures/devices/<name>.json from the ``raw_registers`` of the
diagnostics (version 0.2.0b2 or newer). Serial numbers are redacted again (older
betas did not redact the tower serial) and the result is checked for readable
text that could identify the battery. Then write the expected states:

    BYD_UPDATE_EXPECTED=1 python -m pytest tests/test_devices.py

Naming: <model>_<towers>x<modules>, lower case, e.g. hvs_2x4 or lvl_8x1.
"""

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, ROOT)

from custom_components.byd_battery_box.bydboxclient import redact_raw_registers  # noqa: E402


def _text(registers: list[int]) -> str:
    return b"".join(r.to_bytes(2, "big") for r in registers).decode("latin1")


def main(source: str, name: str) -> None:
    with open(source, encoding="utf-8") as file:
        diagnostics = json.load(file)
    dump = diagnostics.get("data", diagnostics).get("raw_registers")
    if not dump or "registers" not in dump:
        sys.exit("No raw_registers in the file: diagnostics of version 0.2.0b2 or newer are needed")

    # redact again with the current rules
    dump["registers"] = redact_raw_registers(dump["registers"])

    suspicious = [
        f"{key}: {match.group()}"
        for key, registers in dump["registers"].items()
        for match in re.finditer(r"[A-Za-z0-9]{6,}", _text(registers))
        if "XXXX" not in match.group()
    ]
    if suspicious:
        sys.exit("Readable text found, check before adding:\n" + "\n".join(suspicious))

    target = os.path.join(ROOT, "tests", "fixtures", "devices", f"{name}.json")
    with open(target, "w", encoding="utf-8") as file:
        json.dump(dump, file, indent=1)
        file.write("\n")
    print(f"{target}: {dump.get('model')}, {dump.get('towers')} tower(s), {dump.get('modules')} modules")  # noqa: T201
    print("Next: BYD_UPDATE_EXPECTED=1 python -m pytest tests/test_devices.py")  # noqa: T201


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
