"""Reolink Intercom call and connectivity binary sensors."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_ADDON_SLUG,
    CONF_CAMERA_ENTITY_ID,
    CONF_CAMERA_ID,
    CONF_VISITOR_ENTITY_ID,
)
from .coordinator import IntercomConfigEntry, IntercomCoordinator, get_coordinators


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IntercomConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors to the existing Reolink device."""
    async_add_entities([
        sensor(coordinator)
        for coordinator in get_coordinators(entry)
        for sensor in (CallingSensor, ConnectivitySensor)
    ])


class IntercomBinarySensor(CoordinatorEntity[IntercomCoordinator], BinarySensorEntity):
    """A sensor for a configured intercom camera."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: IntercomCoordinator) -> None:
        super().__init__(coordinator)
        self.device_entry = coordinator.device
        self._attr_unique_id = f"{coordinator.unique_id_prefix}_{self._attr_translation_key}"

    @property
    def available(self) -> bool:
        """Keep connectivity and mapping information visible during outages."""
        return True


class CallingSensor(IntercomBinarySensor):
    """Report whether a talk session is active."""

    _attr_translation_key = "calling"
    _attr_icon = "mdi:phone-in-talk"

    @property
    def is_on(self) -> bool | None:
        """Report the latest state when the add-on is reachable."""
        if self.coordinator.last_update_success and self.coordinator.data is not None:
            return self.coordinator.data.calling
        return None

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Expose the links used by the dashboard card."""
        return {
            CONF_CAMERA_ENTITY_ID: self.coordinator.entity_id(CONF_CAMERA_ENTITY_ID),
            CONF_VISITOR_ENTITY_ID: self.coordinator.entity_id(CONF_VISITOR_ENTITY_ID),
            CONF_CAMERA_ID: self.coordinator.camera_id,
            CONF_ADDON_SLUG: self.coordinator.addon_slug,
        }

    async def async_added_to_hass(self) -> None:
        """Update the mapping if either linked entity is renamed or removed."""
        await super().async_added_to_hass()
        linked_ids = self.extra_state_attributes
        fields = (CONF_CAMERA_ENTITY_ID, CONF_VISITOR_ENTITY_ID)

        @callback
        def async_update_mapping(_event: Event[er.EventEntityRegistryUpdatedData]) -> None:
            nonlocal linked_ids
            updated = self.extra_state_attributes
            if any(linked_ids[field] != updated[field] for field in fields):
                linked_ids = updated
                self.async_write_ha_state()

        self.async_on_remove(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, async_update_mapping
            )
        )


class ConnectivitySensor(IntercomBinarySensor):
    """Report whether the add-on is returning this camera's state."""

    _attr_translation_key = "connectivity"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    @property
    def is_on(self) -> bool:
        """Report whether the last poll succeeded."""
        return self.coordinator.last_update_success
