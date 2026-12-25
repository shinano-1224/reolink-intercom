"""Contract tests runnable with the standard library and without a live HA host."""

import asyncio
from datetime import timedelta
from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "custom_components.reolink_intercom"


class Flow:
    def __init_subclass__(cls, domain):
        super().__init_subclass__()

    async_set_unique_id = AsyncMock()

    def _async_current_entries(self):
        return self.hass.config_entries.async_entries("reolink_intercom")

    def add_suggested_values_to_schema(self, schema, defaults):
        return schema

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}

    def async_abort(self, **kwargs):
        return {"type": "abort", **kwargs}

    def async_update_reload_and_abort(self, entry, **kwargs):
        return {"type": "reload", **kwargs}


class Coordinator:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, **kwargs):
        self.hass = hass
        self.update_interval = kwargs["update_interval"]
        self.data = None
        self.last_update_success = True

    async def async_refresh(self):
        try:
            self.data = await self._async_update_data()
        except UpdateFailed:
            self.last_update_success = False
        else:
            self.last_update_success = True

    async_config_entry_first_refresh = async_refresh


class CoordinatorEntity:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, coordinator):
        self.coordinator = coordinator

    @property
    def available(self):
        return self.coordinator.last_update_success


class UpdateFailed(Exception):
    pass


class HomeAssistantError(Exception):
    def __init__(self, *, translation_domain, translation_key):
        super().__init__(translation_key)


class ClientError(Exception):
    pass


class ConfigEntry:
    @classmethod
    def __class_getitem__(cls, item):
        return cls


class Required(str):
    def __new__(cls, key, **kwargs):
        return super().__new__(cls, key)


def module(name, **members):
    stub = ModuleType(name)
    stub.__dict__.update(members)
    return name, stub


class Event:
    @classmethod
    def __class_getitem__(cls, item):
        return cls


def fake_modules():
    selector = SimpleNamespace(
        BooleanSelector=lambda: bool,
        EntitySelector=lambda config: config,
        SelectSelector=lambda config: config,
        TextSelector=lambda config=None: config,
        TextSelectorType=SimpleNamespace(PASSWORD="password"),
    )
    entity_registry = SimpleNamespace(
        async_get=lambda hass: hass.entity_registry,
        EVENT_ENTITY_REGISTRY_UPDATED="entity_registry_updated",
        EventEntityRegistryUpdatedData=dict,
    )
    return dict([
        module("probatio", Schema=lambda value: value, Required=Required, Optional=Required),
        module("aiohttp", ClientError=ClientError, ClientSession=object, ClientTimeout=SimpleNamespace),
        module("homeassistant"),
        module("homeassistant.auth.permissions.const", POLICY_CONTROL="control"),
        module("homeassistant.config_entries", ConfigEntry=ConfigEntry, ConfigFlow=Flow,
               ConfigFlowResult=dict, ConfigEntryState=SimpleNamespace(LOADED="loaded")),
        module("homeassistant.const", ATTR_ENTITY_ID="entity_id", CONF_HOST="host",
               Platform=SimpleNamespace(BINARY_SENSOR="binary_sensor", BUTTON="button")),
        module("homeassistant.core", Event=Event, HomeAssistant=object, ServiceCall=object,
               callback=lambda func: func),
        module("homeassistant.exceptions", HomeAssistantError=HomeAssistantError,
               ServiceValidationError=HomeAssistantError, ConfigEntryError=HomeAssistantError,
               Unauthorized=PermissionError),
        module("homeassistant.components"),
        module("homeassistant.components.binary_sensor", BinarySensorEntity=type("BinarySensor", (), {}),
               BinarySensorDeviceClass=SimpleNamespace(CONNECTIVITY="connectivity")),
        module("homeassistant.components.button", ButtonEntity=type("Button", (), {})),
        module("homeassistant.components.http", StaticPathConfig=SimpleNamespace),
        module("homeassistant.helpers", config_validation=SimpleNamespace(entity_id=str),
               entity_registry=entity_registry, selector=selector),
        module("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: hass.session),
        module("homeassistant.helpers.device", async_entity_id_to_device=lambda hass, ref: hass.device),
        module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object),
        module("homeassistant.helpers.typing", ConfigType=dict),
        module("homeassistant.helpers.update_coordinator", CoordinatorEntity=CoordinatorEntity,
               DataUpdateCoordinator=Coordinator, UpdateFailed=UpdateFailed),
    ])


