"""Discover and provision the installed intercom app after admin confirmation."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from ipaddress import IPv4Address
import re
from secrets import token_urlsafe
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device import async_entity_id_to_device

from .api import CAMERA_ID_PATTERN, Camera, IntercomAuthError, IntercomClient, IntercomError
from .const import (
    CONF_ADDON_SLUG,
    CONF_CAMERA_ENTITY_ID,
    CONF_CAMERA_ID,
    CONF_CONTROL_TOKEN,
    CONF_VISITOR_ENTITY_ID,
    DOMAIN,
)
from .trust import _OFFICIAL_SOURCE, _async_trusted_addon, _matches_addon

if TYPE_CHECKING:
    from aiohasupervisor import SupervisorClient
    from aiohasupervisor.models import InstalledAddonComplete

    from homeassistant.core import HomeAssistant


_HOST_PATTERN = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?")
_TOKEN_PATTERN = re.compile(r"[!-~]{32,}")
_LOCK_KEY = f"{DOMAIN}_provision_lock"


class OnboardingError(Exception):
    """A safe error code for the setup flow."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _async_ice_ip(hass: HomeAssistant, configured: Any) -> str:
    from homeassistant.components.network import async_get_enabled_source_ips

    try:
        ips = await async_get_enabled_source_ips(hass)
    except (HomeAssistantError, OSError, ValueError):
        raise OnboardingError("cannot_connect") from None

    candidates = {
        str(ip)
        for ip in ips
        if isinstance(ip, IPv4Address)
        and not (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
        )
    }
    if configured:
        if isinstance(configured, str) and configured in candidates:
            return configured
    elif len(candidates) == 1:
        return candidates.pop()
    raise OnboardingError("conflict")


async def _async_target(
    hass: HomeAssistant,
) -> tuple[SupervisorClient, InstalledAddonComplete, dict[str, str]]:
    if "hassio" not in hass.config.components:
        raise OnboardingError("cannot_connect")

    # Supervisor installs this dependency only on supervised systems.
    from aiohasupervisor.exceptions import (
        SupervisorAuthenticationError,
        SupervisorError,
        SupervisorForbiddenError,
        SupervisorNotFoundError,
    )

    from homeassistant.components.hassio import get_supervisor_client

    try:
        client = get_supervisor_client(hass)
        matches = []
        for candidate in await client.addons.list():
            if not _matches_addon(candidate, candidate.slug):
                continue
            app = await _async_trusted_addon(
                client, candidate.slug, candidate.slug.replace("_", "-")
            )
            if app is not None and app.version == candidate.version:
                matches.append(app)
        if len(matches) != 1:
            raise OnboardingError("conflict")
        app = matches[0]
    except (SupervisorAuthenticationError, SupervisorForbiddenError):
        raise OnboardingError("invalid_auth") from None
    except SupervisorNotFoundError:
        raise OnboardingError("conflict") from None
    except (SupervisorError, KeyError, ValueError):
        raise OnboardingError("cannot_connect") from None
    if not isinstance(app.options, dict):
        raise OnboardingError("conflict")

    target = {
        "slug": app.slug,
        "host": app.hostname,
        "ice_ip": await _async_ice_ip(hass, app.options.get("ice_ip")),
        "name": app.name,
        "version": app.version,
        "origin": "local" if app.repository == "local" else _OFFICIAL_SOURCE,
    }
    return client, app, target


async def async_discover(hass: HomeAssistant) -> dict[str, str] | None:
    """Report the trusted installed app and HA IPv4 for admin confirmation."""
    try:
        _, _, target = await _async_target(hass)
    except OnboardingError:
        return None
    return target


def _camera_records(
    hass: HomeAssistant, selection: dict[str, Any]
) -> tuple[dict[str, str], dict[str, str]]:
    registry = er.async_get(hass)
    camera_id = selection.get(CONF_CAMERA_ID)
    label = selection.get("label")
    camera_entity_id = selection.get(CONF_CAMERA_ENTITY_ID)
    visitor_entity_id = selection.get(CONF_VISITOR_ENTITY_ID)
    if (
        not isinstance(camera_id, str)
        or not CAMERA_ID_PATTERN.fullmatch(camera_id)
        or not isinstance(label, str)
        or not label.strip()
        or not isinstance(camera_entity_id, str)
        or not isinstance(visitor_entity_id, str)
        or not (camera := registry.async_get(camera_entity_id))
        or not (visitor := registry.async_get(visitor_entity_id))
        or camera.entity_id != camera_entity_id
        or visitor.entity_id != visitor_entity_id
        or camera.domain != "camera"
        or visitor.domain != "binary_sensor"
        or visitor.translation_key != "visitor"
        or camera.platform != "reolink"
        or visitor.platform != "reolink"
        or camera.disabled
        or visitor.disabled
        or not camera.device_id
        or camera.device_id != visitor.device_id
        or not camera.config_entry_id
        or camera.config_entry_id != visitor.config_entry_id
        or not (entry := hass.config_entries.async_get_entry(camera.config_entry_id))
        or entry.domain != "reolink"
    ):
        raise OnboardingError("invalid_camera")

    # The app's fixed RTSP channel is for directly configured cameras.
    device = async_entity_id_to_device(hass, camera.entity_id)
    if (
        device is None
        or getattr(device, "parent_device_id", None) is not None
        or device.via_device_id is not None
    ):
        raise OnboardingError("invalid_camera")

    data = {field: entry.data.get(field) for field in ("host", "username", "password")}
    if any(not isinstance(value, str) or not value for value in data.values()):
        raise OnboardingError("invalid_camera")
    if not _HOST_PATTERN.fullmatch(data["host"]) or ".." in data["host"]:
        raise OnboardingError("invalid_camera")
    return {"id": camera_id, "label": label, **data}, {
        CONF_CAMERA_ENTITY_ID: camera.id,
        CONF_VISITOR_ENTITY_ID: visitor.id,
    }


