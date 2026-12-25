"""Exercise automatic setup against the pinned HA and Supervisor client interfaces."""

import asyncio
from copy import deepcopy
from importlib import import_module
from ipaddress import ip_address
from secrets import token_urlsafe
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from test_reolink_intercom import PACKAGE, fake_modules, module


class SupervisorError(Exception):
    pass


class SupervisorAuthenticationError(SupervisorError):
    pass


class SupervisorForbiddenError(SupervisorError):
    pass


class SupervisorNotFoundError(SupervisorError):
    pass


SLUG = "local_reolink_intercom"
HOST = "local-reolink-intercom"
REPO_SLUG = "a1b2c3d4"
OFFICIAL_SLUG = f"{REPO_SLUG}_reolink_intercom"
OFFICIAL_HOST = OFFICIAL_SLUG.replace("_", "-")
OFFICIAL_SOURCE = "https://github.com/shinano-1224/reolink-intercom"
ICE_IP = "192.168.20.4"
TARGET = {
    "origin": "local",    "slug": SLUG,
    "host": HOST,
    "ice_ip": ICE_IP,
    "name": "Reolink Intercom",
    "version": "1.1.2",
}


class ProvisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.options = {
            "cameras": [],
            "ice_ip": "",
            "ha_origin": "https://ha.example.test",
            "control_token": "",
        }
        self.original = deepcopy(self.options)
        self.info = SimpleNamespace(
            slug=SLUG,
            hostname=HOST,
            name=TARGET["name"],
            version=TARGET["version"],
            repository="local",
            available=True,
            detached=False,
            state="stopped",
        )
        self.installed = [self.info]
        self.addons = SimpleNamespace(
            list=AsyncMock(side_effect=lambda: self.installed),
            addon_info=AsyncMock(side_effect=self.read_info),
            set_addon_options=AsyncMock(side_effect=self.set_options),
            start_addon=AsyncMock(side_effect=self.start),
            restart_addon=AsyncMock(side_effect=self.start),
            stop_addon=AsyncMock(side_effect=self.stop),
        )
        self.repository = SimpleNamespace(
            slug=REPO_SLUG, source=OFFICIAL_SOURCE, url="https://web.example.test",
            name="Intercom", maintainer="Intercom",
        )
        self.store = SimpleNamespace(repository_info=AsyncMock(return_value=self.repository))
        self.network = AsyncMock(return_value=[ip_address(ICE_IP), ip_address("::1")])
        modules = fake_modules()
        modules.update([
            module("aiohasupervisor"),
            module("aiohasupervisor.exceptions", SupervisorError=SupervisorError,
                   SupervisorAuthenticationError=SupervisorAuthenticationError,
                   SupervisorForbiddenError=SupervisorForbiddenError,
                   SupervisorNotFoundError=SupervisorNotFoundError),
            module("aiohasupervisor.models", AddonsOptions=SimpleNamespace),
            module("homeassistant.components.hassio", get_supervisor_client=Mock(
                return_value=SimpleNamespace(addons=self.addons, store=self.store)
            )),
            module("homeassistant.components.network", async_get_enabled_source_ips=self.network),
        ])
        self.enterContext(patch.dict(sys.modules, modules))
        self.onboarding = import_module(f"{PACKAGE}.onboarding")
        self.entities = {}
        self.native = {}
        self.entries = []
        self.hass = SimpleNamespace(
            config=SimpleNamespace(components={"hassio"}),
            config_entries=SimpleNamespace(
                async_get_entry=self.native.get, async_entries=lambda _: self.entries
            ),
            data={},
            entity_registry=SimpleNamespace(async_get=self.entities.get),
            device=SimpleNamespace(via_device_id=None),
            session=SimpleNamespace(request=Mock(side_effect=self.control)),
        )
        self.runtime = deepcopy(self.options)
        self.calling = set()
        self.reject_control = False
        self.pick = self.add_camera("gate", "192.168.20.8")

    def read_info(self, slug):
        for app in self.installed:
            if app.slug == slug:
                return SimpleNamespace(**vars(app), options=deepcopy(self.options))
        raise SupervisorNotFoundError

    def add_camera(self, camera_id, host):
        camera = f"camera.{camera_id}"
        visitor = f"binary_sensor.{camera_id}_visitor"
        self.native[camera_id] = SimpleNamespace(
            domain="reolink",
            data={"host": host, "username": token_urlsafe(), "password": token_urlsafe()},
        )
        for entity_id, domain in [(camera, "camera"), (visitor, "binary_sensor")]:
            self.entities[entity_id] = SimpleNamespace(
                id=uuid4().hex, entity_id=entity_id, domain=domain, platform="reolink",
                device_id=camera_id, config_entry_id=camera_id, disabled=False,
                translation_key="visitor" if entity_id == visitor else None,
            )
        return {"camera_entity_id": camera, "visitor_entity_id": visitor,
                "camera_id": camera_id, "label": camera_id.capitalize()}

    def set_options(self, slug, options):
        self.assertEqual(slug, self.info.slug)
        self.options = deepcopy(options.config)

    def start(self, slug):
        self.assertEqual(slug, self.info.slug)
        self.info.state = "started"
        self.runtime = deepcopy(self.options)

    def stop(self, slug):
        self.assertEqual(slug, self.info.slug)
        self.info.state = "stopped"
        self.runtime = None

    def control(self, method, url, *, headers, allow_redirects, timeout):
        self.assertEqual(method, "GET")
        self.assertEqual(url, f"http://{self.info.hostname}:8100/v1/cameras")
        self.assertFalse(allow_redirects)
        authenticated = bool(self.runtime.get("control_token")) and (
            headers["Authorization"] == f"Bearer {self.runtime['control_token']}"
        )
        status = 200 if authenticated and not self.reject_control else 401
        data = {"cameras": [
            {"id": camera["id"], "label": camera["label"], "calling": camera["id"] in self.calling}
            for camera in self.runtime["cameras"]
        ]}
        response = SimpleNamespace(status=status, json=AsyncMock(return_value=data))
        return AsyncMock(__aenter__=AsyncMock(return_value=response))

    async def assert_error(self, code, *, addon=None, selections=None):
        with self.assertRaises(self.onboarding.OnboardingError) as raised:
            await self.onboarding.async_provision(
                self.hass, addon if addon is not None else TARGET,
                selections if selections is not None else [self.pick],
            )
        self.assertEqual(raised.exception.code, code)
        self.assertEqual(str(raised.exception), code)

    async def test_discovery_checks_trust_and_unambiguous_ha_network(self):
        self.assertEqual(await self.onboarding.async_discover(self.hass), TARGET)
        for overrides in (
            {"repository": "deadbeef"}, {"name": "Reolink Intercom Copy"},
            {"slug": "bad_reolink_intercom"}, {"hostname": "alternate-host"},
            {"version": "1.1.1"}, {"detached": True},
        ):
            with self.subTest(overrides=overrides), patch.multiple(self.info, **overrides):
                self.assertIsNone(await self.onboarding.async_discover(self.hass))
        self.installed.append(self.info)
        self.assertIsNone(await self.onboarding.async_discover(self.hass))
        self.installed.pop()
        self.network.return_value = [ip_address(ICE_IP), ip_address("10.0.0.1")]
        self.assertIsNone(await self.onboarding.async_discover(self.hass))
        self.options["ice_ip"] = ICE_IP
        self.assertEqual(await self.onboarding.async_discover(self.hass), TARGET)
        self.hass.config.components.clear()
        self.assertIsNone(await self.onboarding.async_discover(self.hass))

    def use_official_addon(self):
        self.info.slug = OFFICIAL_SLUG
        self.info.hostname = OFFICIAL_HOST
        self.info.repository = REPO_SLUG
        return {**TARGET, "slug": OFFICIAL_SLUG, "host": OFFICIAL_HOST, "origin": OFFICIAL_SOURCE}

    async def test_discovery_supports_both_versions_from_local_and_official(self):
        for version in ("1.1.2", "1.1.3"):
            self.info.version = version
            self.assertEqual(
                await self.onboarding.async_discover(self.hass), {**TARGET, "version": version}
            )
        self.store.repository_info.assert_not_awaited()
        official = self.use_official_addon()
        for version in ("1.1.2", "1.1.3"):
            self.info.version = version
            self.assertEqual(
                await self.onboarding.async_discover(self.hass), {**official, "version": version}
            )
        self.store.repository_info.assert_awaited_with(REPO_SLUG)

    async def test_official_addon_provisions_using_its_slug_and_hostname(self):
        official = self.use_official_addon()
        self.info.version = official["version"] = "1.1.3"
        [result] = await self.onboarding.async_provision(self.hass, official, [self.pick])
        self.assertEqual((result["addon_slug"], result["host"]), (OFFICIAL_SLUG, OFFICIAL_HOST))
        self.addons.set_addon_options.assert_awaited_once()
        self.assertEqual(self.addons.set_addon_options.await_args.args[0], OFFICIAL_SLUG)
        self.addons.start_addon.assert_awaited_once_with(OFFICIAL_SLUG)
        self.hass.session.request.assert_called_once()

    async def test_automatic_setup_refuses_multiple_trusted_addons(self):
        official = self.use_official_addon()
        self.installed.append(SimpleNamespace(
            **{**vars(self.info), "slug": SLUG, "hostname": HOST, "repository": "local"}
        ))
        self.assertIsNone(await self.onboarding.async_discover(self.hass))
        await self.assert_error("conflict", addon=official)
        self.addons.set_addon_options.assert_not_awaited()
        self.hass.session.request.assert_not_called()
        self.repository.source = "https://github.com/another-owner/reolink-intercom"
        self.repository.url = OFFICIAL_SOURCE
        self.assertEqual(await self.onboarding.async_discover(self.hass), TARGET)

    async def test_official_addon_rechecks_repository_after_confirmation(self):
        official = self.use_official_addon()
        self.assertEqual(await self.onboarding.async_discover(self.hass), official)
        self.repository.source = "https://github.com/another-owner/reolink-intercom"
        self.repository.url = OFFICIAL_SOURCE
        await self.assert_error("conflict", addon=official)
        self.store.repository_info.side_effect = SupervisorNotFoundError
        await self.assert_error("conflict", addon=official)
        self.addons.set_addon_options.assert_not_awaited()
        self.hass.session.request.assert_not_called()

    async def test_stale_supervisor_info_blocks_options_write(self):
        official = self.use_official_addon()
        for changes in (
            {"slug": SLUG}, {"repository": "deadbeef"}, {"version": "1.1.3"},
            {"hostname": OFFICIAL_HOST + ".example.test"}, {"available": False},
            {"detached": True},
        ):
            with self.subTest(changes=changes):
                original = self.read_info(OFFICIAL_SLUG)
                changed = self.read_info(OFFICIAL_SLUG)
                vars(changed).update(changes)
                self.addons.addon_info.side_effect = [original, changed]
                await self.assert_error("conflict", addon=official)
        self.addons.set_addon_options.assert_not_awaited()
        self.hass.session.request.assert_not_called()

    async def test_repository_removed_after_write_blocks_start_and_rollback(self):
        official = self.use_official_addon()

        def write_then_remove_repo(slug, options):
            self.set_options(slug, options)
            self.store.repository_info.side_effect = SupervisorNotFoundError

        self.addons.set_addon_options.side_effect = write_then_remove_repo
        await self.assert_error("setup_failed", addon=official)
        self.addons.set_addon_options.assert_awaited_once()
        self.addons.start_addon.assert_not_awaited()
        self.hass.session.request.assert_not_called()

    async def test_official_addon_rolls_back_after_failed_control(self):
        official = self.use_official_addon()
        self.reject_control = True
        await self.assert_error("invalid_auth", addon=official)
        self.addons.stop_addon.assert_awaited_once_with(OFFICIAL_SLUG)
        self.assertEqual(self.options, self.original)
        self.assertEqual(self.addons.set_addon_options.await_count, 2)

    async def test_repository_changed_after_rollback_stop_blocks_options_restore(self):
        official = self.use_official_addon()

        def stop_then_change_repo(slug):
            self.stop(slug)
            self.repository.source = "https://github.com/another-owner/reolink-intercom"

        self.addons.stop_addon.side_effect = stop_then_change_repo
        self.reject_control = True
        await self.assert_error("setup_failed", addon=official)
        self.addons.stop_addon.assert_awaited_once_with(OFFICIAL_SLUG)
        self.addons.set_addon_options.assert_awaited_once()

    async def test_repository_changed_after_start_blocks_control_request(self):
        official = self.use_official_addon()

        def start_then_change_repo(slug):
            self.start(slug)
            self.repository.source = "https://github.com/another-owner/reolink-intercom"

        self.addons.start_addon.side_effect = start_then_change_repo
        await self.assert_error("setup_failed", addon=official)
        self.hass.session.request.assert_not_called()
        self.addons.stop_addon.assert_not_awaited()
        self.addons.set_addon_options.assert_awaited_once()

    async def test_approved_identity_and_network_must_still_match(self):
        for key, value in (
            ("slug", "other"), ("host", "other"), ("name", "other"),
            ("version", "1.1.1"), ("ice_ip", "192.168.20.5"),
        ):
            with self.subTest(key=key):
                await self.assert_error("conflict", addon={**TARGET, key: value})
        self.addons.set_addon_options.assert_not_awaited()
        self.hass.session.request.assert_not_called()

    async def test_new_cameras_write_once_in_order_and_verify_control(self):
        second = self.add_camera("porch", "192.168.20.9")
        results = await self.onboarding.async_provision(self.hass, TARGET, [second, self.pick])
        self.assertEqual([entry["camera_id"] for entry in results], ["porch", "gate"])
        self.assertEqual(self.options["ice_ip"], ICE_IP)
        self.assertEqual(self.options["ha_origin"], self.original["ha_origin"])
        for selection, entry, configured in zip([second, self.pick], results, self.options["cameras"]):
            self.assertEqual(set(entry), {"camera_id", "camera_entity_id", "visitor_entity_id",
                                          "control_token", "host", "addon_slug"})
            self.assertEqual(entry["host"], HOST)
            self.assertEqual(entry["addon_slug"], SLUG)
            for field in ("camera_entity_id", "visitor_entity_id"):
                self.assertEqual(entry[field], self.entities[selection[field]].id)
            self.assertTrue(entry["control_token"] == self.options["control_token"])
            self.assertGreaterEqual(len(entry["control_token"]), 32)
            credentials = self.native[selection["camera_id"]].data
            self.assertTrue(all(configured[field] == credentials[field] for field in credentials))
        self.addons.set_addon_options.assert_awaited_once()
        self.addons.start_addon.assert_awaited_once_with(SLUG)
        self.addons.restart_addon.assert_not_awaited()
        self.hass.session.request.assert_called_once()

    async def test_same_device_and_native_entry_are_required(self):
        visitor = self.entities[self.pick["visitor_entity_id"]]
        for overrides in (
            {"device_id": "other"}, {"config_entry_id": "other"}, {"disabled": True},
            {"translation_key": "motion"}, {"platform": "other"},
        ):
            with self.subTest(overrides=overrides), patch.multiple(visitor, **overrides):
                await self.assert_error("invalid_camera")
        await self.assert_error("invalid_camera", selections=[
            {**self.pick, "camera_entity_id": self.entities[self.pick["camera_entity_id"]].id}
        ])
        with patch.object(self.hass.device, "via_device_id", "recorder"):
            await self.assert_error("invalid_camera")
        self.addons.set_addon_options.assert_not_awaited()

    async def test_existing_host_reuses_actual_id_without_writes(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.options["cameras"].append({
            **self.native["gate"].data, "id": "existing", "label": "Existing settings",
        })
        self.start(SLUG)
        self.calling.add("existing")
        [result] = await self.onboarding.async_provision(self.hass, TARGET, [self.pick])
        self.assertEqual(result["camera_id"], "existing")
        self.assertTrue(result["control_token"] == self.options["control_token"])
        self.addons.set_addon_options.assert_not_awaited()
        self.addons.restart_addon.assert_not_awaited()

    async def test_stopped_already_configured_app_starts_without_writes(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.options["cameras"].append({
            **self.native["gate"].data, "id": "gate", "label": "Gate",
        })
        await self.onboarding.async_provision(self.hass, TARGET, [self.pick])
        self.addons.set_addon_options.assert_not_awaited()
        self.addons.start_addon.assert_awaited_once_with(SLUG)
        self.addons.restart_addon.assert_not_awaited()

    async def test_running_without_token_or_with_a_call_cannot_restart(self):
        self.start(SLUG)
        await self.assert_error("busy")
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.options["cameras"].append({
            **self.native["gate"].data, "id": "gate", "label": "Gate",
        })
        self.start(SLUG)
        self.calling.add("gate")
        second = self.add_camera("porch", "192.168.20.9")
        await self.assert_error("busy", selections=[second])
        self.addons.set_addon_options.assert_not_awaited()
        self.addons.restart_addon.assert_not_awaited()

    async def test_idle_running_app_restarts_once_and_keeps_existing_token(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.start(SLUG)
        original_token = self.options["control_token"]
        await self.onboarding.async_provision(self.hass, TARGET, [self.pick])
        self.addons.set_addon_options.assert_awaited_once()
        self.addons.restart_addon.assert_awaited_once_with(SLUG)
        self.addons.start_addon.assert_not_awaited()
        self.assertTrue(self.options["control_token"] == original_token)
        self.assertEqual(self.hass.session.request.call_count, 3)

    async def test_call_started_while_saving_options_prevents_restart(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.options["cameras"].append({
            **self.native["gate"].data, "id": "gate", "label": "Gate",
        })
        self.start(SLUG)
        original = deepcopy(self.options)
        second = self.add_camera("porch", "192.168.20.9")

        def start_call_after_write(slug, options):
            self.set_options(slug, options)
            self.calling.add("gate")

        self.addons.set_addon_options.side_effect = start_call_after_write
        await self.assert_error("busy", selections=[second])
        self.addons.restart_addon.assert_not_awaited()
        self.assertTrue(self.options == original)

    async def test_global_id_collision_in_grouped_entry_is_rejected(self):
        self.entries.append(SimpleNamespace(data={
            "camera_id": "elsewhere", "additional_cameras": [{"camera_id": "gate"}],
        }))
        await self.assert_error("conflict")
        self.addons.set_addon_options.assert_not_awaited()

    async def test_global_id_collision_with_different_host_is_rejected(self):
        self.options["cameras"].append({
            **self.native["gate"].data, "id": "gate", "label": "Other gate", "host": "192.168.20.10",
        })
        await self.assert_error("conflict")
        self.addons.set_addon_options.assert_not_awaited()

    async def test_failed_first_control_stops_app_before_restoring_and_can_retry(self):
        def restore_only_after_stop(slug, options):
            self.assertEqual(self.info.state, "stopped")
            self.set_options(slug, options)

        self.addons.set_addon_options.side_effect = restore_only_after_stop
        self.reject_control = True
        await self.assert_error("invalid_auth")
        self.assertTrue(self.options == self.original)
        self.assertEqual(self.addons.set_addon_options.await_count, 2)
        self.addons.stop_addon.assert_awaited_once_with(SLUG)
        self.assertIsNone(self.runtime)

        self.reject_control = False
        [result] = await self.onboarding.async_provision(self.hass, TARGET, [self.pick])
        self.assertEqual(result["camera_id"], "gate")
        self.assertEqual(self.info.state, "started")

    async def test_failed_control_stops_app_started_without_an_options_write(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.options["cameras"].append({
            **self.native["gate"].data, "id": "gate", "label": "Gate",
        })
        self.reject_control = True
        await self.assert_error("invalid_auth")
        self.addons.stop_addon.assert_awaited_once_with(SLUG)
        self.addons.set_addon_options.assert_not_awaited()

    async def test_failed_control_leaves_concurrent_options_and_app_running(self):
        def change_options_after_start(slug):
            self.start(slug)
            self.options["ha_origin"] = "https://updated.example.test"

        self.addons.start_addon.side_effect = change_options_after_start
        self.reject_control = True
        await self.assert_error("setup_failed")
        self.assertEqual(self.options["ha_origin"], "https://updated.example.test")
        self.addons.stop_addon.assert_not_awaited()
        self.addons.set_addon_options.assert_awaited_once()

    async def test_concurrent_start_while_saving_does_not_lose_running_token(self):
        def start_after_write(slug, options):
            self.set_options(slug, options)
            self.start(slug)

        self.addons.set_addon_options.side_effect = start_after_write
        await self.assert_error("setup_failed")
        self.assertTrue(self.options == self.runtime)
        self.addons.start_addon.assert_not_awaited()
        self.addons.stop_addon.assert_not_awaited()
        self.addons.set_addon_options.assert_awaited_once()

    async def test_failed_verification_leaves_fresh_app_with_a_live_call_running(self):
        second = self.add_camera("porch", "192.168.20.9")

        def start_with_call(slug):
            self.start(slug)
            self.runtime["cameras"].pop()
            self.calling.add("gate")

        self.addons.start_addon.side_effect = start_with_call
        await self.assert_error("setup_failed", selections=[self.pick, second])
        self.addons.stop_addon.assert_not_awaited()
        self.addons.set_addon_options.assert_awaited_once()

    async def test_failed_verification_keeps_observed_call_if_control_becomes_unavailable(self):
        second = self.add_camera("porch", "192.168.20.9")

        def control_with_call_then_reject(*args, **kwargs):
            self.runtime["cameras"] = self.runtime["cameras"][:1]
            self.calling.add("gate")
            response = self.control(*args, **kwargs)
            self.reject_control = True
            return response

        self.hass.session.request.side_effect = control_with_call_then_reject
        await self.assert_error("setup_failed", selections=[self.pick, second])
        self.addons.stop_addon.assert_not_awaited()
        self.addons.set_addon_options.assert_awaited_once()

    async def test_rollback_rechecks_options_after_stopping_app(self):
        def stop_and_change_options(slug):
            self.stop(slug)
            self.options["ha_origin"] = "https://updated.example.test"

        self.addons.stop_addon.side_effect = stop_and_change_options
        self.reject_control = True
        await self.assert_error("setup_failed")
        self.assertEqual(self.options["ha_origin"], "https://updated.example.test")
        self.addons.set_addon_options.assert_awaited_once()

    async def test_failed_verification_restarts_idle_app_with_original_options(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.start(SLUG)
        original = deepcopy(self.options)
        second = self.add_camera("porch", "192.168.20.9")

        def start_without_new_camera_once(slug):
            self.start(slug)
            if self.addons.restart_addon.await_count == 1:
                self.runtime["cameras"].pop()

        self.addons.restart_addon.side_effect = start_without_new_camera_once
        await self.assert_error("setup_failed", selections=[self.pick, second])
        self.assertTrue(self.options == self.runtime == original)
        self.assertEqual(self.info.state, "started")
        self.assertEqual(self.addons.restart_addon.await_count, 2)

    async def test_failed_restart_that_stops_app_starts_it_with_original_options(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.start(SLUG)
        original = deepcopy(self.options)

        def stop_and_fail(slug):
            self.stop(slug)
            raise SupervisorError("details withheld")

        self.addons.restart_addon.side_effect = stop_and_fail
        await self.assert_error("setup_failed")
        self.assertTrue(self.options == self.runtime == original)
        self.assertEqual(self.info.state, "started")
        self.addons.start_addon.assert_awaited_once_with(SLUG)

    async def test_failed_verification_restores_running_options_without_interrupting_call(self):
        self.options.update(ice_ip=ICE_IP, control_token=token_urlsafe())
        self.options["cameras"].append({
            **self.native["gate"].data, "id": "gate", "label": "Gate",
        })
        self.start(SLUG)
        original = deepcopy(self.options)
        second = self.add_camera("porch", "192.168.20.9")

        def restart_with_call(slug):
            self.start(slug)
            self.runtime["cameras"].pop()
            self.calling.add("gate")

        self.addons.restart_addon.side_effect = restart_with_call
        await self.assert_error("setup_failed", selections=[second])
        self.assertTrue(self.options == original)
        self.addons.restart_addon.assert_awaited_once_with(SLUG)
        self.addons.stop_addon.assert_not_awaited()

    async def test_failed_write_after_apply_restores_original_options(self):
        def apply_and_fail_once(slug, options):
            self.set_options(slug, options)
            if self.addons.set_addon_options.await_count == 1:
                raise SupervisorError("details withheld")
        self.addons.set_addon_options.side_effect = apply_and_fail_once
        await self.assert_error("setup_failed")
        self.assertTrue(self.options == self.original)
        self.assertEqual(self.addons.set_addon_options.await_count, 2)
        self.addons.start_addon.assert_not_awaited()

    async def test_cancelled_start_and_rollback_settle_under_provision_lock(self):
        starting = asyncio.Event()
        finish_start = asyncio.Event()
        stopping = asyncio.Event()
        finish_stop = asyncio.Event()

        async def delayed_start(slug):
            starting.set()
            await finish_start.wait()
            self.start(slug)

        async def delayed_stop(slug):
            stopping.set()
            await finish_stop.wait()
            self.stop(slug)

        self.addons.start_addon.side_effect = delayed_start
        self.addons.stop_addon.side_effect = delayed_stop
        provision = asyncio.create_task(
            self.onboarding.async_provision(self.hass, TARGET, [self.pick])
        )
        try:
            await asyncio.wait_for(starting.wait(), timeout=2)
            provision.cancel()
            finish_start.set()
            await asyncio.wait_for(stopping.wait(), timeout=2)
            provision.cancel()
            await asyncio.sleep(0)
            self.assertFalse(provision.done())
            self.assertTrue(self.hass.data[self.onboarding._LOCK_KEY].locked())
            self.addons.set_addon_options.assert_awaited_once()
        finally:
            finish_start.set()
            finish_stop.set()
            with self.assertRaises(asyncio.CancelledError):
                await provision
        self.assertTrue(self.options == self.original)
        self.assertEqual(self.info.state, "stopped")

    async def test_cancelled_write_settles_before_options_are_restored(self):
        writing = asyncio.Event()
        finish = asyncio.Event()

        async def delayed_write(slug, options):
            if self.addons.set_addon_options.await_count == 1:
                writing.set()
                await finish.wait()
            self.set_options(slug, options)

        self.addons.set_addon_options.side_effect = delayed_write
        provision = asyncio.create_task(
            self.onboarding.async_provision(self.hass, TARGET, [self.pick])
        )
        await asyncio.wait_for(writing.wait(), timeout=2)
        provision.cancel()
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await provision
        self.assertTrue(self.options == self.original)
        self.assertEqual(self.addons.set_addon_options.await_count, 2)
        self.addons.start_addon.assert_not_awaited()
