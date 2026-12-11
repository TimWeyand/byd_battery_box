"""Fixtures for BYD Battery Box tests."""

from __future__ import annotations

import importlib
from collections.abc import Generator
from unittest.mock import patch

import pytest

import custom_components.byd_battery_box.bydboxclient  # noqa: F401

from . import fake_byd


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading custom integrations in all tests."""


@pytest.fixture(autouse=True)
def isolated_config_dir(hass, tmp_path):  # noqa: ANN001, ANN201
    """Write log files to a per test config directory."""
    hass.config.config_dir = str(tmp_path)


@pytest.fixture(autouse=True)
def fake_device() -> Generator[fake_byd.FakeBydDevice]:
    """Replace the Modbus TCP client with the simulated battery."""
    fake_byd.DEVICE = fake_byd.FakeBydDevice()
    importlib.import_module("custom_components.byd_battery_box.bydboxclient")
    with (
        patch(
            "custom_components.byd_battery_box.extmodbusclient.AsyncModbusTcpClient",
            fake_byd.FakeModbusTcpClient,
        ),
        patch("custom_components.byd_battery_box.bydboxclient.asyncio.sleep", _no_sleep),
        patch("custom_components.byd_battery_box.extmodbusclient.asyncio.sleep", _no_sleep),
    ):
        yield fake_byd.DEVICE


_real_sleep = __import__("asyncio").sleep


async def _no_sleep(delay: float = 0, *args, **kwargs):  # noqa: ANN002, ANN003
    """Skip the short protocol delays, keep long (periodic) sleeps."""
    await _real_sleep(0 if delay < 1 else delay)
