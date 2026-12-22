#!/usr/bin/env python3
"""Black-box checks for standalone binary update decisions."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

import binary_updates
from binary_updates import TOOLS, Candidate, _managed_version, _update_tool, update_binaries
from config import SERVICE_NAME, load_config
from runtime_update import Version


class BinaryUpdatesTest(unittest.TestCase):
    def _config(self, extra: str = "") -> object:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        config_home = root / "config"
        config_dir = config_home / SERVICE_NAME
        config_dir.mkdir(parents=True)
        env_text = (
            f"RUNTIME_INSTALL_ROOT={root}/opt\n"
            f"RUNTIME_BIN_DIR={root}/bin\n"
            "RUNTIME_MIN_RELEASE_AGE_DAYS=7\n"
            + extra
        )
        (config_dir / "environment").write_text(env_text, encoding="utf-8")
        original = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = str(config_home)
        self.addCleanup(
            lambda: os.environ.pop("XDG_CONFIG_HOME", None)
            if original is None
            else os.environ.__setitem__("XDG_CONFIG_HOME", original)
        )
        return load_config()

    def _managed_gh(self, config: object, version: str = "2.102.0") -> None:
        target = config.runtime_install_root / f"gh-{version}" / "bin" / "gh"
        target.parent.mkdir(parents=True)
        target.write_text("#!/bin/sh\n", encoding="utf-8")
        config.runtime_bin_dir.mkdir(parents=True, exist_ok=True)
        (config.runtime_bin_dir / "gh").symlink_to(target)

    def test_config_parses_binary_tools(self) -> None:
        config = self._config(
            "BINARY_UPDATES_ENABLED=true\nBINARY_UPDATE_TOOLS=gh, uv ,jq\n"
        )
        self.assertTrue(config.binary_updates_enabled)
        self.assertEqual(config.binary_tools, ("gh", "uv", "jq"))

    def test_binary_updates_disabled_by_default(self) -> None:
        config = self._config()
        self.assertFalse(config.binary_updates_enabled)
        self.assertEqual(config.binary_tools, ())
        result = update_binaries(config, datetime.now(timezone.utc), dry_run=True)
        self.assertEqual(result["status"], "disabled")

    def test_unmanaged_tool_is_left_alone_without_network(self) -> None:
        config = self._config("BINARY_UPDATES_ENABLED=true\nBINARY_UPDATE_TOOLS=gh\n")
        with mock.patch.object(binary_updates.sys, "platform", "linux"):
            result = _update_tool(config, datetime.now(timezone.utc), True, TOOLS["gh"])
        self.assertEqual(result["status"], "unmanaged")
        self.assertIsNone(result["current"])

    def test_managed_version_parses_opt_directory(self) -> None:
        config = self._config()
        self._managed_gh(config)
        self.assertEqual(
            _managed_version(config.runtime_bin_dir / "gh", TOOLS["gh"], config),
            Version(2, 102, 0),
        )

    def test_current_release_reports_current(self) -> None:
        config = self._config()
        self._managed_gh(config)
        published = datetime.now(timezone.utc) - timedelta(days=30)
        candidate = Candidate(Version(2, 102, 0), published, {})
        with mock.patch.object(binary_updates, "_github_candidate", return_value=candidate):
            result = _update_tool(config, datetime.now(timezone.utc), True, TOOLS["gh"])
        self.assertEqual(result["status"], "current")

    def test_young_release_waits_for_minimum_age(self) -> None:
        config = self._config()
        self._managed_gh(config)
        published = datetime.now(timezone.utc) - timedelta(days=1)
        candidate = Candidate(Version(2, 107, 0), published, {})
        with mock.patch.object(binary_updates, "_github_candidate", return_value=candidate):
            result = _update_tool(config, datetime.now(timezone.utc), True, TOOLS["gh"])
        self.assertEqual(result["status"], "waiting-release-age")
        self.assertEqual(result["available"], "2.107.0")
        self.assertEqual(result["current"], "2.102.0")

    def test_unknown_tool_fails_with_warning(self) -> None:
        config = self._config(
            "BINARY_UPDATES_ENABLED=true\nBINARY_UPDATE_TOOLS=nope-tool\n"
        )
        with mock.patch.object(binary_updates.sys, "platform", "linux"):
            result = update_binaries(config, datetime.now(timezone.utc), dry_run=True)
        self.assertEqual(result["status"], "checked")
        self.assertEqual(result["tools"]["nope-tool"]["status"], "failed")
        self.assertTrue(any("unknown tool" in w for w in result["warnings"]))


    def test_major_jump_is_blocked(self) -> None:
        config = self._config()
        self._managed_gh(config)
        published = datetime.now(timezone.utc) - timedelta(days=30)
        candidate = Candidate(Version(3, 0, 0), published, {})
        with mock.patch.object(binary_updates, "_github_candidate", return_value=candidate):
            result = _update_tool(config, datetime.now(timezone.utc), True, TOOLS["gh"])
        self.assertEqual(result["status"], "blocked-major")
        self.assertEqual(result["available"], "3.0.0")

if __name__ == "__main__":
    unittest.main()
