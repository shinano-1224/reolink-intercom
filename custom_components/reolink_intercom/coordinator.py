"""Polling and actions for a configured add-on camera."""

from __future__ import annotations

from asyncio import Task, create_task, shield
from collections.abc import Mapping
from datetime import timedelta
from functools import partial
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device import async_entity_id_to_device
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import Camera, IntercomClient, IntercomError, IntercomUntrustedTargetError
from .const import (
    CONF_ADDON_SLUG,
    CONF_CAMERA_ENTITY_ID,
    CONF_CAMERA_ID,
    CONF_CONTROL_TOKEN,
    CONF_VISITOR_ENTITY_ID,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)
_PENDING_CHECKS = f"{DOMAIN}_pending_target_checks"


async def _async_verify_target(hass: HomeAssistant, slug: str, host: str) -> bool:
    """Share simultaneous Supervisor checks for the same destination."""
    from .trust import async_trusted_target

    if not isinstance(slug, str) or not isinstance(host, str):
        return False
    target = (slug, host)
    pending: dict[tuple[str, str], Task[bool]] = hass.data.setdefault(_PENDING_CHECKS, {})
    check = pending.get(target)
    if check is None or check.done():
        check = pending[target] = create_task(async_trusted_target(hass, slug, host))

        def remove_check(completed: Task[bool]) -> None:
            if pending.get(target) is completed:
                del pending[target]

        check.add_done_callback(remove_check)
    return await shield(check)


class IntercomCoordinator(DataUpdateCoordinator[Camera]):
    """Poll a single add-on camera."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: IntercomConfigEntry,
        camera_config: Mapping[str, Any],
        *,
        primary: bool,
    ) -> None:
        camera = er.async_get(hass).async_get(camera_config[CONF_CAMERA_ENTITY_ID])
        if camera is None or (device := async_entity_id_to_device(hass, camera.entity_id)) is None:
            raise ConfigEntryError(translation_domain=DOMAIN, translation_key="camera_missing")

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(seconds=2),
            always_update=False,
        )
        self.device = device
        self._entity_refs = {
            field: camera_config[field] for field in (CONF_CAMERA_ENTITY_ID, CONF_VISITOR_ENTITY_ID)
        }
        self.addon_slug = camera_config[CONF_ADDON_SLUG]
        self.camera_id = camera_config[CONF_CAMERA_ID]
        self.unique_id_prefix = entry.entry_id if primary else f"{entry.entry_id}_{self.camera_id}"
        host = camera_config[CONF_HOST]
        self.client = IntercomClient(
            async_get_clientsession(hass),
            host,
            camera_config[CONF_CONTROL_TOKEN],
            async_verify_target=partial(_async_verify_target, hass, self.addon_slug, host),
        )

    def entity_id(self, field: str) -> str | None:
        """Resolve a stored registry reference to the entity's current ID."""
        entity = er.async_get(self.hass).async_get(self._entity_refs[field])
        return entity.entity_id if entity else None

    async def _async_update_data(self) -> Camera:
        try:
            cameras = await self.client.async_get_cameras()
        except IntercomError as err:
            raise UpdateFailed(str(err)) from err
        if self.camera_id not in cameras:
            raise UpdateFailed("The configured camera is missing from the add-on")
        return cameras[self.camera_id]

    async def async_hangup(self) -> None:
        """End talk through the add-on."""
        try:
            await self.client.async_hangup(self.camera_id)
        except IntercomUntrustedTargetError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="untrusted_target"
            ) from err
        except IntercomError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="hangup_failed"
            ) from err


IntercomConfigEntry = ConfigEntry[IntercomCoordinator | tuple[IntercomCoordinator, ...]]


def get_coordinators(entry: IntercomConfigEntry) -> tuple[IntercomCoordinator, ...]:
    """Return the camera coordinators for a single or grouped entry."""
    runtime_data = entry.runtime_data
    return runtime_data if isinstance(runtime_data, tuple) else (runtime_data,)
