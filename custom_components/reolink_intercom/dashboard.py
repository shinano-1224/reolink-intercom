"""Set up and track the optional Reolink Intercom Lovelace assets."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import probatio

from homeassistant.components import websocket_api
from homeassistant.components.frontend import async_panel_exists
from homeassistant.components.lovelace.const import ConfigNotFound, LOVELACE_DATA, MODE_STORAGE
from homeassistant.components.lovelace.dashboard import (
    DashboardsCollection,
    DashboardsCollectionWebSocket,
    LovelaceStorage,
)
from homeassistant.components.lovelace.resources import ResourceStorageCollection
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.lovelace import LovelaceData

CARD_PATH = "/reolink_intercom_static/reolink-intercom-card.js"
CARD_URL = f"{CARD_PATH}?v=2.1.1"
CARD_TYPE = "custom:reolink-intercom-card"
DASHBOARD_PATH = "intercom-home"
VIEW_PATH = "doors"
_STORE_KEY = f"{DOMAIN}.lovelace"
_LOCK_KEY = f"{DOMAIN}.lovelace_lock"


def _lovelace(hass: HomeAssistant) -> LovelaceData | None:
    if hass.config.safe_mode or hass.config.recovery_mode:
        return None
    return hass.data.get(LOVELACE_DATA)


def _dashboard_collection(hass: HomeAssistant) -> DashboardsCollection | None:
    # Core 2026.12.2 keeps the live collection on the registered list handler.
    # The same collection serves dashboard CRUD and updates the frontend panels.
    command = hass.data.get(websocket_api.DOMAIN, {}).get("lovelace/dashboards/list")
    owner = getattr(command[0], "__self__", None) if command else None
    if isinstance(owner, DashboardsCollectionWebSocket):
        return owner.storage_collection
    return None


async def async_register_card(hass: HomeAssistant) -> bool:
    """Ensure the card's JS module is registered, preserving existing resources."""
    async with hass.data.setdefault(_LOCK_KEY, asyncio.Lock()):
        if (lovelace := _lovelace(hass)) is None:
            return False
        resources = lovelace.resources
        storage_mode = lovelace.resource_mode == MODE_STORAGE
        try:
            if storage_mode:
                if not isinstance(resources, ResourceStorageCollection):
                    return False
                await resources.async_get_info()

            matches = [
                item for item in resources.async_items()
                if isinstance(url := item.get("url"), str)
                and url.partition("?")[0].partition("#")[0] == CARD_PATH
            ]
            if matches:
                return any(item.get("type") == "module" for item in matches)
            if not storage_mode or not isinstance(resources, ResourceStorageCollection):
                return False

            resource = await resources.async_create_item({"url": CARD_URL, "res_type": "module"})
            store = Store(hass, 1, _STORE_KEY)
            owned = await store.async_load() or {}
            await store.async_save({**owned, "resource": resource.copy()})
        except (HomeAssistantError, OSError, probatio.Invalid):
            return False
        return True


def _contains_card(element: Any) -> bool:
    if isinstance(element, dict):
        return element.get("type") == CARD_TYPE or any(
            _contains_card(element.get(key)) for key in ("cards", "sections", "card")
        )
    if isinstance(element, list):
        return any(_contains_card(child) for child in element)
    return False


def _has_doors(config: Any) -> bool:
    views = config.get("views") if isinstance(config, dict) else None
    return isinstance(views, list) and any(
        isinstance(view, dict) and view.get("path") == VIEW_PATH and _contains_card(view)
        for view in views
    )


