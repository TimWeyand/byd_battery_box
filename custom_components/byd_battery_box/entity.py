"""Base entity for the BYD Battery Box integration."""

from __future__ import annotations

from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import BydBoxCoordinator


class BydBoxEntity(CoordinatorEntity[BydBoxCoordinator]):
    """Common base for all BYD Battery Box entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: BydBoxCoordinator,
        description: EntityDescription,
        bms_id: int | None = None,
    ) -> None:
        """Initialize the entity.

        Existing entities keep their registered entity_id (matched by
        unique_id), also those of 0.1.x; new entities get it from the device
        and entity name.
        """
        super().__init__(coordinator)
        self.entity_description = description
        self.bms_id = bms_id
        self.data_key = description.key if bms_id is None else f"bms{bms_id}_{description.key}"
        self._attr_unique_id = f"{coordinator.unique_id_prefix}_{self.data_key}"
        if bms_id is None:
            self._attr_device_info = coordinator.device_info_bmu
        else:
            self._attr_device_info = coordinator.device_info_bms(bms_id)
