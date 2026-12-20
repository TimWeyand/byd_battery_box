"""Checks of the integration quality scale (quality_scale.yaml).

Every rule must be listed; a rule that is not done needs a reason. Rules that
can be checked in code are checked here, the others by the tests named in
AGENTS.md (rule 8) and by CI (coverage, mypy strict, hassfest).
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import tomllib
from pathlib import Path
from typing import Any

from homeassistant.util.yaml import load_yaml_dict

from custom_components.byd_battery_box import button, const, sensor
from custom_components.byd_battery_box.entity import BydBoxEntity

ROOT = Path(__file__).parent.parent
COMPONENT = ROOT / "custom_components" / "byd_battery_box"

# https://developers.home-assistant.io/docs/core/integration-quality-scale/rules
RULES = {
    "bronze": [
        "action-setup", "appropriate-polling", "brands", "common-modules",
        "config-flow-test-coverage", "config-flow", "dependency-transparency",
        "docs-actions", "docs-high-level-description",
        "docs-installation-instructions", "docs-removal-instructions",
        "entity-event-setup", "entity-unique-id", "has-entity-name",
        "runtime-data", "test-before-configure", "test-before-setup",
        "unique-config-entry",
    ],
    "silver": [
        "action-exceptions", "config-entry-unloading",
        "docs-configuration-parameters", "docs-installation-parameters",
        "entity-unavailable", "integration-owner", "log-when-unavailable",
        "parallel-updates", "reauthentication-flow", "test-coverage",
    ],
    "gold": [
        "devices", "diagnostics", "discovery-update-info", "discovery",
        "docs-data-update", "docs-examples", "docs-known-limitations",
        "docs-supported-devices", "docs-supported-functions",
        "docs-troubleshooting", "docs-use-cases", "dynamic-devices",
        "entity-category", "entity-device-class", "entity-disabled-by-default",
        "entity-translations", "exception-translations", "icon-translations",
        "reconfiguration-flow", "repair-issues", "stale-devices",
    ],
    "platinum": ["async-dependency", "inject-websession", "strict-typing"],
}  # fmt: skip

# README chapter (level 1 or 2 heading) that covers a documentation rule
DOCS = {
    "docs-high-level-description": "BYD Battery Box",
    "docs-installation-instructions": "Installation",
    "docs-removal-instructions": "Removal",
    "docs-configuration-parameters": "Options",
    "docs-installation-parameters": "Configuration",
    "docs-data-update": "Data updates",
    "docs-examples": "Example automation",
    "docs-known-limitations": "Known limitations",
    "docs-supported-devices": "Supported devices",
    "docs-supported-functions": "Entities",
    "docs-troubleshooting": "Troubleshooting",
    "docs-use-cases": "Use cases",
}

# exceptions shown to the user must be translated (exception-translations)
TRANSLATED_EXCEPTIONS = {
    "HomeAssistantError",
    "ServiceValidationError",
    "UpdateFailed",
    "ConfigEntryNotReady",
    "ConfigEntryError",
    "ConfigEntryAuthFailed",
}


def _rules() -> dict[str, Any]:
    rules: dict[str, Any] = load_yaml_dict(str(COMPONENT / "quality_scale.yaml"))["rules"]
    return rules


def _status(rule: str) -> str:
    value = _rules()[rule]
    return str(value["status"] if isinstance(value, dict) else value)


def _sources() -> dict[str, str]:
    return {p.name: p.read_text() for p in COMPONENT.glob("*.py")}


def test_every_rule_listed() -> None:
    """quality_scale.yaml lists exactly the rules of the quality scale."""
    expected = {rule for rules in RULES.values() for rule in rules}
    assert set(_rules()) == expected


def test_statuses_are_valid() -> None:
    """Every rule is done or exempt with a reason; no rule is left as todo."""
    for rule, value in _rules().items():
        if isinstance(value, dict):
            assert value["status"] in {"done", "exempt"}, f"{rule}: {value['status']}"
            if value["status"] != "done":
                assert value.get("comment"), f"{rule}: no reason given"
        else:
            assert value == "done", f"{rule}: give a reason why it is not done"


def test_documentation_rules() -> None:
    """The README has a chapter for every documentation rule."""
    headings = set(re.findall(r"^#{1,2} (.+?)\s*$", (ROOT / "README.md").read_text(), re.MULTILINE))
    for rule, heading in DOCS.items():
        assert _status(rule) == "done", rule
        assert heading in headings, f"{rule}: README chapter '{heading}' missing"


def test_runtime_data() -> None:
    """runtime-data: data is kept in entry.runtime_data, not in hass.data."""
    for name, source in _sources().items():
        assert "hass.data[" not in source, name


def test_has_entity_name() -> None:
    """has-entity-name: all entities use the entity name scheme."""
    assert "_attr_has_entity_name = True" in inspect.getsource(BydBoxEntity)


def test_parallel_updates() -> None:
    """parallel-updates: every platform limits parallel updates."""
    for platform in (sensor, button):
        assert isinstance(getattr(platform, "PARALLEL_UPDATES", None), int), platform.__name__


def test_appropriate_polling() -> None:
    """appropriate-polling: intervals have sensible minimums."""
    assert const.MIN_SCAN_INTERVAL >= 10
    assert const.MIN_BMS_SCAN_INTERVAL >= 60
    assert const.MIN_LOG_SCAN_INTERVAL >= 120


def test_icon_translations() -> None:
    """icon-translations: icons come from icons.json, not from the code."""
    for name, source in _sources().items():
        assert not re.search(r"\bicon\s*=", source), f"{name} sets an icon in code"
        assert "_attr_icon" not in source, f"{name} sets an icon in code"


def test_exception_translations() -> None:
    """exception-translations: raised Home Assistant exceptions have a translated message."""
    en = json.loads((COMPONENT / "translations" / "en.json").read_text())["exceptions"]
    de = json.loads((COMPONENT / "translations" / "de.json").read_text())["exceptions"]
    found = 0
    for name, source in _sources().items():
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
                continue
            func = node.exc.func
            exception = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if exception not in TRANSLATED_EXCEPTIONS:
                continue
            found += 1
            kwargs = {k.arg: k.value for k in node.exc.keywords}
            where = f"{name}:{node.lineno}"
            assert "translation_key" in kwargs, f"{where}: {exception} without translation_key"
            assert "translation_domain" in kwargs, f"{where}: {exception} without translation_domain"
            key = kwargs["translation_key"]
            assert isinstance(key, ast.Constant), where
            assert isinstance(key.value, str), where
            assert key.value in en, f"{where}: {key.value} missing in en.json"
            assert key.value in de, f"{where}: {key.value} missing in de.json"
    assert found


def test_dependency_transparency() -> None:
    """dependency-transparency: requirements come from PyPI with a version bound."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    for requirement in manifest["requirements"]:
        assert re.fullmatch(r"[A-Za-z0-9_.\-]+(\[[^\]]+\])?(==|>=|~=)[0-9][^ ]*", requirement), requirement


def test_integration_owner() -> None:
    """integration-owner: the manifest names code owners."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    assert manifest["codeowners"]


def test_strict_typing() -> None:
    """strict-typing: mypy runs in strict mode (CI type checks the integration and the tests)."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert config["tool"]["mypy"]["strict"] is True


def test_async_dependency() -> None:
    """async-dependency: the asyncio Modbus units of Home Assistant (modbus-connection), no own client library."""
    assert "async_get_unit(" in (COMPONENT / "coordinator.py").read_text()
    assert "async_get_temporary_unit(" in (COMPONENT / "config_flow.py").read_text()
    assert "from modbus_connection" in (COMPONENT / "extmodbusclient.py").read_text()
    for path in COMPONENT.glob("*.py"):
        assert "pymodbus" not in path.read_text(), path.name
