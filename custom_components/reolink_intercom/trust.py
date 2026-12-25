"""Verify that a control endpoint belongs to a supported installed app."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .const import DEFAULT_ADDON_SLUG

if TYPE_CHECKING:
    from aiohasupervisor import SupervisorClient
    from aiohasupervisor.models import InstalledAddon, InstalledAddonComplete

    from homeassistant.core import HomeAssistant

_ADDON_SLUG = re.compile(r"(?:local|[0-9a-f]{8})_reolink_intercom")
_APP_NAME = "Reolink Intercom"
_APP_VERSIONS = {"1.1.2", "1.1.3"}
_OFFICIAL_SOURCE = "https://github.com/shinano-1224/reolink-intercom"


def valid_pair(slug: str, host: str) -> bool:
    """Check the exact app slug and its derived single-label hostname."""
    return (
        isinstance(slug, str)
        and isinstance(host, str)
        and _ADDON_SLUG.fullmatch(slug) is not None
        and host == slug.replace("_", "-")
    )


def _matches_addon(app: InstalledAddon, slug: str) -> bool:
    return (
        app.slug == slug
        and app.repository == slug.partition("_")[0]
        and app.name == _APP_NAME
        and app.version in _APP_VERSIONS
        and app.available is True
        and app.detached is False
    )


async def _async_trusted_addon(
    client: SupervisorClient, slug: str, host: str
) -> InstalledAddonComplete | None:
    """Return the installed app when Supervisor confirms its identity and source."""
    if not valid_pair(slug, host):
        return None

    from aiohasupervisor.exceptions import SupervisorNotFoundError

    try:
        app = await client.addons.addon_info(slug)
        if not _matches_addon(app, slug) or app.hostname != host:
            return None
        if slug != DEFAULT_ADDON_SLUG:
            repository = await client.store.repository_info(app.repository)
            # Supervisor's source is the configured clone URL. The website URL
            # can be set independently in repository.yaml.
            if repository.slug != app.repository or repository.source != _OFFICIAL_SOURCE:
                return None
    except SupervisorNotFoundError:
        return None
    return app


async def async_trusted_target(hass: HomeAssistant, slug: str, host: str) -> bool:
    """Verify an explicit app endpoint through the authenticated Supervisor client."""
    if not valid_pair(slug, host):
        return False
    try:
        if "hassio" not in hass.config.components:
            return False
        from homeassistant.components.hassio import get_supervisor_client

        return await _async_trusted_addon(get_supervisor_client(hass), slug, host) is not None
    except Exception:
        return False
