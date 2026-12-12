"""Read all data from a BYD Battery Box once and print it (developer tool).

Usage: python scripts/client_test.py <host> [port] [unit_id] [--dump FILE] [--no-redact]

--dump FILE   also write the raw Modbus registers to FILE (JSON), e.g. as test
              fixture for tests/fixtures/devices/. The serial number is redacted
              unless --no-redact is given.

Stop the integration in Home Assistant first (disable the config entry): the
battery accepts only one connection.
Requires the test requirements (Home Assistant + modbus-connection) to be installed.
"""

import argparse
import asyncio
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from custom_components.byd_battery_box.bydboxclient import BydBoxClient  # noqa: E402
from custom_components.byd_battery_box.const import MODBUS_TIMEOUT  # noqa: E402


async def main(args: argparse.Namespace) -> None:
    with tempfile.TemporaryDirectory() as log_path:
        # without a unit of Home Assistant the client opens its own connection
        client = BydBoxClient(args.host, args.port, args.unit_id, MODBUS_TIMEOUT, log_path=log_path)
        try:
            if not await client.init_data():
                sys.exit("Reading the battery information failed")
            await client.update_bmu_status_data()
            await client.update_all_bms_status_data()
            await client.update_all_log_data()
        finally:
            await client.close()

    for k, v in client.data.items():
        print(f"{k} {v}")  # noqa: T201

    if args.dump:
        with open(args.dump, "w", encoding="utf-8") as file:
            json.dump(client.get_raw_dump(redact=not args.no_redact), file, indent=1)
            file.write("\n")
        print(f"raw registers written to {args.dump}")  # noqa: T201


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("host")
    parser.add_argument("port", nargs="?", type=int, default=8080)
    parser.add_argument("unit_id", nargs="?", type=int, default=1)
    parser.add_argument("--dump", metavar="FILE", help="write the raw registers to FILE (JSON)")
    parser.add_argument("--no-redact", action="store_true", help="keep the serial number in the dump")
    asyncio.run(main(parser.parse_args()))
