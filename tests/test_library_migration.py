"""Verify the shared library filename transition against a synthetic module."""

import unittest

import test_installer as support
from paths import BUSYBOX, FIXTURES, SOURCE


@unittest.skipUnless(BUSYBOX, "BusyBox is required to exercise the target shell")
class LibraryMigrationTests(unittest.TestCase):
    """Exercise mixed, interrupted and unrecognized runtime upgrades."""

    def setUp(self) -> None:
        """Place a known earlier shared library in the isolated runtime directory."""
        self.installer = support.InstallerTests("test_check_does_not_install_or_modify_configuration")
        self.installer.setUp()
        self.addCleanup(self.installer.tearDown)
        self.old = self.installer.conf / "dei-835-lib.sh"
        self.new = self.installer.conf / "dei-pon-lib.sh"
        self.previous = (FIXTURES / "v0.1.0-selector" / self.old.name).read_bytes()
        self.old.write_bytes(self.previous)

    def test_failed_publication_keeps_previous_library_until_successful_retry(self) -> None:
        """Leave old entry points usable if publication of the new library fails."""
        self.installer.success(self.installer.invoke("check"))
        self.assertFalse(self.new.exists())
        self.assertEqual(self.previous, self.old.read_bytes())
        proxies = self.installer.proxies
        self.installer.proxies += '\nmv() { case "${3:-}" in */dei-pon-lib.sh) return 1;; esac; command mv "$@"; }\n'
        result = self.installer.invoke("install")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(self.previous, self.old.read_bytes())
        self.assertFalse(self.new.exists())
        self.installer.proxies = proxies
        self.installer.success(self.installer.invoke("install"))
        self.assertFalse(self.old.exists())
        self.assertEqual((SOURCE / self.new.name).read_bytes(), self.new.read_bytes())

    def test_preview_preserves_and_removal_cleans_mixed_or_legacy_only_runtime(self) -> None:
        """Remove recognized bytes at both names across partial and historical installations."""
        self.new.write_bytes((SOURCE / self.new.name).read_bytes())
        preview = self.installer.invoke("uninstall", extra=("--dry-run",))
        self.installer.success(preview)
        for path in (self.old, self.new):
            self.assertIn(f"Would remove active file: {path}", preview.stdout)
            self.assertTrue(path.is_file())
        self.installer.success(self.installer.invoke("uninstall"))
        self.assertFalse(self.old.exists())
        self.assertFalse(self.new.exists())
        self.old.write_bytes(self.previous)
        self.installer.success(self.installer.invoke("rollback"))
        self.assertFalse(self.old.exists())

    def test_unknown_previous_file_blocks_all_changes(self) -> None:
        """Preserve an edited historical file before changing the current runtime."""
        edited = self.previous + b"\n# local customization\n"
        self.old.write_bytes(edited)
        self.new.write_bytes((SOURCE / self.new.name).read_bytes())
        for action in ("check", "install", "rollback", "uninstall"):
            with self.subTest(action=action):
                result = self.installer.invoke(action)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(self.old.name, result.stderr)
                self.assertEqual(edited, self.old.read_bytes())
                self.assertEqual((SOURCE / self.new.name).read_bytes(), self.new.read_bytes())
                self.assertFalse((self.installer.conf / "setup-state").exists())
