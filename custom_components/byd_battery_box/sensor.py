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
    ATTR_UNIT_OF_MEASUREMENT,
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
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoredExtraData, RestoreEntity
from homeassistant.helpers.typing import StateType
from homeassistant.util.unit_conversion import ElectricPotentialConverter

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
    BydBoxSensorEntityDescription(key="inverter", translation_key="inverter", legacy_name="Inverter", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bmu_v", translation_key="bmu_v", legacy_name="BMU version", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bmu_v_A", translation_key="bmu_v_a", entity_registry_enabled_default=False, legacy_name="BMU version A", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bmu_v_B", translation_key="bmu_v_b", entity_registry_enabled_default=False, legacy_name="BMU version B", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bms_v", translation_key="bms_v", legacy_name="BMS version", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="towers", translation_key="towers", legacy_name="Towers", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="modules", translation_key="modules", legacy_name="Modules", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="application", translation_key="application", legacy_name="Application", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="phase", translation_key="phase", legacy_name="Phase", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="errors", translation_key="errors", legacy_name="Errors", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="capacity",
        translation_key="capacity",
        suggested_display_precision=2,
        legacy_name="Total capacity",
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(key="param_t_v", translation_key="param_t_v", legacy_name="Param table version", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="sensors_t", translation_key="sensors_t", legacy_name="Temperature sensors per module", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="cells", translation_key="cells", legacy_name="Cells per module", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="soc",
        translation_key="soc",
        suggested_display_precision=0,
        legacy_name="State of charge",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="soh",
        translation_key="soh",
        suggested_display_precision=0,
        legacy_name="State of health",
        native_unit_of_measurement=PERCENTAGE,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="bmu_temp",
        translation_key="bmu_temp",
        suggested_display_precision=0,
        legacy_name="BMU temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=_C,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="max_cell_temp",
        translation_key="max_cell_temp",
        suggested_display_precision=0,
        legacy_name="BMU cell temperature max",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=_C,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_cell_temp",
        translation_key="min_cell_temp",
        suggested_display_precision=0,
        legacy_name="BMU cell temperature min",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=_C,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="max_cell_v",
        translation_key="max_cell_v",
        suggested_display_precision=2,
        legacy_name="BMU cell voltage max",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_cell_v",
        translation_key="min_cell_v",
        suggested_display_precision=2,
        legacy_name="BMU cell voltage min",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="current",
        translation_key="current",
        suggested_display_precision=1,
        legacy_name="BMU current",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="bat_voltage",
        translation_key="bat_voltage",
        # the BMU reports 0.01 V steps, but always in multiples of 0.1 V
        suggested_display_precision=1,
        legacy_name="BMU battery voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="output_voltage",
        translation_key="output_voltage",
        # the BMU reports 0.01 V steps, but always in multiples of 0.1 V
        suggested_display_precision=1,
        legacy_name="BMU output voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="power",
        translation_key="power",
        suggested_display_precision=0,
        legacy_name="BMU power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="charge_lfte",
        translation_key="charge_lfte",
        suggested_display_precision=1,
        legacy_name="Charge total energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(
        key="discharge_lfte",
        translation_key="discharge_lfte",
        suggested_display_precision=1,
        legacy_name="Discharge total energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(key="efficiency", translation_key="efficiency", suggested_display_precision=1, legacy_name="Efficiency", native_unit_of_measurement=PERCENTAGE),
    BydBoxSensorEntityDescription(key="updated", translation_key="updated", legacy_name="Updated", device_class=SensorDeviceClass.TIMESTAMP, entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="bmu_last_log", translation_key="bmu_last_log", legacy_name="BMU last log", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="log_entries", translation_key="log_entries", legacy_name="Log entries", entity_category=_DIAG, attrs_fn=_log_attrs),
)

BMS_SENSORS: tuple[BydBoxSensorEntityDescription, ...] = (
    BydBoxSensorEntityDescription(
        key="max_c_v",
        translation_key="max_c_v",
        suggested_display_precision=3,
        legacy_name="Cell voltage max",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_c_v",
        translation_key="min_c_v",
        suggested_display_precision=3,
        legacy_name="Cell voltage min",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="delta_c_v",
        translation_key="delta_c_v",
        suggested_display_precision=0,
        legacy_name="Cells voltage delta",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        state_class=_MEAS,
        entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(key="max_c_v_id", translation_key="max_c_v_id", legacy_name="Cell voltage max number"),
    BydBoxSensorEntityDescription(key="min_c_v_id", translation_key="min_c_v_id", legacy_name="Cell voltage min number"),
    BydBoxSensorEntityDescription(
        key="max_c_t",
        translation_key="max_c_t",
        suggested_display_precision=0,
        legacy_name="Cell temperature max",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=_C,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="min_c_t",
        translation_key="min_c_t",
        suggested_display_precision=0,
        legacy_name="Cell temperature min",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=_C,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(key="max_c_t_id", translation_key="max_c_t_id", legacy_name="Cell temperature max number"),
    BydBoxSensorEntityDescription(key="min_c_t_id", translation_key="min_c_t_id", legacy_name="Cell temperature min number"),
    BydBoxSensorEntityDescription(
        key="soh",
        translation_key="soh",
        suggested_display_precision=0,
        legacy_name="State of health",
        native_unit_of_measurement=PERCENTAGE,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="soc",
        translation_key="soc",
        suggested_display_precision=0,
        legacy_name="State of charge",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="current",
        translation_key="current",
        suggested_display_precision=1,
        legacy_name="Current",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="bat_voltage",
        translation_key="bat_voltage",
        suggested_display_precision=1,
        legacy_name="Battery voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="output_voltage",
        translation_key="output_voltage",
        suggested_display_precision=1,
        legacy_name="Output voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
    ),
    BydBoxSensorEntityDescription(
        key="charge_lfte",
        translation_key="charge_lfte",
        suggested_display_precision=3,
        legacy_name="Charge total energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(
        key="discharge_lfte",
        translation_key="discharge_lfte",
        suggested_display_precision=3,
        legacy_name="Discharge total energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    BydBoxSensorEntityDescription(key="efficiency", translation_key="efficiency", suggested_display_precision=1, legacy_name="Efficiency", native_unit_of_measurement=PERCENTAGE),
    BydBoxSensorEntityDescription(key="balancing_qty", translation_key="balancing_qty", legacy_name="Cells balancing", attrs_fn=_cell_balancing),
    BydBoxSensorEntityDescription(key="warnings", translation_key="warnings", legacy_name="Warnings", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="errors", translation_key="errors", legacy_name="Errors", entity_category=_DIAG),
    BydBoxSensorEntityDescription(
        key="avg_c_v",
        translation_key="avg_c_v",
        suggested_display_precision=3,
        legacy_name="Cells average voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
        attrs_fn=_cell_voltages_avg,
    ),
    BydBoxSensorEntityDescription(
        key="avg_c_t",
        translation_key="avg_c_t",
        suggested_display_precision=1,
        legacy_name="Cells average temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=_C,
        state_class=_MEAS,
        attrs_fn=_cell_temps,
    ),
    BydBoxSensorEntityDescription(
        key="max_history_cell_voltage",
        translation_key="max_history_cell_voltage",
        suggested_display_precision=3,
        legacy_name="Max history cell voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
        attrs_fn=_history_cells,
        restore=True,
    ),
    BydBoxSensorEntityDescription(
        key="min_history_cell_voltage",
        translation_key="min_history_cell_voltage",
        suggested_display_precision=3,
        legacy_name="Min history cell voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=_V,
        state_class=_MEAS,
        attrs_fn=_history_cells,
        restore=True,
    ),
    BydBoxSensorEntityDescription(key="updated", translation_key="updated", legacy_name="Updated", device_class=SensorDeviceClass.TIMESTAMP, entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="last_log", translation_key="last_log", legacy_name="Last log", entity_category=_DIAG),
    BydBoxSensorEntityDescription(key="b_total", translation_key="b_total", legacy_name="Balancing total", attrs_fn=_total_cells),
)

CONNECTION_SENSORS: tuple[BydBoxSensorEntityDescription, ...] = (
    BydBoxSensorEntityDescription(
        key="connection_quality",
        translation_key="connection_quality",
        legacy_name="Connection Quality",
        native_unit_of_measurement=PERCENTAGE,
        state_class=_MEAS,
        entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="last_latency",
        translation_key="last_latency",
        suggested_display_precision=1,
        legacy_name="Last Latency",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="avg_latency",
        translation_key="avg_latency",
        suggested_display_precision=1,
        legacy_name="Average Latency",
        native_unit_of_measurement=UnitOfTime.MILLISECONDS,
        entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="consecutive_failures",
        translation_key="consecutive_failures",
        legacy_name="Consecutive Failures",
        state_class=_MEAS,
        entity_category=_DIAG,
    ),
    BydBoxSensorEntityDescription(
        key="connection_health",
        translation_key="connection_health",
        legacy_name="Connection Health",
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
    return description.native_unit_of_measurement is not None or description.state_class is not None or description.device_class not in (None, SensorDeviceClass.TIMESTAMP, SensorDeviceClass.ENUM)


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
        value: float | None
        if (extra_data := await self.async_get_last_extra_data()) is not None:
            stored = extra_data.as_dict()
            value = stored.get("native_value")
            cells = stored.get("cell_voltages")
        elif (last_state := await self.async_get_last_state()) is not None:
            # stored by version 0.2.0 or older: the state is in the display unit of the user
            unit = last_state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, _V)
            try:
                value = ElectricPotentialConverter.convert(float(last_state.state), unit, _V)
            except (TypeError, ValueError, HomeAssistantError):
                value = None
            cells = last_state.attributes.get("cell_voltages")
        else:
            return
        self.coordinator.restore_cell_history(
            self.data_key,
            value,
            cells,
            use_max=self.entity_description.key.startswith("max"),
        )

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """Return the history in volts; the state has no value and attributes while unavailable."""
        if not self.entity_description.restore:
            return None
        return RestoredExtraData(
            {
                "native_value": self.native_value,
                "cell_voltages": self.coordinator.data.get(f"{self.data_key}_cells"),
            }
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
