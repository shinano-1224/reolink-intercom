"""Test the shared Supervisor trust policy without a live Home Assistant host."""

from importlib import import_module
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_provision import (
    HOST,
    OFFICIAL_HOST,
    OFFICIAL_SLUG,
    OFFICIAL_SOURCE,
    REPO_SLUG,
    SLUG,
    SupervisorAuthenticationError,
    SupervisorNotFoundError,
)
from test_reolink_intercom import PACKAGE, fake_modules, module


class TrustTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.info = SimpleNamespace(
            slug=OFFICIAL_SLUG, hostname=OFFICIAL_HOST, repository=REPO_SLUG,
            name="Reolink Intercom", version="1.1.3", available=True, detached=False,
        )
        self.repo = SimpleNamespace(
            slug=REPO_SLUG, source=OFFICIAL_SOURCE, url="https://web.example.test",
            name="Intercom", maintainer="Intercom",
        )
        self.addon_info = AsyncMock(return_value=self.info)
        self.repository_info = AsyncMock(return_value=self.repo)
        self.supervisor = Mock(return_value=SimpleNamespace(
            addons=SimpleNamespace(addon_info=self.addon_info),
            store=SimpleNamespace(repository_info=self.repository_info),
        ))
        self.hass = SimpleNamespace(config=SimpleNamespace(components={"hassio"}))
        modules = fake_modules()
        self.enterContext(patch.dict(sys.modules, modules))
        self.trust = import_module(f"{PACKAGE}.trust")
        self.enterContext(patch.dict(sys.modules, [
            module("aiohasupervisor"),
            module("aiohasupervisor.exceptions", SupervisorNotFoundError=SupervisorNotFoundError),
            module("homeassistant.components.hassio", get_supervisor_client=self.supervisor),
        ]))

    def test_exact_slug_and_single_label_hostname(self):
        self.assertTrue(self.trust.valid_pair(SLUG, HOST))
        self.assertTrue(self.trust.valid_pair(OFFICIAL_SLUG, OFFICIAL_HOST))
        for slug, host in (
            (SLUG, OFFICIAL_HOST), (OFFICIAL_SLUG, HOST),
            (SLUG, HOST.upper()), (SLUG, HOST + "."), (SLUG, HOST + ":8100"),
            (SLUG, HOST + ".example.test"), (SLUG, "http://" + HOST),
            (SLUG, "127.0.0.1"), (SLUG, HOST + "\n"), (SLUG, None),
            ("a1b2c3d_reolink_intercom", "a1b2c3d-reolink-intercom"),
            ("A1B2C3D4_reolink_intercom", "A1B2C3D4-reolink-intercom"),
            ("zzzzzzzz_reolink_intercom", "zzzzzzzz-reolink-intercom"),
            ("local_reolink_intercom_copy", "local-reolink-intercom-copy"),
            (None, HOST),
        ):
            with self.subTest(slug=slug, host=host):
                self.assertFalse(self.trust.valid_pair(slug, host))

    async def test_trusts_both_supported_versions_from_local_and_official(self):
        for version in ("1.1.2", "1.1.3"):
            self.info.version = version
            self.assertTrue(await self.trust.async_trusted_target(
                self.hass, OFFICIAL_SLUG, OFFICIAL_HOST
            ))
        self.addon_info.assert_awaited_with(OFFICIAL_SLUG)
        self.repository_info.assert_awaited_with(REPO_SLUG)
        self.repository_info.reset_mock()
        self.info.slug = SLUG
        self.info.hostname = HOST
        self.info.repository = "local"
        for version in ("1.1.2", "1.1.3"):
            self.info.version = version
            self.assertTrue(await self.trust.async_trusted_target(self.hass, SLUG, HOST))
        self.repository_info.assert_not_awaited()

    async def test_repository_source_must_match_exactly(self):
        self.repo.url = OFFICIAL_SOURCE
        for source in (
            "https://github.com/impostor/reolink-intercom",
            "https://GitHub.com/shinano-1224/reolink-intercom",
            "https://github.com/Shinano-1224/reolink-intercom",
            OFFICIAL_SOURCE + "#other",
            OFFICIAL_SOURCE + "/",
            OFFICIAL_SOURCE + ".git",
            "http" + OFFICIAL_SOURCE[5:],
        ):
            with self.subTest(source=source), patch.object(self.repo, "source", source):
                self.assertFalse(await self.trust.async_trusted_target(
                    self.hass, OFFICIAL_SLUG, OFFICIAL_HOST
                ))
        self.repo.slug = "deadbeef"
        self.assertFalse(await self.trust.async_trusted_target(
            self.hass, OFFICIAL_SLUG, OFFICIAL_HOST
        ))

    async def test_installed_addon_metadata_must_match(self):
        for overrides in (
            {"slug": SLUG}, {"hostname": HOST}, {"repository": "deadbeef"},
            {"repository": "local"}, {"version": "1.1.4"}, {"name": "Copy"},
            {"available": False}, {"detached": True},
        ):
            with self.subTest(overrides=overrides), patch.multiple(self.info, **overrides):
                self.assertFalse(await self.trust.async_trusted_target(
                    self.hass, OFFICIAL_SLUG, OFFICIAL_HOST
                ))
        self.repository_info.assert_not_awaited()

    async def test_supervisor_errors_and_removed_repositories_fail_closed(self):
        self.assertFalse(await self.trust.async_trusted_target(self.hass, SLUG, "example.test"))
        self.supervisor.assert_not_called()
        with patch.object(self.hass.config, "components", set()):
            self.assertFalse(await self.trust.async_trusted_target(self.hass, SLUG, HOST))
        self.supervisor.assert_not_called()
        self.repository_info.side_effect = SupervisorNotFoundError
        self.assertFalse(await self.trust.async_trusted_target(
            self.hass, OFFICIAL_SLUG, OFFICIAL_HOST
        ))
        self.addon_info.side_effect = SupervisorAuthenticationError
        self.assertFalse(await self.trust.async_trusted_target(
            self.hass, OFFICIAL_SLUG, OFFICIAL_HOST
        ))
