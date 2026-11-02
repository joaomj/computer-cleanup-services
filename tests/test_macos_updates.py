#!/usr/bin/env python3
"""Pending Apple updates become OS findings; an up-to-date Mac has none."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from macos_updates import scan_macos


PENDING = """Software Update Tool

Finding available software
Software Update found the following new or updated software:
* Label: macOS Tahoe 27.2.1-26B140
\tTitle: macOS Tahoe 27.2.1, Version: 27.2.1, Size: 1843200KiB, Recommended: YES, Action: restart,
* Label: Safari27.2
\tTitle: Safari, Version: 27.2, Size: 90000KiB, Recommended: NO,
"""


def fake_run(listing: str, code: int = 0):
    def run(command, *_args, **_kwargs):
        if command[0] == "sw_vers":
            return 0, "27.2\n", ""
        return code, listing, ""
    return run


class MacosUpdatesTest(unittest.TestCase):
    def scan(self, listing: str, code: int = 0) -> dict:
        with (
            patch("macos_updates.sys.platform", "darwin"),
            patch("macos_updates.run_command", side_effect=fake_run(listing, code)),
        ):
            return scan_macos(MagicMock(security_scan_timeout_seconds=60))

    def test_pending_updates_are_findings(self) -> None:
        result = self.scan(PENDING)
        self.assertEqual(result["status"], "findings")
        self.assertEqual(
            [(f["id"], f["severity"], f["fixed_versions"]) for f in result["findings"]],
            [("macOS Tahoe 27.2.1-26B140", "high", ["27.2.1"]), ("Safari27.2", "medium", ["27.2"])],
        )
        self.assertIn("softwareupdate --install 'macOS Tahoe 27.2.1-26B140'", result["findings"][0]["summary"])

    def test_up_to_date(self) -> None:
        result = self.scan("Software Update Tool\n\nFinding available software\nNo new software available.\n")
        self.assertEqual((result["status"], result["findings"]), ("ok", []))

    def test_failure_is_reported(self) -> None:
        self.assertEqual(self.scan("network down", code=1)["status"], "failed")


if __name__ == "__main__":
    unittest.main()