async def async_setup_dashboard(hass: HomeAssistant) -> bool:
    """Ensure there is an admin-only dashboard with the intercom card."""
    async with hass.data.setdefault(_LOCK_KEY, asyncio.Lock()):
        if (lovelace := _lovelace(hass)) is None:
            return False
        try:
            if (dashboard := lovelace.dashboards.get(DASHBOARD_PATH)) is not None:
                return (
                    async_panel_exists(hass, DASHBOARD_PATH)
                    and bool(dashboard.config and dashboard.config.get("require_admin"))
                    and _has_doors(await dashboard.async_load(False))
                )
            if (
                DASHBOARD_PATH in lovelace.yaml_dashboards
                or async_panel_exists(hass, DASHBOARD_PATH)
            ):
                return False
            collection = _dashboard_collection(hass)
            if collection is None or any(
                item.get("url_path") == DASHBOARD_PATH for item in collection.async_items()
            ):
                return False

            item = await collection.async_create_item({
                "url_path": DASHBOARD_PATH,
                "title": "Reolink Intercom",
                "icon": "mdi:doorbell-video",
                "require_admin": True,
                "show_in_sidebar": True,
            })
            metadata = item.copy()
            dashboard = lovelace.dashboards.get(DASHBOARD_PATH)
            if (
                not isinstance(dashboard, LovelaceStorage)
                or dashboard.config != metadata
                or not async_panel_exists(hass, DASHBOARD_PATH)
            ):
                return False

            try:
                return _has_doors(await dashboard.async_load(False))
            except ConfigNotFound:
                pass
            # The collection or metadata may have changed while the config loaded.
            if (
                lovelace.dashboards.get(DASHBOARD_PATH) is not dashboard
                or dashboard.config != metadata
            ):
                return False

            config = {
                # HA can reuse a deleted dashboard's slug-derived ID. Keep a per-creation
                # marker so cleanup cannot mistake a replacement for this dashboard.
                "_reolink_intercom_owner": uuid4().hex,
                "views": [{"title": "Doors", "path": VIEW_PATH, "cards": [{"type": CARD_TYPE}]}],
            }
            snapshot = deepcopy(config)
            await dashboard.async_save(config)
            store = Store(hass, 1, _STORE_KEY)
            owned = await store.async_load() or {}
            await store.async_save({
                **owned,
                "dashboard": {"metadata": metadata, "config": snapshot},
            })
        except (HomeAssistantError, OSError, probatio.Invalid):
            return False
        return True


async def _async_cleanup_dashboard(
    hass: HomeAssistant, lovelace: LovelaceData, owned: dict[str, Any]
) -> bool:
    """Remove the original dashboard if both its panel metadata and content match."""
    collection = _dashboard_collection(hass)
    if collection is None:
        return False
    metadata = owned["metadata"]
    dashboard = lovelace.dashboards.get(DASHBOARD_PATH)
    if not isinstance(dashboard, LovelaceStorage) or dashboard.config != metadata:
        return True
    try:
        config = await dashboard.async_load(False)
    except ConfigNotFound:
        return True
    if hass.config_entries.async_entries(DOMAIN):
        return False
    if (
        config == owned["config"]
        and lovelace.dashboards.get(DASHBOARD_PATH) is dashboard
        and dashboard.config == metadata
        and metadata in collection.async_items()
    ):
        await collection.async_delete_item(metadata["id"])
    return True


async def _async_cleanup_resource(
    hass: HomeAssistant, lovelace: LovelaceData, resource: dict[str, Any]
) -> bool:
    resources = lovelace.resources
    if (
        lovelace.resource_mode != MODE_STORAGE
        or not isinstance(resources, ResourceStorageCollection)
    ):
        return False
    await resources.async_get_info()
    if hass.config_entries.async_entries(DOMAIN):
        return False
    if resource in resources.async_items():
        await resources.async_delete_item(resource["id"])
    return True


async def async_cleanup(hass: HomeAssistant) -> None:
    """Remove unchanged Lovelace assets after the final integration entry is removed."""
    async with hass.data.setdefault(_LOCK_KEY, asyncio.Lock()):
        if hass.config_entries.async_entries(DOMAIN) or (lovelace := _lovelace(hass)) is None:
            return
        store = Store(hass, 1, _STORE_KEY)
        try:
            if not (owned := await store.async_load()):
                return
            remaining = owned.copy()
            for key, cleanup in (
                ("dashboard", _async_cleanup_dashboard),
                ("resource", _async_cleanup_resource),
            ):
                if key not in owned:
                    continue
                try:
                    if await cleanup(hass, lovelace, owned[key]):
                        remaining.pop(key)
                except (HomeAssistantError, OSError):
                    continue
            if not remaining:
                await store.async_remove()
            elif remaining != owned:
                await store.async_save(remaining)
        except (HomeAssistantError, OSError):
            return
