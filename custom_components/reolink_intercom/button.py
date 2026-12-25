"""Reolink Intercom hangup button."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import IntercomConfigEntry, IntercomCoordinator, get_coordinators


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a hangup button to the existing Reolink device."""
    async_add_entities([HangupButton(coordinator) for coordinator in get_coordinators(entry)])


class HangupButton(CoordinatorEntity[IntercomCoordinator], ButtonEntity):
    """End the camera's talk sessions."""

    _attr_has_entity_name = True
    _attr_translation_key = "hangup"
    _attr_icon = "mdi:phone-hangup"

    def __init__(self, coordinator: IntercomCoordinator) -> None:
        super().__init__(coordinator)
        self.device_entry = coordinator.device
        self._attr_unique_id = f"{coordinator.unique_id_prefix}_hangup"

    async def async_press(self) -> None:
        """End the camera's talk sessions."""
        await self.coordinator.async_hangup()
