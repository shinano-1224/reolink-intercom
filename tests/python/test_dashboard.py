"""Lovelace setup contracts for the Home Assistant 2026.12.2 storage APIs."""

import asyncio
from copy import deepcopy
from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


URL = "/reolink_intercom_static/reolink-intercom-card.js?v=2.1.1"
PATH = "intercom-home"
CARD = {"type": "custom:reolink-intercom-card"}


class HomeAssistantError(Exception):
    pass


class ConfigNotFound(HomeAssistantError):
    pass


class Store:
    def __init__(self, hass, version, key):
        self.data = hass.saved
        self.key = key

    async def async_load(self):
        return deepcopy(self.data.get(self.key))

    async def async_save(self, data):
        self.data[self.key] = deepcopy(data)

    async def async_remove(self):
        self.data.pop(self.key, None)


class ResourceStorageCollection:
    def __init__(self):
        self.items = {}
        self.initial_items = []
        self.loaded = False
        self.created = 0

    async def async_get_info(self):
        if not self.loaded:
            await asyncio.sleep(0)
            self.items.update((item["id"], item) for item in self.initial_items)
            self.loaded = True

    def async_items(self):
        return list(self.items.values())

    async def async_create_item(self, data):
        assert self.loaded
        assert set(data) == {"url", "res_type"}
        self.created += 1
        item_id = f"resource-{self.created}"
        item = {"id": item_id, "url": data["url"], "type": data["res_type"]}
        self.items[item_id] = item
        await asyncio.sleep(0)
        return item

    async def async_delete_item(self, item_id):
        del self.items[item_id]


class LovelaceStorage:
    mode = "storage"

    def __init__(self, metadata, content=None):
        self.config = metadata.copy()
        self.content = content
        self.saves = 0

    async def async_load(self, force):
        assert force is False
        if self.content is None:
            raise ConfigNotFound
        return self.content

    async def async_save(self, config):
        self.saves += 1
        self.content = config
        await asyncio.sleep(0)


class DashboardsCollection:
    def __init__(self, hass):
        self.hass = hass
        self.items = {}
        self.created = 0

    def async_items(self):
        return list(self.items.values())

    async def async_create_item(self, data):
        if data["url_path"] in self.hass.panels:
            raise HomeAssistantError
        self.created += 1
        item_id = data["url_path"].replace("-", "_")
        item = {"id": item_id, "mode": "storage", **data}
        self.items[item_id] = item
        # Core schedules its panel-registration listener after adding the item.
        await asyncio.sleep(0)
        self.hass.panels.add(data["url_path"])
        self.hass.lovelace.dashboards[data["url_path"]] = LovelaceStorage(item)
        return item

    async def async_delete_item(self, item_id):
        path = self.items.pop(item_id)["url_path"]
        self.hass.panels.remove(path)
        del self.hass.lovelace.dashboards[path]


class DashboardsCollectionWebSocket:
    def __init__(self, collection):
        self.storage_collection = collection

    def ws_list_item(self):
        raise AssertionError("Only the registered handler's collection is needed")


