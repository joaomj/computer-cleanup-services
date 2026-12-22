#!/usr/bin/env python3
"""Black-box checks for verified runtime update decisions."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

from config import SERVICE_NAME, load_config
from runtime_update import (
    Release,
    RuntimeUpdateError,
    Version,
    _cleartext_body,
    _manifest_hash,
    _platform_assets,
    _runtime_plan,
    _safe_tar_path,
    discover_bun_release,
    discover_node_release,
    parse_release_timestamp,
    parse_version,
    release_is_eligible,
    update_runtimes,
)


class RuntimeUpdateTest(unittest.TestCase):
    def release(self, version: str, published_at: str) -> Release:
        parsed = parse_version(version)
        return Release(
            version=parsed,
            published_at=parse_release_timestamp(published_at),
            archive_name="runtime.zip",
            archive_url="https://example.test/runtime.zip",
            manifest_url="https://example.test/SHASUMS256.txt.asc",
            kind="bun",
        )

    def test_version_parser_rejects_prerelease_and_partial_versions(self) -> None:
        self.assertEqual(parse_version("v24.19.0"), Version(24, 19, 0))
        with self.assertRaises(RuntimeUpdateError):
            parse_version("24.19")
        with self.assertRaises(RuntimeUpdateError):
            parse_version("24.19.0-rc.1")

    def test_release_age_requires_full_seven_days(self) -> None:
        now = datetime(2026, 8, 22, 12, tzinfo=timezone.utc)
        eligible = self.release("1.4.0", "2026-08-15T12:00:00Z")
        young = self.release("1.4.1", "2026-08-15T12:00:01Z")
        self.assertTrue(release_is_eligible(eligible, now, 7))
        self.assertFalse(release_is_eligible(young, now, 7))

    def test_runtime_plan_blocks_major_changes_before_age_or_install(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_home = Path(temp_dir) / "config"
            config_dir = config_home / SERVICE_NAME
            config_dir.mkdir(parents=True)
            (config_dir / "environment").write_text(
                "RUNTIME_NODE_MAJOR=24\nRUNTIME_MIN_RELEASE_AGE_DAYS=7\n", encoding="utf-8"
            )
            original = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = str(config_home)
            try:
                config = load_config()
            finally:
                if original is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = original
        plan = _runtime_plan(
            self.release("25.0.0", "2026-08-01T00:00:00Z"),
            Version(24, 19, 0),
            config,
            datetime.now(timezone.utc),
        )
        self.assertEqual(plan["status"], "blocked-major")

    def test_manifest_hash_uses_the_signed_archive_entry(self) -> None:
        digest = "a" * 64
        manifest = (
            "-----BEGIN PGP SIGNED MESSAGE-----\n"
            "Hash: SHA256\n"
            "\n"
            f"{digest}  runtime.zip\n"
            "-----BEGIN PGP SIGNATURE-----\n"
            "not-used-in-this-parser\n"
            "-----END PGP SIGNATURE-----\n"
        ).encode()
        self.assertEqual(_manifest_hash(manifest, "runtime.zip"), digest)
        self.assertEqual(_cleartext_body(manifest), f"{digest}  runtime.zip\n")

    def test_manifest_hash_rejects_missing_archive(self) -> None:
        manifest = (
            "-----BEGIN PGP SIGNED MESSAGE-----\n"
            "Hash: SHA256\n\n"
            f"{'a' * 64}  another.zip\n"
            "-----BEGIN PGP SIGNATURE-----\n"
            "signature\n"
            "-----END PGP SIGNATURE-----\n"
        ).encode()
        with self.assertRaises(RuntimeUpdateError):
            _manifest_hash(manifest, "runtime.zip")

    def test_archive_symlink_may_use_safe_parent_segments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = _safe_tar_path(root, "node-v24.19.0/bin/npm", "../lib/node_modules/npm/bin/npm-cli.js")
            self.assertEqual(target, (root / "node-v24.19.0/bin/npm").resolve())
            with self.assertRaises(RuntimeUpdateError):
                _safe_tar_path(root, "node-v24.19.0/bin/npm", "../../../../outside")

    def _config_with_env(self, extra: str = ""):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        config_home = Path(temp_dir.name) / "config"
        config_dir = config_home / SERVICE_NAME
        config_dir.mkdir(parents=True)
        (config_dir / "environment").write_text(extra, encoding="utf-8")
        original = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = str(config_home)

        def restore() -> None:
            if original is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = original

        self.addCleanup(restore)
        return load_config()

    def test_runtime_updates_are_disabled_when_not_enabled(self) -> None:
        config = self._config_with_env()
        result = update_runtimes(config, datetime.now(timezone.utc), dry_run=False)
        self.assertEqual(result["status"], "disabled")

    def test_platform_assets_cover_linux_and_macos(self) -> None:
        cases = [
            (("darwin", "arm64"), ("osx-arm64-tar", "darwin-arm64", "bun-darwin-aarch64.zip", "bun-darwin-aarch64/bun")),
            (("darwin", "x86_64"), ("osx-x64-tar", "darwin-x64", "bun-darwin-x64.zip", "bun-darwin-x64/bun")),
            (("linux", "x86_64"), ("linux-x64", "linux-x64", "bun-linux-x64.zip", "bun-linux-x64/bun")),
            (("linux", "aarch64"), ("linux-arm64", "linux-arm64", "bun-linux-aarch64.zip", "bun-linux-aarch64/bun")),
        ]
        import runtime_update

        for (platform_name, machine), expected in cases:
            with (
                mock.patch.object(runtime_update.sys, "platform", platform_name),
                mock.patch.object(runtime_update.platform, "machine", return_value=machine),
            ):
                self.assertEqual(_platform_assets(), expected)

    def test_node_discovery_uses_linux_archive_token(self) -> None:
        import runtime_update

        config = self._config_with_env("RUNTIME_NODE_MAJOR=24\n")
        index = (
            "version\tdate\tfiles\tnpm\tv8\tuv\tzlib\topenssl\tmodules\tlts\tsecurity\n"
            "v24.5.0\t2026-08-10\tlinux-x64,osx-arm64-tar,src\t11.6.0\t13.6\t0.0\t1.3.1\t3.5\t137\tKryptonite\t-\n"
            "v24.4.0\t2026-07-20\tlinux-x64,osx-arm64-tar,src\t11.5.0\t13.6\t0.0\t1.3.1\t3.5\t137\tKryptonite\t-\n"
        ).encode()
        with (
            mock.patch.object(runtime_update.sys, "platform", "linux"),
            mock.patch.object(runtime_update.platform, "machine", return_value="x86_64"),
            mock.patch.object(runtime_update, "_request_bytes", return_value=index),
        ):
            release = discover_node_release(config)
        self.assertEqual(release.version, Version(24, 5, 0))
        self.assertEqual(release.archive_name, "node-v24.5.0-linux-x64.tar.xz")
        self.assertEqual(release.bundled_npm, "11.6.0")

    def test_bun_discovery_uses_linux_asset(self) -> None:
        import json as json_module

        import runtime_update

        config = self._config_with_env()
        payload = json_module.dumps(
            [
                {
                    "tag_name": "bun-v1.5.0",
                    "published_at": "2026-08-01T00:00:00Z",
                    "draft": False,
                    "prerelease": False,
                    "assets": [{"name": "bun-linux-x64.zip"}],
                }
            ]
        ).encode()
        with (
            mock.patch.object(runtime_update.sys, "platform", "linux"),
            mock.patch.object(runtime_update.platform, "machine", return_value="x86_64"),
            mock.patch.object(runtime_update, "_request_bytes", return_value=payload),
        ):
            release = discover_bun_release(config)
        self.assertEqual(release.archive_name, "bun-linux-x64.zip")
        self.assertEqual(release.version, Version(1, 5, 0))

    def test_runtime_updates_run_on_linux_when_enabled(self) -> None:
        import runtime_update

        config = self._config_with_env("RUNTIME_UPDATES_ENABLED=true\n")
        fake = self.release("24.5.0", "2026-08-01T00:00:00Z")
        with (
            mock.patch.object(runtime_update.sys, "platform", "linux"),
            mock.patch.object(runtime_update.platform, "machine", return_value="x86_64"),
            mock.patch.object(runtime_update, "discover_node_release", return_value=fake),
            mock.patch.object(runtime_update, "discover_bun_release", return_value=fake),
        ):
            result = update_runtimes(config, datetime.now(timezone.utc), dry_run=True)
        self.assertEqual(result["status"], "checked")
        self.assertIn("node", result)
        self.assertIn("bun", result)


if __name__ == "__main__":
    unittest.main()
