"""Read all data from a BYD Battery Box once and print it (developer tool).

Usage: python scripts/client_test.py <host> [port] [unit_id]
Requires the test requirements (Home Assistant + pymodbus) to be installed.
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from custom_components.byd_battery_box.bydboxclient import BydBoxClient  # noqa: E402


async def main(host: str, port: int, unit_id: int) -> None:
    client = BydBoxClient(host, port, unit_id, 30)
    try:
        await client.init_data()
        await client.update_bmu_status_data()
        await client.update_all_bms_status_data()
    finally:
        client.close()

    for k, v in client.data.items():
        print(f"{k} {v}")  # noqa: T201


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    asyncio.run(main(args[0], int(args[1]) if len(args) > 1 else 8080, int(args[2]) if len(args) > 2 else 1))
