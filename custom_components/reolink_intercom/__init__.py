"""Add Home Assistant controls for the Reolink Intercom add-on."""

import logging
from pathlib import Path

import probatio

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_CAMERA_ENTITY_ID, DOMAIN
from .coordinator import IntercomConfigEntry, IntercomCoordinator, get_coordinators

_LOGGER = logging.getLogger(__name__)
PLATFORMS = (Platform.BINARY_SENSOR, Platform.BUTTON)
CARD_FILE = "reolink-intercom-card.js"


def _notify_ui_failure(hass: HomeAssistant, operation: str, message: str) -> None:
    """Report an optional feature failure without exposing exception details."""
    try:
        from homeassistant.components.persistent_notification import async_create
    except ImportError:
        _LOGGER.warning("%s", message)
        return

    async_create(hass, message, title="Reolink Intercom", notification_id=f"{DOMAIN}_{operation}")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the dashboard card file and register the hangup action."""
    try:
        await hass.http.async_register_static_paths([
            StaticPathConfig(
                url_path=f"/reolink_intercom_static/{CARD_FILE}",
                path=str(Path(__file__).parent / "www" / CARD_FILE),
                cache_headers=False,
            )
        ])
    except Exception:
        _notify_ui_failure(
            hass, "card_static", "Home Assistant could not serve the intercom card file."
        )

    async def async_hangup(call: ServiceCall) -> None:
        entity_id = call.data[ATTR_ENTITY_ID]
        if user_id := call.context.user_id:
            user = await hass.auth.async_get_user(user_id)
            if not user or not user.permissions.check_entity(entity_id, POLICY_CONTROL):
                raise Unauthorized(
                    context=call.context, entity_id=entity_id, permission=POLICY_CONTROL
                )

        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            for coordinator in get_coordinators(entry):
                if coordinator.entity_id(CONF_CAMERA_ENTITY_ID) == entity_id:
                    await coordinator.async_hangup()
                    return

        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="camera_not_configured"
        )

    hass.services.async_register(
        DOMAIN,
        "hangup",
        async_hangup,
        schema=probatio.Schema({probatio.Required(ATTR_ENTITY_ID): cv.entity_id}),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: IntercomConfigEntry) -> None:
    """Start polling and set up the entry's camera entities and optional UI."""
    cameras = (entry.data, *entry.data.get("additional_cameras", ()))
    coordinators = tuple(
        IntercomCoordinator(hass, entry, camera, primary=index == 0)
        for index, camera in enumerate(cameras)
    )
    for coordinator in coordinators:
        await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinators[0] if len(coordinators) == 1 else coordinators
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    try:
        from .dashboard import async_register_card

        card_registered = await async_register_card(hass)
    except Exception:
        card_registered = False

    if entry.data.get("dashboard"):
        try:
            from .dashboard import async_setup_dashboard

            dashboard_ready = card_registered and await async_setup_dashboard(hass)
        except Exception:
            dashboard_ready = False
        if not dashboard_ready:
            _notify_ui_failure(
                hass,
                "dashboard",
                "インターホンのダッシュボードを準備できませんでした。"
                "カメラ連携は引き続き利用できます。"
                "「設定」→「ダッシュボード」でカードのリソースと「intercom-home」の設定を確認し、"
                "Reolink Intercom インテグレーションを再読み込みしてください。"
                "ダッシュボードの準備ができるまで、来訪通知のブループリントは自動インストールされません。",
            )
            return
    elif not card_registered:
        _notify_ui_failure(hass, "card", "Home Assistant could not register the intercom card.")

    if entry.data.get("blueprint") is True:
        try:
            from .blueprint import async_install_blueprint

            blueprint_installed = await async_install_blueprint(hass)
        except Exception:
            blueprint_installed = False
        if not blueprint_installed:
            _notify_ui_failure(
                hass, "blueprint", "Home Assistant could not install the intercom blueprint."
            )


async def async_unload_entry(hass: HomeAssistant, entry: IntercomConfigEntry) -> None:
    """Unload the platforms and let HA run the coordinators' unload callbacks."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: IntercomConfigEntry) -> None:
    """Clean up shared dashboard resources when the last entry is removed."""
    if hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        return

    try:
        from .dashboard import async_cleanup

        await async_cleanup(hass)
    except Exception:
        _notify_ui_failure(
            hass, "cleanup", "Home Assistant could not remove the intercom dashboard resources."
        )
