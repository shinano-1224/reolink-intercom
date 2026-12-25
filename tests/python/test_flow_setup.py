"""Guided setup and group reconfiguration contracts without a live HA host."""

import asyncio
from importlib import import_module
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_reolink_intercom import (
    OFFICIAL_HOST,
    OFFICIAL_SLUG,
    PACKAGE,
    fake_modules,
    module,
    reply,
    stub_trust,
)


ADDON = {
    "slug": "local_reolink_intercom",
    "host": "local-reolink-intercom",
    "ice_ip": "192.0.2.10",
    "name": "Reolink Intercom",
    "version": "1.1.2",
    "origin": "local",
}


class OnboardingError(Exception):
    def __init__(self, code):
        self.code = code


class GuidedFlowTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(sys.modules, fake_modules()):
            cls.config_flow = import_module(f"{PACKAGE}.config_flow")

    def setUp(self):
        self.trusted_target = stub_trust(self)
        self.entities = {}
        self.devices = {}
        self.entries = []
        self.discover = AsyncMock(return_value=dict(ADDON))
        self.provision = AsyncMock(side_effect=self.provisioned_data)
        onboarding = dict([module(
            f"{PACKAGE}.onboarding",
            async_discover=self.discover,
            async_provision=self.provision,
            OnboardingError=OnboardingError,
        )])
        modules = patch.dict(sys.modules, onboarding)
        modules.start()
        self.addCleanup(modules.stop)

        self.flow = self.make_flow()
        self.add_device("100a", "Front door", "front")
        self.add_device("200b", "Side door", "side")
        self.add_device("300c", "Garage", "garage", visitor_enabled=False)

    def make_flow(self):
        flow = self.config_flow.ReolinkIntercomConfigFlow()
        flow.context = {}
        flow.hass = SimpleNamespace(
            data={},
            device=object(),
            entity_registry=SimpleNamespace(
                entities=self.entities,
                async_get=self.get_entity,
            ),
            config_entries=SimpleNamespace(async_entries=lambda domain: self.entries),
            session=Mock(),
        )
        flow.async_set_unique_id = AsyncMock(
            side_effect=lambda uid: flow.context.update(unique_id=uid)
        )
        flow.async_show_menu = lambda **kwargs: {"type": "menu", **kwargs}
        return flow

    def get_entity(self, ref):
        return self.entities.get(ref) or next(
            (entity for entity in self.entities.values() if entity.id == ref), None
        )

    def add_device(self, device_id, label, prefix, *, visitor_enabled=True):
        self.devices[device_id] = SimpleNamespace(id=device_id, name=label, name_by_user=None)
        for domain, suffix, key, disabled in (
            ("camera", "_main", "main", False),
            ("camera", "_snapshots", "snapshots_sub", False),
            ("camera", "_sub", "sub", False),
            ("binary_sensor", "_visitor", "visitor", not visitor_enabled),
        ):
            entity_id = f"{domain}.{prefix}{suffix}"
            self.entities[entity_id] = SimpleNamespace(
                id=f"registry-{prefix}{suffix}", entity_id=entity_id, domain=domain,
                translation_key=key, device_id=device_id, platform="reolink", disabled=disabled,
            )

    async def provisioned_data(self, hass, addon, selections):
        return [
            {
                "camera_id": selection["camera_id"],
                "camera_entity_id": self.get_entity(selection["camera_entity_id"]).id,
                "visitor_entity_id": self.get_entity(selection["visitor_entity_id"]).id,
                "host": addon["host"],
                "addon_slug": addon["slug"],
                "control_token": "x" * 32,
            }
            for selection in selections
        ]

    def device_for_entity(self, hass, ref):
        entity = self.get_entity(ref)
        return self.devices.get(entity.device_id) if entity else None

    async def start(self):
        with patch.object(self.config_flow, "async_entity_id_to_device", self.device_for_entity):
            return await self.flow.async_step_user()

    async def select(self, *devices):
        with patch.object(self.config_flow, "async_entity_id_to_device", self.device_for_entity):
            return await self.flow.async_step_select_cameras({"cameras": list(devices)})

    async def confirm(self, **options):
        with patch.object(self.config_flow, "async_entity_id_to_device", self.device_for_entity):
            return await self.flow.async_step_confirm(options)

    async def assert_setup_menu(self, result, step_id):
        self.assertEqual(result, {
            "type": "menu", "step_id": step_id, "menu_options": ["user", "manual"],
        })
        # Core requires the menu's own handler and dispatches choices with no input.
        menu_step = getattr(self.flow, f"async_step_{result['step_id']}")
        self.assertEqual(await menu_step(None), result)
        manual = await self.flow.async_step_manual(None)
        self.assertEqual(manual["type"], "form")
        self.assertEqual(manual["step_id"], "manual")
        self.assertIn("control_token", manual["data_schema"])

    async def test_guided_setup_summarizes_before_provisioning_and_creates_one_entry(self):
        self.devices["100a"].name_by_user = "Main entrance"
        result = await self.start()
        self.assertEqual(result["step_id"], "select_cameras")
        self.assertEqual(result["data_schema"]["cameras"]["options"], [
            {"value": "100a", "label": "Main entrance"},
            {"value": "200b", "label": "Side door"},
        ])
        self.assertEqual(result["data_schema"]["cameras"]["multiple"], True)
        result = await self.select("100a", "200b", "100a")
        self.assertEqual(result["step_id"], "confirm")
        placeholders = result["description_placeholders"]
        self.assertEqual(placeholders["addon_slug"], ADDON["slug"])
        self.assertEqual(placeholders["addon_origin"], ADDON["origin"])
        self.assertEqual(placeholders["ice_ip"], ADDON["ice_ip"])
        for reference in ("Main entrance", "camera.front_sub", "binary_sensor.front_visitor"):
            self.assertIn(reference, placeholders["mappings"])
        self.provision.assert_not_awaited()

        result = await self.confirm(confirm=False, dashboard=True, blueprint=True)
        self.assertEqual(result["errors"], {"confirm": "confirmation_required"})
        self.provision.assert_not_awaited()

        result = await self.confirm(confirm=True, dashboard=False, blueprint=True)
        self.assertEqual(result["type"], "form")
        self.assertEqual(result["step_id"], "confirm")
        self.assertEqual(result["errors"], {"dashboard": "blueprint_requires_dashboard"})
        self.provision.assert_not_awaited()
        self.flow.async_set_unique_id.assert_not_awaited()

        result = await self.confirm(confirm=True, dashboard=False, blueprint=False)
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"]["camera_entity_id"], "registry-front_sub")
        self.assertEqual(result["data"]["visitor_entity_id"], "registry-front_visitor")
        self.assertEqual(result["data"]["camera_id"], "reolink-100a")
        self.assertEqual(result["data"]["additional_cameras"][0]["camera_id"], "reolink-200b")
        self.assertIs(result["data"]["dashboard"], False)
        self.assertIs(result["data"]["blueprint"], False)
        self.assertEqual(result["description"], "guided_no_dashboard")
        self.assertEqual(self.flow.context, {"unique_id": "registry-front_visitor"})
        self.provision.assert_awaited_once()

    async def test_confirm_shows_verified_repository_source(self):
        source = "https://github.com/shinano-1224/reolink-intercom"
        self.discover.return_value = dict(ADDON, slug=OFFICIAL_SLUG, host=OFFICIAL_HOST, origin=source)

        await self.start()
        result = await self.select("100a")

        self.assertEqual(result["description_placeholders"]["addon_origin"], source)
        self.provision.assert_not_awaited()

    async def test_other_stream_is_excluded_when_device_is_already_mapped(self):
        self.entries.append(SimpleNamespace(unique_id="registry-front_visitor", data={
            "camera_entity_id": "registry-front_main",
            "visitor_entity_id": "registry-front_visitor",
            "camera_id": "manual-front",
            "additional_cameras": [{
                "camera_entity_id": "registry-side_main",
                "visitor_entity_id": "registry-side_visitor",
                "camera_id": "manual-side",
            }],
        }))
        result = await self.start()
        await self.assert_setup_menu(result, "no_cameras")

        self.entries.clear()
        retry = await self.start()
        self.assertEqual(retry["step_id"], "select_cameras")
        self.provision.assert_not_awaited()

    async def test_missing_addon_keeps_manual_setup(self):
        self.discover.return_value = None
        result = await self.start()
        await self.assert_setup_menu(result, "addon_not_found")

        self.discover.return_value = dict(ADDON)
        retry = await self.start()
        self.assertEqual(retry["step_id"], "select_cameras")
        self.provision.assert_not_awaited()

    async def test_manual_fallback_is_available_when_addon_is_found(self):
        await self.start()
        result = await self.flow.async_step_select_cameras({"manual_setup": True})
        self.assertEqual(result["step_id"], "manual")
        self.assertIn("control_token", result["data_schema"])
        self.provision.assert_not_awaited()

    async def test_supervisor_event_uses_discovery_and_matches_slug(self):
        event = SimpleNamespace(slug=ADDON["slug"])
        with patch.object(self.config_flow, "async_entity_id_to_device", self.device_for_entity):
            result = await self.flow.async_step_hassio(event)
        self.assertEqual(result["step_id"], "select_cameras")
        self.discover.assert_awaited_once()
        self.provision.assert_not_awaited()

        result = await self.flow.async_step_hassio(SimpleNamespace(slug="other_slug"))
        self.assertEqual(result["reason"], "addon_not_found")

    async def test_stale_confirmation_does_not_provision(self):
        await self.start()
        await self.select("100a")
        self.entities["binary_sensor.front_visitor"].disabled = True
        result = await self.confirm(confirm=True, dashboard=True)
        self.assertEqual(result["errors"]["base"], "invalid_camera")
        self.provision.assert_not_awaited()

    async def test_confirm_checks_actual_returned_ids_for_conflicts(self):
        self.entries.append(SimpleNamespace(unique_id="different-visitor", data={
            "camera_entity_id": "different-camera",
            "visitor_entity_id": "different-visitor",
            "camera_id": "existing-id",
        }))
        await self.start()
        await self.select("100a")

        async def return_existing_id(*args):
            data = await self.provisioned_data(*args)
            data[0]["camera_id"] = "existing-id"
            return data

        self.provision.side_effect = return_existing_id
        result = await self.confirm(confirm=True, dashboard=True)
        self.assertEqual(result["errors"]["base"], "conflict")

    async def test_confirm_uses_unclaimed_existing_camera_id(self):
        await self.start()
        await self.select("100a")

        async def reuse_camera_id(*args):
            data = await self.provisioned_data(*args)
            data[0]["camera_id"] = "app-camera-id"
            return data

        self.provision.side_effect = reuse_camera_id
        result = await self.confirm(confirm=True)
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"]["camera_id"], "app-camera-id")
        self.assertEqual(result["description_placeholders"]["camera_id"], "app-camera-id")
        self.assertEqual(result["description"], "guided_dashboard")
        self.assertIs(result["data"]["dashboard"], True)
        self.assertIs(result["data"]["blueprint"], False)
        self.assertNotIn("additional_cameras", result["data"])

    async def test_confirm_maps_onboarding_errors_without_details(self):
        await self.start()
        await self.select("100a")
        for code in ("cannot_connect", "invalid_auth", "conflict", "invalid_camera", "busy",
                     "untrusted_target", "setup_failed", "unknown"):
            with self.subTest(code=code):
                self.provision.side_effect = OnboardingError(code)
                result = await self.confirm(confirm=True, dashboard=True)
                self.assertEqual(result["errors"]["base"], "setup_failed" if code == "unknown" else code)
                self.assertNotIn("control_token", str(result))

    async def test_group_reconfigure_updates_flags_without_remapping_or_provisioning(self):
        target = {"addon_slug": ADDON["slug"], "host": ADDON["host"]}
        secondary = dict(target, camera_id="side")
        entry = SimpleNamespace(data={
            **target,
            "dashboard": True,
            "blueprint": False,
            "camera_id": "front",
            "additional_cameras": [secondary],
        })
        self.flow._get_reconfigure_entry = lambda: entry
        result = await self.flow.async_step_reconfigure()
        self.assertEqual(result["step_id"], "reconfigure_group")
        self.assertEqual(set(result["data_schema"]), {"dashboard", "blueprint"})
        result = await self.flow.async_step_reconfigure({
            "dashboard": False, "blueprint": True,
        })
        self.assertEqual(result["type"], "form")
        self.assertEqual(result["step_id"], "reconfigure_group")
        self.assertEqual(result["errors"], {"dashboard": "blueprint_requires_dashboard"})
        self.trusted_target.assert_not_awaited()

        result = await self.flow.async_step_reconfigure_group({
            "dashboard": True, "blueprint": True,
        })
        self.assertEqual(result["type"], "reload")
        self.assertEqual(result["data_updates"], {"dashboard": True, "blueprint": True})
        self.assertEqual(entry.data["additional_cameras"], [secondary])
        self.trusted_target.assert_awaited_once_with(self.flow.hass, ADDON["slug"], ADDON["host"])
        self.provision.assert_not_awaited()
        self.flow.hass.session.request.assert_not_called()

    async def test_group_reconfigure_verifies_each_distinct_target_before_reload(self):
        entry = SimpleNamespace(data={
            "addon_slug": ADDON["slug"], "host": ADDON["host"],
            "additional_cameras": [{"addon_slug": OFFICIAL_SLUG, "host": OFFICIAL_HOST}],
        })
        self.flow._get_reconfigure_entry = lambda: entry
        self.trusted_target.side_effect = [True, False]

        result = await self.flow.async_step_reconfigure({"dashboard": True, "blueprint": False})

        self.assertEqual(result["errors"], {"base": "untrusted_target"})
        self.assertEqual([call.args for call in self.trusted_target.await_args_list], [
            (self.flow.hass, ADDON["slug"], ADDON["host"]),
            (self.flow.hass, OFFICIAL_SLUG, OFFICIAL_HOST),
        ])
        self.flow.hass.session.request.assert_not_called()

    async def test_manual_setup_cannot_claim_additional_camera_id(self):
        self.entries.append(SimpleNamespace(unique_id="another-visitor", data={
            "camera_id": "first",
            "additional_cameras": [{"camera_id": "side"}],
        }))
        self.flow.hass.session.request.return_value = reply(
            payload={"cameras": [{"id": "side", "label": "Side", "calling": False}]}
        )
        with patch.object(self.config_flow, "async_entity_id_to_device", self.device_for_entity):
            result = await self.flow.async_step_manual({
                "host": ADDON["host"], "addon_slug": ADDON["slug"],
                "camera_entity_id": "camera.front_sub",
                "visitor_entity_id": "binary_sensor.front_visitor",
                "camera_id": "side", "control_token": "x" * 32,
            })
        self.assertEqual(result["reason"], "already_configured")
        self.flow.hass.session.request.assert_not_called()

    async def test_concurrent_confirmation_only_one_request_can_provision(self):
        await self.start()
        await self.select("100a")
        other = self.make_flow()
        other.hass = self.flow.hass
        with patch.object(self.config_flow, "async_entity_id_to_device", self.device_for_entity):
            await other.async_step_user()
            await other.async_step_select_cameras({"cameras": ["100a"]})
        entered = asyncio.Event()
        release = asyncio.Event()

        async def pause_provisioning(*args):
            entered.set()
            await release.wait()
            return await self.provisioned_data(*args)

        async def finish_flow(flow):
            result = await flow.async_step_confirm({"confirm": True})
            if result["type"] == "create_entry":
                self.entries.append(SimpleNamespace(
                    unique_id=flow.context["unique_id"], data=result["data"]
                ))
            return result

        self.provision.side_effect = pause_provisioning
        with patch.object(self.config_flow, "async_entity_id_to_device", self.device_for_entity):
            first = asyncio.create_task(finish_flow(self.flow))
            await entered.wait()
            second = asyncio.create_task(finish_flow(other))
            await asyncio.sleep(0)
            release.set()
            first_result, second_result = await asyncio.gather(first, second)
        self.assertEqual(first_result["type"], "create_entry")
        self.assertEqual(second_result["errors"], {"base": "conflict"})
        self.provision.assert_awaited_once()