def _camera_mappings(
    hass: HomeAssistant, existing: list, selections: list[dict[str, Any]]
) -> tuple[list, list[dict[str, str]]]:
    if not selections:
        raise OnboardingError("invalid_camera")

    by_id: set[str] = set()
    by_host: dict[str, str] = {}
    for camera in existing:
        if (
            not isinstance(camera, dict)
            or not isinstance(camera_id := camera.get("id"), str)
            or not CAMERA_ID_PATTERN.fullmatch(camera_id)
            or not isinstance(host := camera.get("host"), str)
            or not host
            or host.lower() in by_host
            or camera_id in by_id
        ):
            raise OnboardingError("conflict")
        by_id.add(camera_id)
        by_host[host.lower()] = camera_id

    fields = (CONF_CAMERA_ID, CONF_CAMERA_ENTITY_ID, CONF_VISITOR_ENTITY_ID)
    used = {field: set() for field in fields}
    for entry in hass.config_entries.async_entries(DOMAIN):
        for mapping in (entry.data, *entry.data.get("additional_cameras", ())):
            for field in fields:
                if value := mapping.get(field):
                    used[field].add(value)

    cameras = list(existing)
    mappings = []
    for selection in selections:
        camera, mapping = _camera_records(hass, selection)
        host = camera["host"].lower()
        if host in by_host:
            camera_id = by_host[host]
        elif (camera_id := camera["id"]) in by_id:
            raise OnboardingError("conflict")
        else:
            cameras.append(camera)
            by_host[host] = camera_id
            by_id.add(camera_id)
        mapping[CONF_CAMERA_ID] = camera_id
        for field in fields:
            if mapping[field] in used[field]:
                raise OnboardingError("conflict")
            used[field].add(mapping[field])
        mappings.append(mapping)
    return cameras, mappings


async def _async_control_cameras(
    client: SupervisorClient,
    app: InstalledAddonComplete,
    options: dict,
    control: IntercomClient,
    *,
    wait_for_start: bool = False,
) -> dict[str, Camera]:
    try:
        async with asyncio.timeout(15 if wait_for_start else None):
            while True:
                await _async_require_target(client, app, options)
                try:
                    return await control.async_get_cameras()
                except IntercomAuthError:
                    raise
                except IntercomError:
                    if not wait_for_start:
                        raise
                    await asyncio.sleep(0.5)
    except IntercomAuthError:
        raise OnboardingError("invalid_auth") from None
    except (IntercomError, TimeoutError):
        raise OnboardingError("cannot_connect") from None


async def _async_check_idle(
    client: SupervisorClient, app: InstalledAddonComplete, options: dict, control: IntercomClient
) -> None:
    cameras = await _async_control_cameras(client, app, options, control)
    if any(camera.calling for camera in cameras.values()):
        raise OnboardingError("busy")


async def _async_current_app(
    client: SupervisorClient, app: InstalledAddonComplete
) -> InstalledAddonComplete:
    current = await _async_trusted_addon(client, app.slug, app.hostname)
    if current is None or current.version != app.version:
        raise OnboardingError("conflict")
    return current


async def _async_require_target(
    client: SupervisorClient, app: InstalledAddonComplete, options: dict, state: str | None = None
) -> None:
    current = await _async_current_app(client, app)
    if current.options != options:
        raise OnboardingError("conflict")
    if state is not None and current.state != state:
        raise OnboardingError("busy")


async def _async_settle(task: asyncio.Task[None]) -> None:
    """Keep a Supervisor mutation or rollback under the lock until it settles."""
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((task,))
        if not task.cancelled():
            task.exception()
        raise


