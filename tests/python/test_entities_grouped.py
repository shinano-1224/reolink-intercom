"""Grouped entity and optional UI lifecycle contracts without a live HA host."""

from importlib import import_module
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_reolink_intercom import (
    PACKAGE,
    HomeAssistantError,
    OFFICIAL_HOST,
    OFFICIAL_SLUG,
    SETTINGS,
    fake_modules,
    module,
    reply,
    stub_trust,
)


class GroupedEntryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.card = AsyncMock(return_value=True)
        self.dashboard = AsyncMock(return_value=True)
        self.cleanup = AsyncMock()
        self.blueprint = AsyncMock(return_value=True)
        self.notify = Mock()
        self.devices = {f"camera.{name}": object() for name in ("front", "side")}
        modules = fake_modules()
        modules.update([
            module(
                f"{PACKAGE}.dashboard",
                async_register_card=self.card,
                async_setup_dashboard=self.dashboard,
                async_cleanup=self.cleanup,
            ),
            module(f"{PACKAGE}.blueprint", async_install_blueprint=self.blueprint),
            module("homeassistant.components.persistent_notification", async_create=self.notify),
        ])
        self.enterContext(patch.dict(sys.modules, modules))
        self.trusted_target = stub_trust(self)
        self.integration = import_module(PACKAGE)
        coordinator = import_module(f"{PACKAGE}.coordinator")
        self.sensors = import_module(f"{PACKAGE}.binary_sensor")
        self.buttons = import_module(f"{PACKAGE}.button")

        self.registry = {
            f"{kind}-{name}-uuid": SimpleNamespace(entity_id=f"{domain}.{name}")
            for name in ("front", "side")
            for kind, domain in (("camera", "camera"), ("visitor", "binary_sensor"))
        }
        self.entry = SimpleNamespace(
            entry_id="group",
            data=dict(self.camera("front"), additional_cameras=[self.camera("side")]),
        )
        self.hass = SimpleNamespace(
            data={}, session=Mock(),
            entity_registry=SimpleNamespace(async_get=self.registry.get),
            http=SimpleNamespace(async_register_static_paths=AsyncMock()), services=Mock(),
            config_entries=SimpleNamespace(
                async_entries=Mock(return_value=[self.entry]),
                async_loaded_entries=Mock(return_value=[self.entry]),
                async_forward_entry_setups=AsyncMock(),
                async_unload_platforms_or_raise=AsyncMock(),
            ),
        )
        self.hass.session.request.return_value = reply(payload={"cameras": [
            {"id": "front", "label": "Front", "calling": True},
            {"id": "side", "label": "Side", "calling": False},
        ]})
        self.enterContext(patch.object(
            coordinator, "async_entity_id_to_device",
            side_effect=lambda hass, entity_id: self.devices.get(entity_id),
        ))

    @staticmethod
    def camera(name):
        slug, host = (SETTINGS["addon_slug"], SETTINGS["host"]) if name == "front" else (
            OFFICIAL_SLUG, OFFICIAL_HOST,
        )
        return {
            "host": host, "addon_slug": slug, "camera_id": name,
            "camera_entity_id": f"camera-{name}-uuid", "visitor_entity_id": f"visitor-{name}-uuid",
            "control_token": SETTINGS["control_token"],
        }

    async def test_all_entities_attach_to_their_camera_and_hangup_follows_registry(self):
        await self.integration.async_setup(self.hass, {})
        await self.integration.async_setup_entry(self.hass, self.entry)
        sensors, buttons = [], []
        await self.sensors.async_setup_entry(self.hass, self.entry, sensors.extend)
        await self.buttons.async_setup_entry(self.hass, self.entry, buttons.extend)

        self.assertEqual(len(sensors), 4)
        self.assertEqual(len(buttons), 2)
        calling = {
            entity.extra_state_attributes["camera_id"]: entity
            for entity in sensors
            if entity._attr_translation_key == "calling"
        }
        self.assertTrue(calling["front"].is_on)
        self.assertFalse(calling["side"].is_on)
        self.assertIsNot(calling["front"].coordinator, calling["side"].coordinator)
        self.assertEqual(calling["front"]._attr_unique_id, "group_calling")
        self.assertEqual(buttons[0]._attr_unique_id, "group_hangup")
        self.assertEqual(len({entity._attr_unique_id for entity in sensors + buttons}), 6)
        for entity in sensors + buttons:
            self.assertIs(entity.device_entry, self.devices[f"camera.{entity.coordinator.camera_id}"])
        self.assertEqual(calling["side"].extra_state_attributes, {
            "camera_entity_id": "camera.side", "visitor_entity_id": "binary_sensor.side",
            "camera_id": "side", "addon_slug": OFFICIAL_SLUG,
        })
        self.assertEqual([request.args for request in self.hass.session.request.call_args_list], [
            ("GET", f"http://{SETTINGS['host']}:8100/v1/cameras"),
            ("GET", f"http://{OFFICIAL_HOST}:8100/v1/cameras"),
        ])

        self.hass.session.request.return_value = reply(204)
        self.registry["camera-side-uuid"].entity_id = "camera.renamed_side"
        call = SimpleNamespace(data={"entity_id": "camera.side"}, context=SimpleNamespace(user_id=None))
        hangup = self.hass.services.async_register.call_args.args[2]
        with self.assertRaisesRegex(HomeAssistantError, "camera_not_configured"):
            await hangup(call)
        call.data["entity_id"] = "camera.renamed_side"
        await hangup(call)
        await buttons[1].async_press()
        posts = [request.args for request in self.hass.session.request.call_args_list
                 if request.args[0] == "POST"]
        self.assertEqual(posts, [("POST", f"http://{OFFICIAL_HOST}:8100/v1/cameras/side/hangup")] * 2)

    async def test_untrusted_saved_secondary_never_uses_control_token(self):
        self.entry.data["additional_cameras"][0]["host"] = "elsewhere.example.com"
        await self.integration.async_setup_entry(self.hass, self.entry)
        front, side = self.entry.runtime_data
        self.assertTrue(front.last_update_success)
        self.assertFalse(side.last_update_success)
        self.trusted_target.assert_awaited_with(self.hass, OFFICIAL_SLUG, "elsewhere.example.com")
        self.hass.session.request.assert_called_once()
        self.assertEqual(
            self.hass.session.request.call_args.args,
            ("GET", f"http://{SETTINGS['host']}:8100/v1/cameras"),
        )

        with self.assertRaisesRegex(HomeAssistantError, "untrusted_target"):
            await side.async_hangup()
        self.hass.session.request.assert_called_once()

    async def test_missing_secondary_camera_stops_platform_setup(self):
        del self.registry["camera-side-uuid"]
        with self.assertRaisesRegex(HomeAssistantError, "camera_missing"):
            await self.integration.async_setup_entry(self.hass, self.entry)
        self.hass.config_entries.async_forward_entry_setups.assert_not_awaited()

    async def test_optional_ui_hooks_run_after_platforms_and_cleanup_only_on_last_removal(self):
        self.entry.data.update(dashboard=True, blueprint=True)

        async def setup_dashboard(hass):
            hass.config_entries.async_forward_entry_setups.assert_awaited_once()
            self.card.assert_awaited_with(hass)
            return True

        self.dashboard.side_effect = setup_dashboard
        await self.integration.async_setup(self.hass, {})
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.dashboard.assert_awaited_once_with(self.hass)
        self.blueprint.assert_awaited_once_with(self.hass)
        self.notify.assert_not_called()

        await self.integration.async_unload_entry(self.hass, self.entry)
        self.hass.config_entries.async_unload_platforms_or_raise.assert_awaited_once()
        self.cleanup.assert_not_awaited()
        self.hass.config_entries.async_entries.return_value = [SimpleNamespace(entry_id="other")]
        await self.integration.async_remove_entry(self.hass, self.entry)
        self.cleanup.assert_not_awaited()
        self.hass.config_entries.async_entries.return_value = []
        await self.integration.async_remove_entry(self.hass, self.entry)
        self.cleanup.assert_awaited_once_with(self.hass)

    async def test_readd_after_last_removal_registers_card_before_dashboard(self):
        self.entry.data["dashboard"] = True
        card_registered = False

        async def register_card(hass):
            nonlocal card_registered
            card_registered = True
            return True

        async def setup_dashboard(hass):
            self.assertTrue(card_registered)
            return True

        async def cleanup(hass):
            nonlocal card_registered
            card_registered = False

        self.card.side_effect = register_card
        self.dashboard.side_effect = setup_dashboard
        self.cleanup.side_effect = cleanup
        await self.integration.async_setup(self.hass, {})
        await self.integration.async_setup_entry(self.hass, self.entry)
        await self.integration.async_unload_entry(self.hass, self.entry)
        self.hass.config_entries.async_entries.return_value = []
        await self.integration.async_remove_entry(self.hass, self.entry)
        self.assertFalse(card_registered)

        readded = SimpleNamespace(entry_id="readded", data=self.entry.data.copy())
        self.hass.config_entries.async_entries.return_value = [readded]
        await self.integration.async_setup_entry(self.hass, readded)
        self.assertTrue(card_registered)
        self.assertEqual(self.dashboard.await_count, 2)
        self.hass.http.async_register_static_paths.assert_awaited_once()
        self.notify.assert_not_called()

    async def test_dashboard_failure_skips_blueprint_without_failing_entry(self):
        self.entry.data.update(dashboard=True, blueprint=True)
        self.dashboard.side_effect = RuntimeError

        await self.integration.async_setup_entry(self.hass, self.entry)

        self.hass.config_entries.async_forward_entry_setups.assert_awaited_once()
        self.dashboard.assert_awaited_once_with(self.hass)
        self.blueprint.assert_not_awaited()
        self.notify.assert_called_once()
        self.assertIn("再読み込み", self.notify.call_args.args[1])
        self.assertIn("ブループリント", self.notify.call_args.args[1])

    async def test_card_failure_skips_dashboard_and_blueprint(self):
        self.entry.data.update(dashboard=True, blueprint=True)
        self.card.return_value = False

        await self.integration.async_setup_entry(self.hass, self.entry)

        self.card.assert_awaited_once_with(self.hass)
        self.dashboard.assert_not_awaited()
        self.blueprint.assert_not_awaited()
        self.notify.assert_called_once()
        self.assertIn("再読み込み", self.notify.call_args.args[1])

    async def test_blueprint_only_entry_still_installs_blueprint(self):
        self.entry.data["blueprint"] = True

        await self.integration.async_setup_entry(self.hass, self.entry)

        self.dashboard.assert_not_awaited()
        self.blueprint.assert_awaited_once_with(self.hass)

    async def test_unspecified_optional_ui_is_not_created(self):
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.card.assert_awaited_once_with(self.hass)
        self.dashboard.assert_not_awaited()
        self.blueprint.assert_not_awaited()