def stub(name, **attrs):
    module = ModuleType(name)
    module.__dict__.update(attrs)
    return name, module


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        integration = Path(__file__).resolve().parents[2] / "custom_components/reolink_intercom"
        prefix = "homeassistant.components.lovelace"
        modules = dict([
            stub("dashboard_contract", __path__=[str(integration)]),
            stub("probatio", Invalid=type("Invalid", (Exception,), {})),
            stub("homeassistant", __path__=[]),
            stub("homeassistant.core", HomeAssistant=object),
            stub("homeassistant.exceptions", HomeAssistantError=HomeAssistantError),
            stub("homeassistant.helpers", __path__=[]),
            stub("homeassistant.helpers.storage", Store=Store),
            stub("homeassistant.components", __path__=[]),
            stub("homeassistant.components.frontend",
                 async_panel_exists=lambda hass, path: path in hass.panels),
            stub("homeassistant.components.websocket_api", DOMAIN="websocket_api"),
            stub(prefix, __path__=[]),
            stub(f"{prefix}.const", LOVELACE_DATA="lovelace", MODE_STORAGE="storage",
                 ConfigNotFound=ConfigNotFound),
            stub(f"{prefix}.dashboard", DashboardsCollection=DashboardsCollection,
                 DashboardsCollectionWebSocket=DashboardsCollectionWebSocket,
                 LovelaceStorage=LovelaceStorage),
            stub(f"{prefix}.resources", ResourceStorageCollection=ResourceStorageCollection),
        ])
        with patch.dict(sys.modules, modules):
            cls.dashboard = import_module("dashboard_contract.dashboard")

    def setUp(self):
        self.resources = ResourceStorageCollection()
        self.lovelace = SimpleNamespace(
            dashboards={}, yaml_dashboards={}, resources=self.resources, resource_mode="storage"
        )
        self.entries = []
        self.hass = SimpleNamespace(
            config=SimpleNamespace(recovery_mode=False, safe_mode=False),
            config_entries=SimpleNamespace(async_entries=lambda domain: list(self.entries)),
            data={"lovelace": self.lovelace}, saved={}, panels=set(), lovelace=self.lovelace,
        )
        self.dashboards = DashboardsCollection(self.hass)
        handler = DashboardsCollectionWebSocket(self.dashboards).ws_list_item
        self.hass.data["websocket_api"] = {"lovelace/dashboards/list": (handler, object())}

    async def add_dashboard(self, *, content=None, require_admin=True):
        item = await self.dashboards.async_create_item(
            {"url_path": PATH, "title": "Custom title", "require_admin": require_admin}
        )
        self.lovelace.dashboards[PATH].content = content
        return item

    async def test_concurrent_registration_uses_exact_versioned_module_once(self):
        register = self.dashboard.async_register_card
        self.assertEqual(
            await asyncio.gather(register(self.hass), register(self.hass)), [True, True]
        )
        self.assertEqual(self.resources.created, 1)
        self.assertEqual(
            self.resources.async_items(), [{"id": "resource-1", "type": "module", "url": URL}]
        )
        self.assertTrue(self.hass.saved)

    async def test_uses_existing_module_regardless_of_query_without_claiming_it(self):
        item = {"id": "user-owned", "type": "module", "url": URL.split("?")[0] + "?v=old"}
        self.resources.initial_items = [item]
        self.assertTrue(await self.dashboard.async_register_card(self.hass))
        await self.dashboard.async_cleanup(self.hass)
        self.assertEqual(self.resources.async_items(), [item])
        self.assertEqual(self.resources.created, 0)
        self.assertEqual(self.hass.saved, {})

    async def test_wrong_resource_type_and_yaml_mode_leave_resources_untouched(self):
        item = {"id": "conflict", "type": "js", "url": URL}
        self.resources.initial_items = [item]
        self.assertFalse(await self.dashboard.async_register_card(self.hass))
        self.assertEqual(self.resources.async_items(), [item])
        yaml_items = [{"type": "module", "url": URL}]
        self.lovelace.resource_mode = "yaml"
        self.lovelace.resources = SimpleNamespace(async_items=lambda: yaml_items)
        self.assertTrue(await self.dashboard.async_register_card(self.hass))
        yaml_items.clear()
        self.assertFalse(await self.dashboard.async_register_card(self.hass))
        self.assertEqual(self.resources.created, 0)
        self.assertEqual(self.hass.saved, {})

    async def test_concurrent_dashboard_setup_creates_live_admin_panel_and_doors_view(self):
        setup = self.dashboard.async_setup_dashboard
        self.assertEqual(await asyncio.gather(setup(self.hass), setup(self.hass)), [True, True])
        config = self.lovelace.dashboards[PATH]
        self.assertIn(PATH, self.hass.panels)
        self.assertIs(config.config["require_admin"], True)
        self.assertEqual(config.content["views"][0]["path"], "doors")
        self.assertEqual(config.content["views"][0]["cards"], [CARD])
        self.assertEqual((self.dashboards.created, config.saves), (1, 1))
        self.assertTrue(self.hass.saved)

    async def test_existing_matching_dashboard_can_use_sections(self):
        content = {"views": [{"path": "doors", "sections": [{"cards": [CARD]}]}]}
        item = await self.add_dashboard(content=content)
        config = self.lovelace.dashboards[PATH]
        self.assertTrue(await self.dashboard.async_setup_dashboard(self.hass))
        await self.dashboard.async_cleanup(self.hass)
        self.assertIs(self.dashboards.items[item["id"]], item)
        self.assertEqual(config.content, content)
        self.assertEqual(config.saves, 0)
        self.assertEqual(self.hass.saved, {})

    async def test_occupied_path_does_not_create_or_reconfigure_a_dashboard(self):
        self.hass.panels.add(PATH)
        self.assertFalse(await self.dashboard.async_setup_dashboard(self.hass))
        self.assertEqual(self.dashboards.created, 0)
        self.hass.panels.clear()
        await self.add_dashboard(content={"views": [{"path": "elsewhere"}]})
        self.assertFalse(await self.dashboard.async_setup_dashboard(self.hass))
        self.assertEqual(self.lovelace.dashboards[PATH].saves, 0)

    async def test_in_flight_user_dashboard_creation_claims_the_path(self):
        user = asyncio.create_task(self.add_dashboard(content={"views": [{"path": "user"}]}))
        await asyncio.sleep(0)
        self.assertNotIn(PATH, self.hass.panels)
        self.assertFalse(await self.dashboard.async_setup_dashboard(self.hass))
        await user
        self.assertEqual(self.dashboards.created, 1)
        self.assertEqual(self.lovelace.dashboards[PATH].saves, 0)

    async def test_yaml_dashboard_is_usable_if_it_already_has_the_admin_doors_view(self):
        content = {"views": [{"path": "doors", "cards": [CARD]}]}
        metadata = {"require_admin": True, "url_path": PATH, "mode": "yaml"}

        async def async_load(force):
            self.assertFalse(force)
            return content

        self.lovelace.yaml_dashboards[PATH] = metadata
        self.lovelace.dashboards[PATH] = SimpleNamespace(config=metadata, async_load=async_load)
        self.hass.panels.add(PATH)
        self.assertTrue(await self.dashboard.async_setup_dashboard(self.hass))
        metadata["require_admin"] = False
        self.assertFalse(await self.dashboard.async_setup_dashboard(self.hass))
        self.assertEqual(self.dashboards.created, 0)
        self.assertEqual(self.hass.saved, {})

    async def test_absent_lovelace_or_dashboard_collection_is_unsupported(self):
        del self.hass.data["websocket_api"]
        self.assertFalse(await self.dashboard.async_setup_dashboard(self.hass))
        del self.hass.data["lovelace"]
        self.assertFalse(await self.dashboard.async_register_card(self.hass))
        await self.dashboard.async_cleanup(self.hass)

    async def test_cleanup_waits_for_final_removal_and_uses_stored_ownership(self):
        self.assertTrue(await self.dashboard.async_register_card(self.hass))
        self.assertTrue(await self.dashboard.async_setup_dashboard(self.hass))
        self.resources.items["other"] = {"id": "other", "type": "module", "url": "/local/other.js"}
        self.entries.append(object())
        await self.dashboard.async_cleanup(self.hass)
        self.assertIn(PATH, self.lovelace.dashboards)
        self.assertIn("resource-1", self.resources.items)
        self.entries.clear()
        self.hass.data = {key: self.hass.data[key] for key in ("lovelace", "websocket_api")}
        await self.dashboard.async_cleanup(self.hass)
        self.assertNotIn(PATH, self.lovelace.dashboards)
        self.assertEqual(list(self.resources.items), ["other"])
        self.assertEqual(self.hass.saved, {})

    async def test_cleanup_preserves_edited_resource_and_dashboard_metadata(self):
        self.assertTrue(await self.dashboard.async_register_card(self.hass))
        self.assertTrue(await self.dashboard.async_setup_dashboard(self.hass))
        self.resources.items["resource-1"]["url"] += "&user=true"
        item = self.dashboards.async_items()[0]
        item["title"] = "User's intercom"
        self.lovelace.dashboards[PATH].config = item.copy()
        await self.dashboard.async_cleanup(self.hass)
        self.assertIn("resource-1", self.resources.items)
        self.assertEqual(self.lovelace.dashboards[PATH].config["title"], "User's intercom")

    async def test_cleanup_preserves_user_added_cards(self):
        self.assertTrue(await self.dashboard.async_setup_dashboard(self.hass))
        config = self.lovelace.dashboards[PATH]
        config.content["views"][0]["cards"].append({"type": "entities"})
        await self.dashboard.async_cleanup(self.hass)
        self.assertIs(self.lovelace.dashboards[PATH], config)

    async def test_cleanup_does_not_claim_recreated_dashboard_with_reused_ha_id(self):
        self.assertTrue(await self.dashboard.async_setup_dashboard(self.hass))
        item = self.dashboards.async_items()[0]
        content = {"views": deepcopy(self.lovelace.dashboards[PATH].content["views"])}
        await self.dashboards.async_delete_item(item["id"])
        replacement = await self.dashboards.async_create_item(
            {key: value for key, value in item.items() if key != "id"}
        )
        self.assertEqual(replacement, item)
        self.lovelace.dashboards[PATH].content = content
        await self.dashboard.async_cleanup(self.hass)
        self.assertIn(PATH, self.lovelace.dashboards)