async def _async_restore(
    client: SupervisorClient,
    app: InstalledAddonComplete,
    applied: dict,
    control: IntercomClient,
    lifecycle: asyncio.Task[None] | None,
    *,
    control_verified: bool,
) -> None:
    from aiohasupervisor.exceptions import SupervisorError
    from aiohasupervisor.models import AddonsOptions

    try:
        original = app.options
        current = await _async_current_app(client, app)
        if lifecycle is None and current.options == original:
            return
        if current.options != applied or current.state not in ("started", "stopped"):
            raise OnboardingError("setup_failed")
        state = current.state
        if lifecycle is None:
            if state != app.state:
                raise OnboardingError("setup_failed")
        elif app.state == "stopped" and state == "started":
            try:
                await _async_check_idle(client, app, applied, control)
            except OnboardingError as err:
                # A fresh start can fail before its control endpoint is reachable.
                if control_verified or err.code not in {"cannot_connect", "invalid_auth"}:
                    raise
            await _async_require_target(client, app, applied, "started")
            await client.addons.stop_addon(app.slug)
            state = "stopped"
            await _async_require_target(client, app, applied, state)
        elif app.state == "started" and state == "stopped":
            if not lifecycle.cancelled() and lifecycle.exception() is None:
                # A successful restart followed by a stop can be an admin action.
                raise OnboardingError("setup_failed")

        if applied != original:
            await client.addons.set_addon_options(app.slug, AddonsOptions(config=original))
        if app.state == "started" and lifecycle is not None:
            if state == "started":
                await _async_check_idle(client, app, original, control)
                await _async_require_target(client, app, original, state)
                await client.addons.restart_addon(app.slug)
            else:
                await _async_require_target(client, app, original, state)
                await client.addons.start_addon(app.slug)
    except (OnboardingError, SupervisorError, KeyError, ValueError):
        raise OnboardingError("setup_failed") from None


async def async_provision(
    hass: HomeAssistant, addon: dict[str, str], selections: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Apply setup after admin confirmation and return entry data in selection order."""
    lock = hass.data.setdefault(_LOCK_KEY, asyncio.Lock())
    async with lock:
        return await _async_provision(hass, addon, selections)


async def _async_provision(
    hass: HomeAssistant, addon: dict[str, str], selections: list[dict[str, Any]]
) -> list[dict[str, str]]:
    client, app, target = await _async_target(hass)
    if target != addon:
        raise OnboardingError("conflict")

    from aiohasupervisor.exceptions import (
        SupervisorAuthenticationError,
        SupervisorError,
        SupervisorForbiddenError,
    )
    from aiohasupervisor.models import AddonsOptions

    original = app.options
    existing = original.get("cameras", [])
    if not isinstance(existing, list):
        raise OnboardingError("conflict")
    cameras, mappings = _camera_mappings(hass, existing, selections)

    existing_token = original.get(CONF_CONTROL_TOKEN)
    if existing_token is None:
        existing_token = ""
    if not isinstance(existing_token, str) or (
        existing_token and not _TOKEN_PATTERN.fullmatch(existing_token)
    ):
        raise OnboardingError("invalid_auth")
    token = existing_token or token_urlsafe(32)
    proposed = {
        **original, "cameras": cameras, "ice_ip": target["ice_ip"], CONF_CONTROL_TOKEN: token,
    }
    changed = proposed != original
    if app.state not in ("started", "stopped"):
        raise OnboardingError("busy")

    running = app.state == "started"
    control = IntercomClient(async_get_clientsession(hass), app.hostname, token)
    attempted_write = False
    lifecycle = None
    live = None
    try:
        if changed:
            if running:
                # Without the current token the live call state cannot be verified.
                if not existing_token:
                    raise OnboardingError("busy")
                await _async_check_idle(client, app, original, control)

            await _async_require_target(client, app, original, app.state)
            attempted_write = True
            write = asyncio.create_task(
                client.addons.set_addon_options(app.slug, AddonsOptions(config=proposed))
            )
            await _async_settle(write)

        if changed or not running:
            if running:
                # Saving options can take time. Check again before issuing the restart.
                await _async_check_idle(client, app, proposed, control)
            await _async_require_target(client, app, proposed, app.state)
            action = client.addons.restart_addon if running else client.addons.start_addon
            lifecycle = asyncio.create_task(action(app.slug))
            await _async_settle(lifecycle)

        live = await _async_control_cameras(
            client, app, proposed, control, wait_for_start=changed or not running
        )
        if any(mapping[CONF_CAMERA_ID] not in live for mapping in mappings):
            raise OnboardingError("setup_failed")
        await _async_require_target(client, app, proposed)
    except (OnboardingError, SupervisorError, KeyError, ValueError, asyncio.CancelledError) as err:
        if attempted_write or lifecycle is not None:
            rollback = asyncio.create_task(
                _async_restore(
                    client, app, proposed, control, lifecycle, control_verified=live is not None
                )
            )
            try:
                await _async_settle(rollback)
            except OnboardingError:
                if not isinstance(err, asyncio.CancelledError):
                    raise
        if isinstance(err, (OnboardingError, asyncio.CancelledError)):
            raise
        if isinstance(err, (SupervisorAuthenticationError, SupervisorForbiddenError)):
            raise OnboardingError("invalid_auth") from None
        raise OnboardingError("setup_failed") from None

    return [
        {**mapping, "host": app.hostname, CONF_ADDON_SLUG: app.slug, CONF_CONTROL_TOKEN: token}
        for mapping in mappings
    ]
