"""Button platform for the BYD Battery Box integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BydBoxConfigEntry, BydBoxCoordinator
from .entity import BydBoxEntity

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class BydBoxButtonEntityDescription(ButtonEntityDescription):
    """Describes a BYD Battery Box button."""

    legacy_name: str
    # called with the coordinator and the unit id (0 = BMU / all towers)
    press_fn: Callable[[BydBoxCoordinator, int], None]
    # request a data refresh after pressing
    refresh: bool = False


def _log_history(entries: int) -> BydBoxButtonEntityDescription:
    return BydBoxButtonEntityDescription(
        key=f"update_log_history_{entries}",
        name=f"Update last {entries} log entries",
        legacy_name=f"Update last {entries} log entries",
        press_fn=lambda coordinator, unit_id: coordinator.start_update_log_history(unit_id, int(entries * 0.05)),
        refresh=True,
    )


BUTTONS: tuple[BydBoxButtonEntityDescription, ...] = (
    _log_history(100),
    _log_history(500),
    _log_history(1000),
    _log_history(2000),
    BydBoxButtonEntityDescription(
        key="reset_history_cell_voltage",
        name="Reset history cell voltage",
        legacy_name="Reset history cell voltage",
        icon="mdi:restore-alert",
        press_fn=lambda coordinator, unit_id: coordinator.reset_history_cell_voltage(unit_id),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BydBoxConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the buttons."""
    coordinator = entry.runtime_data
    entities = [BydBoxButton(coordinator, description) for description in BUTTONS]
    for bms_id in range(1, coordinator.towers + 1):
        entities += [BydBoxButton(coordinator, description, bms_id) for description in BUTTONS]
    async_add_entities(entities)


class BydBoxButton(BydBoxEntity, ButtonEntity):
    """Button to trigger an action on the battery."""

    entity_description: BydBoxButtonEntityDescription

    def __init__(
        self,
        coordinator: BydBoxCoordinator,
        description: BydBoxButtonEntityDescription,
        bms_id: int | None = None,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator, description, Platform.BUTTON, description.legacy_name, bms_id)

    async def async_press(self) -> None:
        """Handle the button press."""
        self.entity_description.press_fn(self.coordinator, self.bms_id or 0)
        if self.entity_description.refresh:
            await self.coordinator.async_request_refresh()