TOKEN = "abcdefghijklmnopqrstuvwxyz0123456789"
OFFICIAL_SLUG = "a1b2c3d4_reolink_intercom"
OFFICIAL_HOST = "a1b2c3d4-reolink-intercom"
CAMERA = "camera.entry"
VISITOR = "binary_sensor.entry_visitor"
SETTINGS = {
    "camera_entity_id": CAMERA,
    "visitor_entity_id": VISITOR,
    "camera_id": "gate",
    "addon_slug": "local_reolink_intercom",
    "host": "local-reolink-intercom",
    "control_token": TOKEN,
}
CAMERAS = {"cameras": [{"id": "gate", "label": "Gate", "calling": True}]}


def stub_trust(test):
    pairs = {
        (SETTINGS["addon_slug"], SETTINGS["host"]),
        (OFFICIAL_SLUG, OFFICIAL_HOST),
    }
    def valid_pair(slug, host):
        return (slug, host) in pairs

    trusted_target = AsyncMock(side_effect=lambda hass, slug, host: valid_pair(slug, host))
    test.enterContext(patch.dict(sys.modules, [module(
        f"{PACKAGE}.trust", async_trusted_target=trusted_target, valid_pair=valid_pair,
    )]))
    return trusted_target


def reply(status=200, payload=CAMERAS):
    response = SimpleNamespace(status=status, json=AsyncMock(return_value=payload))
    return AsyncMock(__aenter__=AsyncMock(return_value=response))


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(sys.modules, fake_modules()):
            cls.integration = import_module(PACKAGE)
            cls.api = import_module(f"{PACKAGE}.api")
            cls.flow = import_module(f"{PACKAGE}.config_flow")
            cls.binary_sensor = import_module(f"{PACKAGE}.binary_sensor")
            cls.button = import_module(f"{PACKAGE}.button")

    def setUp(self):
        self.trusted_target = stub_trust(self)
        self.entry = SimpleNamespace(
            entry_id="entry-id", unique_id="visitor-registry-id", data=dict(SETTINGS), state="loaded"
        )
        self.registry = {
            CAMERA: SimpleNamespace(id="camera-registry-id", entity_id=CAMERA, domain="camera",
                                    platform="reolink", device_id="doorbell", disabled=False),
            VISITOR: SimpleNamespace(id="visitor-registry-id", entity_id=VISITOR, domain="binary_sensor",
                                      platform="reolink", device_id="doorbell", disabled=False,
                                      translation_key="visitor"),
        }
        self.registry.update({value.id: value for value in self.registry.values()})
        self.hass = SimpleNamespace(
            data={}, device=object(), session=Mock(), entity_registry=SimpleNamespace(
                async_get=self.registry.get, entities=self.registry), bus=Mock(),
            config_entries=SimpleNamespace(async_entries=Mock(return_value=[]),
                                           async_loaded_entries=Mock(side_effect=lambda domain: [
                                               self.entry
                                           ] if self.entry.state == "loaded" else []),
                                           async_forward_entry_setups=AsyncMock(),
                                           async_unload_platforms_or_raise=AsyncMock()),
            http=SimpleNamespace(async_register_static_paths=AsyncMock()), services=Mock(),
        )
        self.hass.session.request.return_value = reply()

    async def test_config_flow_validates_remote_camera_and_local_entities(self):
        flow = self.flow.ReolinkIntercomConfigFlow()
        flow.hass = self.hass
        result = await flow.async_step_manual(dict(SETTINGS))
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["title"], "Gate")
        self.assertEqual(result["data"]["camera_id"], "gate")
        self.assertEqual(result["data"]["camera_entity_id"], "camera-registry-id")
        self.assertEqual(result["data"]["visitor_entity_id"], "visitor-registry-id")
        self.hass.session.request.assert_called_once()
        self.trusted_target.assert_awaited_once_with(self.hass, SETTINGS["addon_slug"], SETTINGS["host"])

        self.registry[VISITOR].device_id = "other-doorbell"
        result = await flow.async_step_manual(dict(SETTINGS))
        self.assertEqual(result["errors"]["visitor_entity_id"], "invalid_visitor")
        self.hass.session.request.assert_called_once()
        self.registry[VISITOR].device_id = "doorbell"

        for field, value, error in (
            ("host", "http://local-reolink-intercom", "invalid_host"),
            ("host", "127.0.0.1", "invalid_host"),
            ("host", "0x7f000001", "invalid_host"),
            ("host", "intercom.example.com", "invalid_host"),
            ("host", OFFICIAL_HOST, "invalid_host"),
            ("host", "local-reolink-intercom:8100", "invalid_host"),
            ("addon_slug", "other_reolink_intercom", "invalid_addon_slug"),
            ("control_token", "short", "invalid_token"),
            ("control_token", TOKEN + "☃", "invalid_token"),
            ("camera_id", "../gate", "invalid_camera_id"),
            ("camera_id", "missing", "camera_not_found"),
        ):
            with self.subTest(field=field, value=value):
                result = await flow.async_step_manual(dict(SETTINGS, **{field: value}))
                self.assertEqual(result["errors"][field], error)

        self.hass.session.request.return_value = reply(401)
        result = await flow.async_step_manual(dict(SETTINGS))
        self.assertEqual(result["errors"]["base"], "invalid_auth")

    async def test_manual_and_reconfigure_fail_closed_before_using_token(self):
        flow = self.flow.ReolinkIntercomConfigFlow()
        flow.hass = self.hass
        flow._get_reconfigure_entry = lambda: self.entry
        self.trusted_target.side_effect = None
        self.trusted_target.return_value = False

        for step, data in (
            (flow.async_step_manual, dict(SETTINGS, addon_slug=OFFICIAL_SLUG, host=OFFICIAL_HOST)),
            (flow.async_step_reconfigure, dict(SETTINGS, control_token="")),
            (flow.async_step_reconfigure, dict(SETTINGS, control_token=TOKEN[::-1])),
        ):
            with self.subTest(step=step.__name__, host=data["host"]):
                self.trusted_target.reset_mock()
                result = await step(data)
                self.assertEqual(result["errors"], {"base": "untrusted_target"})
                self.trusted_target.assert_awaited_once_with(self.hass, data["addon_slug"], data["host"])
                self.hass.session.request.assert_not_called()

    async def test_duplicate_config_and_token_reconfigure(self):
        flow = self.flow.ReolinkIntercomConfigFlow()
        flow.hass = self.hass
        self.hass.config_entries.async_entries.return_value = [self.entry]
        result = await flow.async_step_manual(dict(SETTINGS))
        self.assertEqual(result, {"type": "abort", "reason": "already_configured"})

        flow._get_reconfigure_entry = lambda: self.entry
        result = await flow.async_step_reconfigure(dict(SETTINGS, control_token=""))
        self.assertEqual(result["type"], "reload")
        self.assertEqual(result["data"]["control_token"], TOKEN)

    async def test_duplicate_camera_id_across_hosts(self):
        other = SimpleNamespace(
            unique_id="other-visitor-registry-id",
            data=dict(SETTINGS, host="other-intercom", camera_entity_id="other-camera-registry-id"),
        )
        self.entry.data["camera_id"] = "side-door"
        flow = self.flow.ReolinkIntercomConfigFlow()
        flow.hass = self.hass
        flow._get_reconfigure_entry = lambda: self.entry

        self.hass.config_entries.async_entries.return_value = [other]
        result = await flow.async_step_manual(dict(SETTINGS))
        self.assertEqual(result, {"type": "abort", "reason": "already_configured"})

        self.hass.config_entries.async_entries.return_value = [self.entry, other]
        result = await flow.async_step_reconfigure(dict(SETTINGS, control_token=""))
        self.assertEqual(result, {"type": "abort", "reason": "already_configured"})

    async def test_reconfigure_reuses_token_for_same_normalized_host(self):
        flow = self.flow.ReolinkIntercomConfigFlow()
        flow.hass = self.hass
        flow._get_reconfigure_entry = lambda: self.entry
        self.entry.data["host"] = " LOCAL-Reolink-Intercom. "
        data = dict(SETTINGS, host="local-REOLINK-intercom.")
        del data["control_token"]

        result = await flow.async_step_reconfigure(data)

        self.assertEqual(result["type"], "reload")
        self.assertEqual(result["data"]["host"], SETTINGS["host"])
        self.assertEqual(result["data"]["control_token"], TOKEN)
        args, kwargs = self.hass.session.request.call_args
        self.assertEqual(args, ("GET", "http://local-reolink-intercom:8100/v1/cameras"))
        self.assertEqual(kwargs["headers"], {"Authorization": f"Bearer {TOKEN}"})

    async def test_reconfigure_requires_token_for_different_host(self):
        flow = self.flow.ReolinkIntercomConfigFlow()
        flow.hass = self.hass
        flow._get_reconfigure_entry = lambda: self.entry
        flow.add_suggested_values_to_schema = Mock(wraps=flow.add_suggested_values_to_schema)
        data = dict(SETTINGS, addon_slug=OFFICIAL_SLUG, host=f" {OFFICIAL_HOST.upper()}. ")
        del data["control_token"]

        for token_fields in ({}, {"control_token": ""}, {"control_token": "short"}):
            with self.subTest(token_fields=token_fields):
                result = await flow.async_step_reconfigure(dict(data, **token_fields))
                self.assertEqual(result["errors"]["control_token"], "invalid_token")
                self.hass.session.request.assert_not_called()
                self.assertNotIn("control_token", flow.add_suggested_values_to_schema.call_args.args[1])

        new_token = TOKEN[::-1]
        result = await flow.async_step_reconfigure(dict(data, control_token=new_token))
        self.assertEqual(result["type"], "reload")
        self.assertEqual(result["data"]["host"], OFFICIAL_HOST)
        self.assertEqual(result["data"]["control_token"], new_token)
        self.hass.session.request.assert_called_once()
        self.trusted_target.assert_awaited_once_with(self.hass, OFFICIAL_SLUG, OFFICIAL_HOST)
        args, kwargs = self.hass.session.request.call_args
        self.assertEqual(args, ("GET", f"http://{OFFICIAL_HOST}:8100/v1/cameras"))
        self.assertEqual(kwargs["headers"], {"Authorization": f"Bearer {new_token}"})

    async def test_api_checks_status_and_payload_and_does_not_follow_redirects(self):
        client = self.api.IntercomClient(self.hass.session, SETTINGS["host"], TOKEN)
        self.assertTrue((await client.async_get_cameras())["gate"].calling)
        args, kwargs = self.hass.session.request.call_args
        self.assertEqual(args, ("GET", "http://local-reolink-intercom:8100/v1/cameras"))
        self.assertEqual(kwargs["headers"], {"Authorization": f"Bearer {TOKEN}"})
        self.assertFalse(kwargs["allow_redirects"])

        for response in (
            reply(302), reply(500), reply(payload=[]),
            reply(payload={"cameras": [{"id": "gate", "label": "Gate", "calling": 1}]}),
        ):
            self.hass.session.request.return_value = response
            with self.assertRaises(self.api.IntercomError):
                await client.async_get_cameras()

        self.hass.session.request.side_effect = TimeoutError
        with self.assertRaises(self.api.IntercomError):
            await client.async_get_cameras()

    async def test_entities_action_and_unload(self):
        self.entry.data.update(camera_entity_id="camera-registry-id", visitor_entity_id="visitor-registry-id")
        self.hass.config_entries.async_entries.return_value = [self.entry]
        await self.integration.async_setup(self.hass, {})
        static = self.hass.http.async_register_static_paths.await_args.args[0][0]
        self.assertEqual(static.url_path, "/reolink_intercom_static/reolink-intercom-card.js")
        self.assertEqual(Path(static.path), ROOT / "custom_components/reolink_intercom/www/reolink-intercom-card.js")
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.assertEqual(self.entry.runtime_data.update_interval, timedelta(seconds=2))

        entities = []
        await self.binary_sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        calling, connectivity = entities
        self.assertIs(calling.device_entry, self.hass.device)
        self.assertIs(connectivity.device_entry, self.hass.device)
        self.assertTrue(calling._attr_unique_id.endswith("_calling"))
        self.assertEqual(calling.extra_state_attributes, {
            key: SETTINGS[key] for key in ("camera_entity_id", "visitor_entity_id", "camera_id", "addon_slug")
        })
        self.assertTrue(calling.is_on)
        self.assertTrue(connectivity.is_on)

        await self.button.async_setup_entry(self.hass, self.entry, entities.extend)
        button = entities[-1]
        self.assertIs(button.device_entry, self.hass.device)
        handler = self.hass.services.async_register.call_args.args[2]
        self.hass.session.request.return_value = reply(204)
        call = SimpleNamespace(data={"entity_id": CAMERA}, context=SimpleNamespace(user_id=None))
        await handler(call)
        await button.async_press()
        requests = [call.args for call in self.hass.session.request.call_args_list]
        self.assertEqual(requests.count(("POST", "http://local-reolink-intercom:8100/v1/cameras/gate/hangup")), 2)

        self.hass.session.request.return_value = reply(503)
        await self.entry.runtime_data.async_refresh()
        self.assertFalse(connectivity.is_on)
        self.assertIsNone(calling.is_on)
        self.assertTrue(calling.available)
        self.assertEqual(calling.extra_state_attributes["visitor_entity_id"], VISITOR)

        self.registry[CAMERA].entity_id = "camera.renamed_entry"
        self.assertEqual(calling.extra_state_attributes["camera_entity_id"], "camera.renamed_entry")
        with self.assertRaises(HomeAssistantError):
            await handler(call)
        call.data["entity_id"] = "camera.renamed_entry"

        await self.integration.async_unload_entry(self.hass, self.entry)
        self.hass.config_entries.async_unload_platforms_or_raise.assert_awaited_once()
        self.entry.state = "not_loaded"
        with self.assertRaises(HomeAssistantError):
            await handler(call)
        self.hass.http.async_register_static_paths.assert_awaited_once()

    async def test_hangup_service_fails_on_non_204_response(self):
        await self.integration.async_setup(self.hass, {})
        await self.integration.async_setup_entry(self.hass, self.entry)
        handler = self.hass.services.async_register.call_args.args[2]
        call = SimpleNamespace(data={"entity_id": CAMERA}, context=SimpleNamespace(user_id=None))

        for status in (200, 307, 401, 403, 503):
            with self.subTest(status=status):
                self.hass.session.request.reset_mock()
                self.hass.session.request.return_value = reply(status)
                with self.assertRaisesRegex(HomeAssistantError, "hangup_failed"):
                    await handler(call)
                self.hass.session.request.assert_called_once()
                args, kwargs = self.hass.session.request.call_args
                self.assertEqual(args, ("POST", "http://local-reolink-intercom:8100/v1/cameras/gate/hangup"))
                self.assertFalse(kwargs["allow_redirects"])

    async def test_saved_target_is_revalidated_before_every_poll_and_hangup(self):
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.hass.session.request.assert_called_once()
        self.hass.session.request.reset_mock()
        self.trusted_target.reset_mock()
        self.trusted_target.side_effect = None
        self.trusted_target.return_value = False

        coordinator = self.entry.runtime_data
        await coordinator.async_refresh()
        self.assertFalse(coordinator.last_update_success)
        self.trusted_target.assert_awaited_once_with(self.hass, SETTINGS["addon_slug"], SETTINGS["host"])
        self.trusted_target.reset_mock()
        with self.assertRaisesRegex(HomeAssistantError, "untrusted_target"):
            await coordinator.async_hangup()
        self.trusted_target.assert_awaited_once_with(self.hass, SETTINGS["addon_slug"], SETTINGS["host"])
        self.hass.session.request.assert_not_called()

    async def test_concurrent_control_requests_share_only_the_in_flight_trust_check(self):
        await self.integration.async_setup_entry(self.hass, self.entry)
        self.trusted_target.reset_mock()
        self.hass.session.request.reset_mock()

        coordinator = self.entry.runtime_data
        await asyncio.gather(coordinator.async_refresh(), coordinator.async_refresh())

        self.trusted_target.assert_awaited_once_with(self.hass, SETTINGS["addon_slug"], SETTINGS["host"])
        self.assertEqual(self.hass.session.request.call_count, 2)
        await coordinator.async_refresh()
        self.assertEqual(self.trusted_target.await_count, 2)
