"""macOS security update checks through `softwareupdate`."""

from __future__ import annotations

import re
import sys
from typing import Any

from common import run_command
from config import Config


LABEL = re.compile(r"^\*\s*Label:\s*(.+)$")
FIELD = re.compile(r"(\w[\w ]*):\s*([^,]*)")


def parse_software_updates(output: str) -> list[dict[str, str]]:
    """Return one record per update listed by `softwareupdate --list`."""
    updates: list[dict[str, str]] = []
    for line in output.splitlines():
        stripped = line.strip()
        label = LABEL.match(stripped)
        if label is not None:
            updates.append({"label": label.group(1).strip()})
        elif updates and stripped.startswith("Title:"):
            for key, value in FIELD.findall(stripped):
                updates[-1][key.strip().lower()] = value.strip()
    return updates


def scan_macos(config: Config) -> dict[str, Any]:
    """Report pending Apple updates; Apple ships CVE fixes only through them."""
    if sys.platform != "darwin":
        return {"status": "unsupported", "reason": "softwareupdate runs on macOS only", "findings": []}
    code, product, _ = run_command(["sw_vers", "-productVersion"], config, timeout_seconds=30, quiet=True)
    installed = product.strip() if code == 0 else "unknown"
    code, stdout, stderr = run_command(
        ["softwareupdate", "--list"],
        config,
        timeout_seconds=config.security_scan_timeout_seconds,
    )
    output = f"{stdout}\n{stderr}"
    if code != 0:
        return {
            "status": "failed",
            "reason": f"softwareupdate --list failed: {output.strip()[-500:]}",
            "findings": [],
        }
    updates = parse_software_updates(output)
    if not updates and "No new software available" not in output:
        return {
            "status": "failed",
            "reason": f"softwareupdate --list returned no update list: {output.strip()[-500:]}",
            "findings": [],
        }
    findings = [
        {
            "source": "macos",
            "id": update["label"],
            "packages": [update.get("title", update["label"])],
            "version": installed,
            "fixed_versions": [update["version"]] if update.get("version") else [],
            "fix_available": True,
            "severity": "high" if update.get("recommended", "").upper() == "YES" else "medium",
            "summary": (
                f"Pending Apple update {update.get('title', update['label'])}; "
                "Apple publishes CVE fixes for macOS only through these updates. "
                f"Install with: softwareupdate --install '{update['label']}'"
            ),
            "aliases": [],
        }
        for update in updates
    ]
    return {
        "status": "findings" if findings else "ok",
        "installed_version": installed,
        "pending_updates": len(findings),
        "findings": findings,
    }
