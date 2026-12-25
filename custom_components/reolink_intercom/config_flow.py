"""Set up Reolink Intercom with existing Reolink devices."""

from __future__ import annotations

from asyncio import Lock
from collections.abc import Mapping
from html import escape
import re
from typing import TYPE_CHECKING, Any

import probatio

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device import async_entity_id_to_device

from .api import CAMERA_ID_PATTERN, IntercomAuthError, IntercomClient, IntercomError
from .const import (
    CONF_ADDON_SLUG,
    CONF_CAMERA_ENTITY_ID,
    CONF_CAMERA_ID,
    CONF_CONTROL_TOKEN,
    CONF_VISITOR_ENTITY_ID,
    DEFAULT_ADDON_SLUG,
    DEFAULT_HOST,
    DOMAIN,
)

if TYPE_CHECKING:
    from homeassistant.helpers.service_info.hassio import HassioServiceInfo

_TOKEN = re.compile(r"[!-~]{32,}")
_STREAM_ORDER = ("sub", "main", "ext", "snapshots_sub", "snapshots_main")
_SETUP_LOCK = f"{DOMAIN}_setup_lock"
_CAMERA_FIELDS = (CONF_CAMERA_ID, CONF_CAMERA_ENTITY_ID, CONF_VISITOR_ENTITY_ID)
_ENTRY_FIELDS = (*_CAMERA_FIELDS, CONF_ADDON_SLUG, CONF_HOST, CONF_CONTROL_TOKEN)
_ONBOARDING_ERRORS = {
    "cannot_connect", "invalid_auth", "conflict", "invalid_camera", "busy", "untrusted_target",
}


def _normalize_host(host: str) -> str:
    """Canonicalize host input before checking it against the app slug."""
    host = host.strip().removesuffix(".")
    return host.lower() if host.isascii() else host


def _stream_order(entity: er.RegistryEntry) -> tuple[int, str]:
    """Prefer Reolink's enabled video streams over snapshots."""
    key = (entity.translation_key or "").partition("_lens_")[0]
    priority = _STREAM_ORDER.index(key) if key in _STREAM_ORDER else len(_STREAM_ORDER)
    return priority, entity.id


class ReolinkIntercomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Link Reolink cameras and their visitor sensors to the add-on."""

    def __init__(self) -> None:
        self._addon: dict[str, str] | None = None
        self._selections: list[dict[str, str]] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Find the installed add-on before showing available cameras."""
        from .onboarding import async_discover

        self._addon = await async_discover(self.hass)
        if self._addon is None:
            return await self.async_step_addon_not_found()
        return await self.async_step_select_cameras()

    async def async_step_addon_not_found(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer retry and manual setup when the add-on is unavailable."""
        return self.async_show_menu(step_id="addon_not_found", menu_options=["user", "manual"])

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        """Start the guided flow when Supervisor announces the installed add-on."""
        from .onboarding import async_discover

        self._addon = await async_discover(self.hass)
        if self._addon is None or self._addon["slug"] != discovery_info.slug:
            return self.async_abort(reason="addon_not_found")
        return await self.async_step_select_cameras()

    def _mapping_keys(self, data: Mapping[str, Any]) -> set[tuple[str, str]]:
        """Identify a mapping by its camera ID, registry entities and device."""
        registry = er.async_get(self.hass)
        keys = {(CONF_CAMERA_ID, data[CONF_CAMERA_ID])} if CONF_CAMERA_ID in data else set()
        for field in (CONF_CAMERA_ENTITY_ID, CONF_VISITOR_ENTITY_ID):
            if ref := data.get(field):
                if entity := registry.async_get(ref):
                    keys.add((field, entity.id))
                    if entity.device_id:
                        keys.add(("device_id", entity.device_id))
                else:
                    keys.add((field, ref))
        return keys

    def _configured_keys(self, exclude: ConfigEntry | None = None) -> set[tuple[str, str]]:
        """Read mapped IDs across single entries and every camera in each group."""
        keys: set[tuple[str, str]] = set()
        for entry in self._async_current_entries():
            if entry is exclude:
                continue
            if entry.unique_id:
                keys.add((CONF_VISITOR_ENTITY_ID, entry.unique_id))
            for camera in (entry.data, *entry.data.get("additional_cameras", ())):
                keys.update(self._mapping_keys(camera))
        return keys

    def _camera_candidates(self) -> dict[str, dict[str, str]]:
        """Choose one enabled stream and visitor sensor per device."""
        cameras: dict[str, er.RegistryEntry] = {}
        visitors: dict[str, er.RegistryEntry] = {}
        registry = er.async_get(self.hass)
        for entity in registry.entities.values():
            if entity.platform != "reolink" or entity.disabled or not entity.device_id:
                continue
            device_id = entity.device_id
            if entity.domain == "camera":
                current = cameras.get(device_id)
                if current is None or _stream_order(entity) < _stream_order(current):
                    cameras[device_id] = entity
            elif entity.domain == "binary_sensor" and entity.translation_key == "visitor":
                if device_id not in visitors or entity.id < visitors[device_id].id:
                    visitors[device_id] = entity

        candidates = {}
        for device_id, camera in cameras.items():
            if (visitor := visitors.get(device_id)) is None or (
                device := async_entity_id_to_device(self.hass, camera.entity_id)
            ) is None:
                continue
            candidates[device_id] = {
                CONF_CAMERA_ENTITY_ID: camera.entity_id,
                CONF_VISITOR_ENTITY_ID: visitor.entity_id,
                CONF_CAMERA_ID: f"reolink-{device_id}",
                "label": device.name_by_user or device.name or camera.entity_id,
            }
        return candidates

    async def async_step_select_cameras(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the existing Reolink devices to link."""
        if user_input and user_input.get("manual_setup"):
            return await self.async_step_manual()

        configured = self._configured_keys()
        available = {
            device_id: camera for device_id, camera in self._camera_candidates().items()
            if self._mapping_keys(camera).isdisjoint(configured)
        }
        if not available:
            return await self.async_step_no_cameras()

        errors = {}
        if user_input is not None:
            selected = list(dict.fromkeys(user_input.get("cameras", [])))
            if selected and all(device_id in available for device_id in selected):
                self._selections = [available[device_id] for device_id in selected]
                return await self.async_step_confirm()
            errors["cameras"] = "invalid_camera" if selected else "no_selection"

        options = [
            {"value": device_id, "label": selection["label"]}
            for device_id, selection in sorted(
                available.items(), key=lambda pair: (pair[1]["label"].casefold(), pair[0])
            )
        ]
        return self.async_show_form(
            step_id="select_cameras",
            data_schema=probatio.Schema({
                probatio.Optional("cameras"): selector.SelectSelector({
                    "options": options, "multiple": True, "mode": "list",
                }),
                probatio.Optional("manual_setup", default=False): selector.BooleanSelector(),
            }),
            errors=errors,
            last_step=False,
        )

    async def async_step_no_cameras(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer retry and manual setup when there are no available cameras."""
        return self.async_show_menu(step_id="no_cameras", menu_options=["user", "manual"])

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Review the credential destination and provisioning plan."""
        if user_input and user_input.get("manual_setup"):
            return await self.async_step_manual()

        assert self._addon is not None
        errors = {}
        preferences = {}
        if user_input is not None:
            preferences = {
                key: user_input[key] for key in ("dashboard", "blueprint") if key in user_input
            }
            if user_input.get("confirm") is not True:
                errors["confirm"] = "confirmation_required"
            elif preferences.get("blueprint", False) and not preferences.get("dashboard", True):
                errors["dashboard"] = "blueprint_requires_dashboard"
            else:
                result = await self._async_provision(preferences)
                if not isinstance(result, str):
                    return result
                errors["base"] = result

        fields = {
            probatio.Required("confirm", default=False): selector.BooleanSelector(),
            probatio.Optional("dashboard", default=True): selector.BooleanSelector(),
            probatio.Optional("blueprint", default=False): selector.BooleanSelector(),
        }
        if "base" in errors:
            fields[probatio.Optional("manual_setup", default=False)] = selector.BooleanSelector()

        mappings = []
        for selection in self._selections:
            label = re.sub(r"([\\`*_[\]~|])", r"\\\1", escape(selection["label"]))
            label = " ".join(label.splitlines())
            mappings.append(
                f"- {label} · `{selection[CONF_CAMERA_ENTITY_ID]}` → "
                f"`{selection[CONF_VISITOR_ENTITY_ID]}` · `{selection[CONF_CAMERA_ID]}`"
            )
        return self.async_show_form(
            step_id="confirm",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(fields), preferences,
            ),
            errors=errors,
            description_placeholders={
                "addon_name": self._addon["name"],
                "addon_slug": self._addon["slug"],
                "addon_host": self._addon["host"],
                "addon_origin": self._addon["origin"],
                "ice_ip": self._addon["ice_ip"],
                "mappings": "\n".join(mappings),
            },
            last_step=True,
        )

    async def _async_provision(
        self, preferences: dict[str, bool]
    ) -> str | ConfigFlowResult:
        """Provision a reviewed selection and check the actual returned identities."""
        from .onboarding import OnboardingError, async_provision

        assert self._addon is not None
        async with self.hass.data.setdefault(_SETUP_LOCK, Lock()):
            registry = er.async_get(self.hass)
            configured = self._configured_keys()
            available = {
                tuple(camera[key] for key in _CAMERA_FIELDS)
                for camera in self._camera_candidates().values()
            }
            for camera in self._selections:
                if not self._mapping_keys(camera).isdisjoint(configured):
                    return "conflict"
                if tuple(camera[key] for key in _CAMERA_FIELDS) not in available:
                    return "invalid_camera"

            try:
                provisioned = await async_provision(self.hass, self._addon, self._selections)
            except OnboardingError as err:
                return err.code if err.code in _ONBOARDING_ERRORS else "setup_failed"

            if len(provisioned) != len(self._selections):
                return "setup_failed"
            configured = self._configured_keys()
            data = []
            for camera, selection in zip(provisioned, self._selections, strict=True):
                for field in (CONF_CAMERA_ENTITY_ID, CONF_VISITOR_ENTITY_ID):
                    entity = registry.async_get(selection[field])
                    if entity is None or camera.get(field) != entity.id:
                        return "invalid_camera"
                if (
                    not all(isinstance(camera.get(field), str) for field in _ENTRY_FIELDS)
                    or not CAMERA_ID_PATTERN.fullmatch(camera[CONF_CAMERA_ID])
                    or camera[CONF_ADDON_SLUG] != self._addon["slug"]
                    or camera[CONF_HOST] != self._addon["host"]
                ):
                    return "setup_failed"
                keys = self._mapping_keys(camera)
                if not keys.isdisjoint(configured):
                    return "conflict"
                configured.update(keys)
                data.append({field: camera[field] for field in _ENTRY_FIELDS})

            primary, *additional = data
            if additional:
                primary["additional_cameras"] = additional
            primary["dashboard"] = preferences.get("dashboard", True)
            primary["blueprint"] = preferences.get("blueprint", False)
            await self.async_set_unique_id(primary[CONF_VISITOR_ENTITY_ID])
            return self.async_create_entry(
                title=self._selections[0]["label"],
                data=primary,
                description="guided_dashboard" if primary["dashboard"] else "guided_no_dashboard",
                description_placeholders={"camera_id": primary[CONF_CAMERA_ID]},
            )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Link a camera already configured in the add-on."""
        return await self._async_step("manual", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update the mapping or replace the control token."""
        entry = self._get_reconfigure_entry()
        if entry.data.get("additional_cameras"):
            return await self.async_step_reconfigure_group(user_input)
        return await self._async_step("reconfigure", user_input, entry)

    async def async_step_reconfigure_group(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update shared settings while keeping all group mappings intact."""
        entry = self._get_reconfigure_entry()
        preferences = {field: entry.data.get(field, False) for field in ("dashboard", "blueprint")}
        errors = {}
        if user_input is not None:
            preferences = {field: user_input[field] for field in preferences}
            if preferences["blueprint"] and not preferences["dashboard"]:
                errors["dashboard"] = "blueprint_requires_dashboard"
            elif not await self._async_trusted_group(entry):
                errors["base"] = "untrusted_target"
            else:
                return self.async_update_reload_and_abort(entry, data_updates=preferences)
        return self.async_show_form(
            step_id="reconfigure_group",
            data_schema=probatio.Schema({
                probatio.Required(field, default=value): selector.BooleanSelector()
                for field, value in preferences.items()
            }),
            errors=errors,
            last_step=True,
        )

    async def _async_trusted_group(self, entry: ConfigEntry) -> bool:
        """Verify each distinct destination whose saved token will be reused on reload."""
        from .trust import async_trusted_target

        checked = set()
        for camera in (entry.data, *entry.data["additional_cameras"]):
            slug, host = camera.get(CONF_ADDON_SLUG), camera.get(CONF_HOST)
            if not isinstance(slug, str) or not isinstance(host, str):
                return False
            target = (slug, host)
            if target not in checked:
                if not await async_trusted_target(self.hass, slug, host):
                    return False
                checked.add(target)
        return True

    async def _async_step(
        self,
        step_id: str,
        user_input: dict[str, Any] | None,
        entry: ConfigEntry | None = None,
    ) -> ConfigFlowResult:
        registry = er.async_get(self.hass)
        defaults = {CONF_HOST: DEFAULT_HOST, CONF_ADDON_SLUG: DEFAULT_ADDON_SLUG}
        if entry:
            defaults.update(entry.data)
            for field in (CONF_CAMERA_ENTITY_ID, CONF_VISITOR_ENTITY_ID):
                if entity := registry.async_get(defaults[field]):
                    defaults[field] = entity.entity_id
                else:
                    defaults.pop(field)
        if user_input is not None:
            defaults.update(user_input)
        defaults.pop(CONF_CONTROL_TOKEN, None)

        errors: dict[str, str] = {}
        if user_input is not None:
            from .trust import async_trusted_target, valid_pair

            data = defaults.copy()
            camera = registry.async_get(data[CONF_CAMERA_ENTITY_ID])
            visitor = registry.async_get(data[CONF_VISITOR_ENTITY_ID])
            if (
                not camera
                or camera.platform != "reolink"
                or camera.domain != "camera"
                or camera.disabled
                or async_entity_id_to_device(self.hass, camera.entity_id) is None
            ):
                errors[CONF_CAMERA_ENTITY_ID] = "invalid_camera"
            if (
                not visitor
                or visitor.platform != "reolink"
                or visitor.domain != "binary_sensor"
                or visitor.translation_key != "visitor"
                or visitor.disabled
                or not visitor.device_id
                or (camera and visitor.device_id != camera.device_id)
            ):
                errors[CONF_VISITOR_ENTITY_ID] = "invalid_visitor"

            slug = data[CONF_ADDON_SLUG]
            host = data[CONF_HOST] = _normalize_host(data[CONF_HOST])
            if not valid_pair(slug, slug.replace("_", "-")):
                errors[CONF_ADDON_SLUG] = "invalid_addon_slug"
            elif not valid_pair(slug, host):
                errors[CONF_HOST] = "invalid_host"
            token = user_input.get(CONF_CONTROL_TOKEN) or ""
            saved_token_entry = entry if (
                not token
                and entry is not None
                and slug == entry.data[CONF_ADDON_SLUG]
                and host == _normalize_host(entry.data[CONF_HOST])
            ) else None
            if not CAMERA_ID_PATTERN.fullmatch(data[CONF_CAMERA_ID]):
                errors[CONF_CAMERA_ID] = "invalid_camera_id"
            if saved_token_entry is None and not _TOKEN.fullmatch(token):
                errors[CONF_CONTROL_TOKEN] = "invalid_token"

            if not errors:
                data[CONF_CAMERA_ENTITY_ID] = camera.id
                data[CONF_VISITOR_ENTITY_ID] = visitor.id
                keys = self._mapping_keys(data)
                async with self.hass.data.setdefault(_SETUP_LOCK, Lock()):
                    if not keys.isdisjoint(self._configured_keys(exclude=entry)):
                        return self.async_abort(reason="already_configured")

                    if not await async_trusted_target(self.hass, slug, host):
                        errors["base"] = "untrusted_target"
                    elif saved_token_entry is not None:
                        token = saved_token_entry.data.get(CONF_CONTROL_TOKEN)
                        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
                            errors[CONF_CONTROL_TOKEN] = "invalid_token"

                    if not errors:
                        data[CONF_CONTROL_TOKEN] = token
                        client = IntercomClient(async_get_clientsession(self.hass), host, token)
                        try:
                            cameras = await client.async_get_cameras()
                        except IntercomAuthError:
                            errors["base"] = "invalid_auth"
                        except IntercomError:
                            errors["base"] = "cannot_connect"
                        else:
                            if (camera_info := cameras.get(data[CONF_CAMERA_ID])) is None:
                                errors[CONF_CAMERA_ID] = "camera_not_found"
                            else:
                                await self.async_set_unique_id(visitor.id)
                                if entry:
                                    return self.async_update_reload_and_abort(
                                        entry, unique_id=visitor.id, title=camera_info.label, data=data
                                    )
                                data["dashboard"] = False
                                return self.async_create_entry(
                                    title=camera_info.label, data=data, description="guided_no_dashboard"
                                )

        visitors = [
            entity.entity_id
            for entity in registry.entities.values()
            if entity.platform == "reolink"
            and entity.domain == "binary_sensor"
            and entity.translation_key == "visitor"
            and not entity.disabled
        ]
        token_field = probatio.Optional if entry else probatio.Required
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({
                    probatio.Required(CONF_CAMERA_ENTITY_ID): selector.EntitySelector(
                        {"filter": {"domain": "camera", "integration": "reolink"}}
                    ),
                    probatio.Required(CONF_VISITOR_ENTITY_ID): selector.EntitySelector({
                        "filter": {"domain": "binary_sensor", "integration": "reolink"},
                        "include_entities": visitors,
                    }),
                    probatio.Required(CONF_CAMERA_ID): selector.TextSelector(),
                    probatio.Required(CONF_ADDON_SLUG, default=DEFAULT_ADDON_SLUG): selector.TextSelector(),
                    probatio.Required(CONF_HOST, default=DEFAULT_HOST): selector.TextSelector(),
                    token_field(CONF_CONTROL_TOKEN): selector.TextSelector(
                        {"type": selector.TextSelectorType.PASSWORD}
                    ),
                }),
                defaults,
            ),
            errors=errors,
        )
