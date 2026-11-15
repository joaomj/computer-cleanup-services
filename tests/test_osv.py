#!/usr/bin/env python3
"""Dependency coverage: lockfile discovery, parsing, and OSV findings."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from config import SERVICE_NAME, load_config
from osv import collect_dependencies, scan_lockfiles


class LockfileCoverageTest(unittest.TestCase):
    def test_discovers_and_parses_supported_lockfiles(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            projects = root / "projects"
            projects.mkdir()
            (projects / "package-lock.json").write_text(
                json.dumps(
                    {
                        "packages": {
                            "": {"name": "app"},
                            "node_modules/foo": {"version": "1.0.0"},
                            "node_modules/@scope/bar": {"version": "2.0.0"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            (projects / "pnpm-lock.yaml").write_text(
                "lockfileVersion: '9.0'\npackages:\n  '@scope/foo@1.2.3':\n    resolution: {}\n",
                encoding="utf-8",
            )
            (projects / "requirements.txt").write_text(
                "requests==2.31.0\n# comment\n-r other.txt\n",
                encoding="utf-8",
            )
            (projects / "uv.lock").write_text(
                '[[package]]\nname = "pydantic"\nversion = "2.0.0"\n'
                'source = { registry = "https://pypi.org/simple" }\n\n'
                '[[package]]\nname = "local"\nversion = "0.1.0"\n'
                'source = { editable = "." }\n',
                encoding="utf-8",
            )
            (projects / "Cargo.lock").write_text(
                '[[package]]\nname = "serde"\nversion = "1.0.0"\n'
                'source = "registry+https://github.com/rust-lang/crates.io-index"\n',
                encoding="utf-8",
            )
            (projects / "go.sum").write_text(
                "golang.org/x/text v0.14.0 h1:abc\n"
                "golang.org/x/text v0.14.0/go.mod h1:def\n",
                encoding="utf-8",
            )
            (projects / "Gemfile.lock").write_text(
                "GEM\n  remote: https://rubygems.org/\n  specs:\n"
                "    rails (7.0.0)\n"
                "    nokogiri (1.16.0-x86_64-linux)\n\n"
                "PLATFORMS\n  ruby\n",
                encoding="utf-8",
            )
            (projects / "composer.lock").write_text(
                json.dumps(
                    {"packages": [{"name": "vendor/pkg", "version": "v1.2.3"}]}
                ),
                encoding="utf-8",
            )
            (projects / "yarn.lock").write_text("", encoding="utf-8")
            (projects / "Pipfile.lock").write_text("{}", encoding="utf-8")

            config_home = root / "config"
            config_dir = config_home / SERVICE_NAME
            config_dir.mkdir(parents=True)
            (config_dir / "environment").write_text(
                f"SECURITY_SCAN_ROOT={projects}\nSECURITY_SCAN_IGNORE=\nSECURITY_SCAN_MAX_DEPTH=2\n",
                encoding="utf-8",
            )
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config_home)}, clear=True),
                patch.object(Path, "home", return_value=root / "home"),
                patch("config.sys.platform", "linux"),
            ):
                config = load_config()
                dependencies, lockfiles, warnings = collect_dependencies(config)

        found = {(item.ecosystem, item.name, item.version) for item in dependencies.values()}
        self.assertEqual(lockfiles, 10)
        self.assertEqual(
            found,
            {
                ("npm", "foo", "1.0.0"),
                ("npm", "@scope/bar", "2.0.0"),
                ("npm", "@scope/foo", "1.2.3"),
                ("PyPI", "requests", "2.31.0"),
                ("PyPI", "pydantic", "2.0.0"),
                ("crates.io", "serde", "1.0.0"),
                ("Go", "golang.org/x/text", "v0.14.0"),
                ("RubyGems", "rails", "7.0.0"),
                ("RubyGems", "nokogiri", "1.16.0"),
                ("Packagist", "vendor/pkg", "1.2.3"),
            },
        )
        self.assertFalse(any(item.name == "local" for item in dependencies.values()))
        self.assertTrue(any("yarn.lock" in warning for warning in warnings))
        self.assertTrue(any("Pipfile.lock" in warning for warning in warnings))

    def load(self, root: Path, environment: str, platform: str = "linux"):
        return collect_dependencies(self.config(root, environment, platform))

    def config(self, root: Path, environment: str, platform: str = "linux"):
        config_dir = root / "config" / SERVICE_NAME
        config_dir.mkdir(parents=True)
        (config_dir / "environment").write_text(environment, encoding="utf-8")
        with (
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root / "config")}, clear=True),
            patch.object(Path, "home", return_value=root / "home"),
            patch("config.sys.platform", platform),
        ):
            return load_config()

    def write_lock(self, directory: Path, name: str, version: str = "1.0.0") -> None:
        directory.mkdir(parents=True)
        (directory / "package-lock.json").write_text(
            json.dumps({"packages": {f"node_modules/{name}": {"version": version}}}),
            encoding="utf-8",
        )

    def test_scans_home_tools_but_skips_projects_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.write_lock(root / "home" / ".pi" / "agent" / "npm", "tool")
            self.write_lock(root / "home" / "projects" / "app", "app-dep")
            self.write_lock(root / "home" / "Documents" / "notes", "doc-dep")
            self.write_lock(root / "home" / ".npm" / "_npx" / "abc", "npx-dep")
            self.write_lock(root / "home" / ".pi" / "backups" / "old", "backup-dep")
            dependencies, _, _ = self.load(root, "", platform="darwin")
        self.assertEqual({item.name for item in dependencies.values()}, {"tool"})

    def test_counts_one_finding_per_advisory_and_reports_fix_status(self) -> None:
        def record(vuln_id: str, cve: str, package: str, events: list) -> dict:
            return {
                "id": vuln_id,
                "aliases": [cve],
                "summary": "denial of service",
                "database_specific": {"severity": "HIGH"},
                "affected": [
                    {
                        "package": {"ecosystem": "npm", "name": package},
                        "ranges": [{"type": "SEMVER", "events": events}],
                    }
                ],
            }

        records = {
            "GHSA-fixed": record(
                "GHSA-fixed", "CVE-2026-12345", "undici", [{"introduced": "0"}, {"fixed": "8.1.0"}]
            ),
            "GHSA-open": record("GHSA-open", "CVE-2026-54321", "zod", [{"introduced": "0"}]),
        }

        def fake_osv(url: str, payload, timeout: int):
            if url.endswith("/querybatch"):
                ids = {"undici": "GHSA-fixed", "zod": "GHSA-open"}
                return {
                    "results": [
                        {"vulns": [{"id": ids[query["package"]["name"]]}]}
                        for query in payload["queries"]
                    ]
                }
            return records[url.rsplit("/", 1)[1]]

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.write_lock(root / "home" / "tools" / "a", "undici", "7.0.0")
            self.write_lock(root / "home" / "tools" / "b", "undici", "8.0.0")
            self.write_lock(root / "home" / "tools" / "c", "zod", "4.0.0")
            config = self.config(root, "")
            with patch("osv._request_json", side_effect=fake_osv):
                result = scan_lockfiles(config, datetime.now(timezone.utc))
        findings = {finding["id"]: finding for finding in result["findings"]}
        self.assertEqual(set(findings), {"CVE-2026-12345", "CVE-2026-54321"})
        fixed = findings["CVE-2026-12345"]
        self.assertEqual(fixed["versions"], ["7.0.0", "8.0.0"])
        self.assertEqual(len(fixed["sources"]), 2)
        self.assertTrue(fixed["fix_available"])
        self.assertFalse(findings["CVE-2026-54321"]["fix_available"])

    def test_configured_ignore_replaces_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.write_lock(root / "home" / "projects" / "app", "app-dep")
            self.write_lock(root / "home" / "work", "work-dep")
            dependencies, _, _ = self.load(
                root, f"SECURITY_SCAN_IGNORE={root / 'home' / 'work'}\n"
            )
        self.assertEqual({item.name for item in dependencies.values()}, {"app-dep"})


if __name__ == "__main__":
    unittest.main()
