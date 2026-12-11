"""Sensor platform for the BYD Battery Box integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    Platform,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.typing import StateType

from .const import CONF_RECORD_CELL_DETAILS, DEFAULT_RECORD_CELL_DETAILS
from .coordinator import BydBoxConfigEntry, BydBoxCoordinator, get_option
from .entity import BydBoxEntity

# Coordinator based entities, updates are centralized.
PARALLEL_UPDATES = 0

type AttrsFn = Callable[[dict[str, Any], str], dict[str, Any] | None]


@dataclass(frozen=True, kw_only=True)
class BydBoxSensorEntityDescription(SensorEntityDescription):
    """Describes a BYD Battery Box sensor."""

    # entity name of version 0.1.x, used to keep the entity_id stable
    legacy_name: str
    attrs_fn: AttrsFn | None = None
    # value is kept in the coordinator data and restored after a restart
    restore: bool = False


def _cell_voltages_avg(data: dict[str, Any], key: str) -> dict[str, Any]:
    prefix = key[:4]
    return {
        "cell_voltages": data.get(f"{prefix}_cell_voltages"),
        "cell_voltages_max_history": data.get(f"{prefix}_cell_voltages_max_history"),
        "cell_voltages_min_history": data.get(f"{prefix}_cell_voltages_min_history"),
    }


def _history_cells(data: dict[str, Any], key: str) -> dict[str, Any]:
    return {"cell_voltages": data.get(f"{key}_cells")}


def _log_attrs(data: dict[str, Any], key: str) -> dict[str, Any]:
    return {"log": data.get("log")}


def _total_cells(data: dict[str, Any], key: str) -> dict[str, Any]:
    return {"total_cells": data.get(f"{key[:4]}_b_cells_total")}


def _cell_balancing(data: dict[str, Any], key: str) -> dict[str, Any]:
    return {"cell_balancing": data.get(f"{key[:4]}_cell_balancing")}


def _cell_temps(data: dict[str, Any], key: str) -> dict[str, Any]:
    return {"cell_temps": data.get(f"{key[:4]}_cell_temps")}


# Large attributes; excluded from the recorder when the option is disabled.
DETAIL_ATTRIBUTES = frozenset(
    {
        "cell_voltages",
        "cell_voltages_max_history",
        "cell_voltages_min_history",
        "cell_temps",
        "cell_balancing",
        "total_cells",
        "log",
    }
)

_V = UnitOfElectricPotential.VOLT
_C = UnitOfTemperature.CELSIUS
_MEAS = SensorStateClass.MEASUREMENT
_DIAG = EntityCategory.DIAGNOSTIC

BMU_SENSORS: tuple[BydBoxSensorEntityDescription, ...] = (
    BydBoxSensorEntityDescription(key="inverter", name="Inverter", legacy_name="Inverter", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bmu_v", name="BMU version", legacy_name="BMU version", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bmu_v_A", name="BMU version A", legacy_name="BMU version A", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bmu_v_B", name="BMU version B", legacy_name="BMU version B", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bms_v", name="BMS version", legacy_name="BMS version", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="towers", name="Towers", legacy_name="Towers", icon="mdi:counter", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="modules", name="Modules", legacy_name="Modules", icon="mdi:counter", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="application", name="Application", legacy_name="Application", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="phase", name="Phase", legacy_name="Phase", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="errors", name="Errors", legacy_name="Errors", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="capacity", name="Total capacity", legacy_name="Total capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR, entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(key="param_t_v", name="Param table version", legacy_name="Param table version", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="sensors_t", name="Temperature sensors per module", legacy_name="Temperature sensors per module", entity_category=_DIAG
    ),
    BydBoxSensorEntityDescription(key="cells", name="Cells per module", legacy_name="Cells per module", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="soc", name="State of charge", legacy_name="State of charge", icon="mdi:battery",
        native_unit_of_measurement=PERCENTAGE, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="soh", name="State of health", legacy_name="State of health", icon="mdi:battery",
        native_unit_of_measurement=PERCENTAGE, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="bmu_temp", name="Temperature", legacy_name="BMU temperature", icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE, native_unit_of_measurement=_C, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="max_cell_temp", name="Cell temperature max", legacy_name="BMU cell temperature max", icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE, native_unit_of_measurement=_C, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_cell_temp", name="Cell temperature min", legacy_name="BMU cell temperature min", icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE, native_unit_of_measurement=_C, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="max_cell_v", name="Cell voltage max", legacy_name="BMU cell voltage max", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_cell_v", name="Cell voltage min", legacy_name="BMU cell voltage min", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="current", name="Current", legacy_name="BMU current", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.CURRENT, native_unit_of_measurement=UnitOfElectricCurrent.AMPERE, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="bat_voltage", name="Battery voltage", legacy_name="BMU battery voltage", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="output_voltage", name="Output voltage", legacy_name="BMU output voltage", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="power", name="Power", legacy_name="BMU power", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.POWER, native_unit_of_measurement=UnitOfPower.WATT, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="charge_lfte", name="Charge total energy", legacy_name="Charge total energy",
        device_class=SensorDeviceClass.ENERGY, native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(
        key="discharge_lfte", name="Discharge total energy", legacy_name="Discharge total energy",
        device_class=SensorDeviceClass.ENERGY, native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(key="efficiency", name="Efficiency", legacy_name="Efficiency", native_unit_of_measurement=PERCENTAGE),
    BydBoxSensorEntityDescription(
        key="updated", name="Updated", legacy_name="Updated", device_class=SensorDeviceClass.TIMESTAMP, entity_category=_DIAG
    ),
    BydBoxSensorEntityDescription(key="bmu_last_log", name="Last log", legacy_name="BMU last log", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="log_entries", name="Log entries", legacy_name="Log entries", entity_category=_DIAG, attrs_fn=_log_attrs
    ),
)

BMS_SENSORS: tuple[BydBoxSensorEntityDescription, ...] = (
    BydBoxSensorEntityDescription(
        key="max_c_v", name="Cell voltage max", legacy_name="Cell voltage max", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_c_v", name="Cell voltage min", legacy_name="Cell voltage min", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="delta_c_v", name="Cells voltage delta", legacy_name="Cells voltage delta", icon="mdi:delta",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        state_class=_MEAS, entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(key="max_c_v_id", name="Cell voltage max number", legacy_name="Cell voltage max number"),
    BydBoxSensorEntityDescription(key="min_c_v_id", name="Cell voltage min number", legacy_name="Cell voltage min number"),
    BydBoxSensorEntityDescription(
        key="max_c_t", name="Cell temperature max", legacy_name="Cell temperature max", icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE, native_unit_of_measurement=_C, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_c_t", name="Cell temperature min", legacy_name="Cell temperature min", icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE, native_unit_of_measurement=_C, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(key="max_c_t_id", name="Cell temperature max number", legacy_name="Cell temperature max number"),
    BydBoxSensorEntityDescription(key="min_c_t_id", name="Cell temperature min number", legacy_name="Cell temperature min number"),
    BydBoxSensorEntityDescription(
        key="soh", name="State of health", legacy_name="State of health", icon="mdi:battery",
        native_unit_of_measurement=PERCENTAGE, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="soc", name="State of charge", legacy_name="State of charge", icon="mdi:battery",
        native_unit_of_measurement=PERCENTAGE, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="current", name="Current", legacy_name="Current", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.CURRENT, native_unit_of_measurement=UnitOfElectricCurrent.AMPERE, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="bat_voltage", name="Battery voltage", legacy_name="Battery voltage", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="output_voltage", name="Output voltage", legacy_name="Output voltage", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="charge_lfte", name="Charge total energy", legacy_name="Charge total energy",
        device_class=SensorDeviceClass.ENERGY, native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(
        key="discharge_lfte", name="Discharge total energy", legacy_name="Discharge total energy",
        device_class=SensorDeviceClass.ENERGY, native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(key="efficiency", name="Efficiency", legacy_name="Efficiency", native_unit_of_measurement=PERCENTAGE),
    BydBoxSensorEntityDescription(
        key="balancing_qty", name="Cells balancing", legacy_name="Cells balancing", icon="mdi:counter", attrs_fn=_cell_balancing
    ),
    BydBoxSensorEntityDescription(key="warnings", name="Warnings", legacy_name="Warnings", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="errors", name="Errors", legacy_name="Errors", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="avg_c_v", name="Cells average voltage", legacy_name="Cells average voltage", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V, state_class=_MEAS,
        attrs_fn=_cell_voltages_avg,
    ),
    BydBoxSensorEntityDescription(
        key="avg_c_t", name="Cells average temperature", legacy_name="Cells average temperature", icon="mdi:lightning-bolt",
        device_class=SensorDeviceClass.TEMPERATURE, native_unit_of_measurement=_C, state_class=_MEAS,
        attrs_fn=_cell_temps,
    ),
    BydBoxSensorEntityDescription(
        key="max_history_cell_voltage", name="Max history cell voltage", legacy_name="Max history cell voltage",
        icon="mdi:lightning-bolt", device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V,
        state_class=_MEAS, attrs_fn=_history_cells, restore=True,
    ),
    BydBoxSensorEntityDescription(
        key="min_history_cell_voltage", name="Min history cell voltage", legacy_name="Min history cell voltage",
        icon="mdi:lightning-bolt", device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement=_V,
        state_class=_MEAS, attrs_fn=_history_cells, restore=True,
    ),
    BydBoxSensorEntityDescription(
        key="updated", name="Updated", legacy_name="Updated", device_class=SensorDeviceClass.TIMESTAMP, entity_category=_DIAG
    ),
    BydBoxSensorEntityDescription(key="last_log", name="Last log", legacy_name="Last log", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="b_total", name="Balancing total", legacy_name="Balancing total", attrs_fn=_total_cells),
)

CONNECTION_SENSORS: tuple[BydBoxSensorEntityDescription, ...] = (
    BydBoxSensorEntityDescription(
        key="connection_quality", name="Connection quality", legacy_name="Connection Quality", icon="mdi:connection",
        native_unit_of_measurement=PERCENTAGE, state_class=_MEAS, entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="last_latency", name="Last latency", legacy_name="Last Latency", icon="mdi:timer",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS, entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="avg_latency", name="Average latency", legacy_name="Average Latency", icon="mdi:timer",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS, entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="consecutive_failures", name="Consecutive failures", legacy_name="Consecutive Failures", icon="mdi:alert-circle",
        state_class=_MEAS, entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="connection_health", name="Connection health", legacy_name="Connection Health", icon="mdi:check-circle",
        entity_category=_DIAG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data
    sensor_cls: type[BydBoxSensor] = BydBoxSensor
    if not get_option(entry, CONF_RECORD_CELL_DETAILS, DEFAULT_RECORD_CELL_DETAILS):
        sensor_cls = BydBoxSensorUnrecordedDetails
    entities: list[SensorEntity] = [sensor_cls(coordinator, description) for description in BMU_SENSORS]
    entities += [BydBoxConnectionSensor(coordinator, description) for description in CONNECTION_SENSORS]
    for bms_id in range(1, coordinator.towers + 1):
        entities += [sensor_cls(coordinator, description, bms_id) for description in BMS_SENSORS]
    async_add_entities(entities)


def _is_numeric(description: SensorEntityDescription) -> bool:
    return (
        description.native_unit_of_measurement is not None
        or description.state_class is not None
        or description.device_class not in (None, SensorDeviceClass.TIMESTAMP, SensorDeviceClass.ENUM)
    )


class BydBoxSensor(BydBoxEntity, SensorEntity, RestoreEntity):
    """A value read from the battery."""

    entity_description: BydBoxSensorEntityDescription

    def __init__(
        self,
        coordinator: BydBoxCoordinator,
        description: BydBoxSensorEntityDescription,
        bms_id: int | None = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description, Platform.SENSOR, description.legacy_name, bms_id)
        self._numeric = _is_numeric(description)

    async def async_added_to_hass(self) -> None:
        """Restore the per-cell voltage history after a restart."""
        await super().async_added_to_hass()
        if not self.entity_description.restore:
            return
        if (last_state := await self.async_get_last_state()) is None:
            return
        try:
            value: float | None = float(last_state.state)
        except (TypeError, ValueError):
            value = None
        self.coordinator.restore_cell_history(
            self.data_key,
            value,
            last_state.attributes.get("cell_voltages"),
            use_max=self.entity_description.key.startswith("max"),
        )

    @property
    def native_value(self) -> StateType | datetime:
        """Return the value of the sensor."""
        value = self.coordinator.data.get(self.data_key)
        if self._numeric and not isinstance(value, (int, float)):
            return None
        if self.device_class == SensorDeviceClass.TIMESTAMP and not isinstance(value, datetime):
            return None
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the cell details."""
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data, self.data_key)


class BydBoxSensorUnrecordedDetails(BydBoxSensor):
    """Sensor whose cell detail and log attributes are not stored by the recorder.

    Used when the option "record cell details" is disabled. The attributes
    stay available in the current state (dashboards, templates).
    """

    _unrecorded_attributes = DETAIL_ATTRIBUTES


class BydBoxConnectionSensor(BydBoxEntity, SensorEntity):
    """Connection health metric of the Modbus connection."""

    entity_description: BydBoxSensorEntityDescription

    def __init__(self, coordinator: BydBoxCoordinator, description: BydBoxSensorEntityDescription) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description, Platform.SENSOR, description.legacy_name)

    @property
    def available(self) -> bool:
        """Connection metrics stay available while the battery is offline."""
        return True

    @property
    def native_value(self) -> StateType:
        """Return the metric."""
        value: StateType = self.coordinator.client.get_connection_metrics().get(self.entity_description.key)
        return value
