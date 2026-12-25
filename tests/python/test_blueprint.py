"""Test opt-in blueprint imports with a temporary Home Assistant config."""

import asyncio
from importlib import import_module
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_reolink_intercom import PACKAGE, ROOT, fake_modules


BLUEPRINT_PATH = Path("blueprints/automation/reolink_intercom/visitor.yaml")
BUNDLED_BLUEPRINT = ROOT / "custom_components/reolink_intercom/blueprints/visitor.yaml"


class BlueprintTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(sys.modules, fake_modules()):
            cls.blueprint = import_module(f"{PACKAGE}.blueprint")

    def setUp(self):
        self.config = Path(self.enterContext(TemporaryDirectory()))
        self.destination = self.config / BLUEPRINT_PATH
        self.hass = SimpleNamespace(
            config=SimpleNamespace(path=self.config.joinpath),
            async_add_executor_job=asyncio.to_thread,
        )

    def test_bundled_blueprint_matches_repository_blueprint(self):
        self.assertEqual(
            BUNDLED_BLUEPRINT.read_bytes(), (ROOT / BLUEPRINT_PATH).read_bytes()
        )

    async def test_install_copies_only_blueprint_and_can_be_repeated(self):
        self.assertFalse(self.destination.exists())
        self.assertIs(await self.blueprint.async_install_blueprint(self.hass), True)
        self.assertEqual(self.destination.read_bytes(), BUNDLED_BLUEPRINT.read_bytes())
        initial_stat = self.destination.stat()

        self.assertIs(await self.blueprint.async_install_blueprint(self.hass), True)
        self.assertEqual(self.destination.stat().st_ino, initial_stat.st_ino)
        self.assertEqual(self.destination.stat().st_mtime_ns, initial_stat.st_mtime_ns)
        self.assertEqual(
            [path for path in self.config.rglob("*") if path.is_file()],
            [self.destination],
        )

    async def test_install_preserves_user_edits(self):
        self.destination.parent.mkdir(parents=True)
        edited = BUNDLED_BLUEPRINT.read_bytes() + b"\n# User comment\n"
        self.destination.write_bytes(edited)

        self.assertIs(await self.blueprint.async_install_blueprint(self.hass), False)
        self.assertEqual(self.destination.read_bytes(), edited)

    async def test_install_preserves_file_created_while_importing(self):
        link = Path.hardlink_to

        def save_user_file(destination, source):
            destination.write_bytes(b"# Saved by the user during the import\n")
            link(destination, source)

        with patch.object(Path, "hardlink_to", save_user_file):
            self.assertIs(await self.blueprint.async_install_blueprint(self.hass), False)
        self.assertEqual(
            self.destination.read_bytes(), b"# Saved by the user during the import\n"
        )
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    async def test_concurrent_identical_imports_both_succeed(self):
        results = await asyncio.gather(
            self.blueprint.async_install_blueprint(self.hass),
            self.blueprint.async_install_blueprint(self.hass),
        )
        self.assertEqual(results, [True, True])
        self.assertEqual(self.destination.read_bytes(), BUNDLED_BLUEPRINT.read_bytes())

    async def test_install_preserves_dangling_symlink_at_destination(self):
        self.destination.parent.mkdir(parents=True)
        target = self.config / "elsewhere.yaml"
        self.destination.symlink_to(target)

        self.assertIs(await self.blueprint.async_install_blueprint(self.hass), False)
        self.assertEqual(self.destination.readlink(), target)
        self.assertFalse(target.exists())

    async def test_failed_install_leaves_no_blueprint_and_can_be_retried(self):
        with patch.object(Path, "hardlink_to", side_effect=PermissionError):
            self.assertIs(await self.blueprint.async_install_blueprint(self.hass), False)

        self.assertEqual(list(self.destination.parent.iterdir()), [])
        self.assertIs(await self.blueprint.async_install_blueprint(self.hass), True)
        self.assertEqual(self.destination.read_bytes(), BUNDLED_BLUEPRINT.read_bytes())
