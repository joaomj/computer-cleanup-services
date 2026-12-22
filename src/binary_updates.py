#!/usr/bin/env python3
"""Download and install verified standalone binary releases on Linux.

Tools are opt-in per account through BINARY_UPDATE_TOOLS. Only tools whose
``~/.local/bin`` entry is a symlink into the managed install root
(``~/.local/opt/<tool>-<version>/``) are updated; anything else reports
``unmanaged`` and is left alone. Releases must be at least
``runtime_min_release_age_days`` old. Installs are checksum-verified where
the publisher provides checksums, staged, made read-only, and switched in
through atomic symlink replacement with rollback on validation failure.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from config import Config
from runtime_update import (
    MAX_DOWNLOAD_BYTES,
    MAX_METADATA_BYTES,
    RuntimeUpdateError,
    Version,
    _find_tool,
    _make_read_only,
    _request_bytes,
    _restore_links,
    _safe_tar_path,
    _sha256,
    _switch_links,
    parse_release_timestamp,
    parse_version,
)


class BinaryUpdateError(RuntimeError):
    """Raised when a binary update cannot be safely completed."""


@dataclass(frozen=True)
class Candidate:
    version: Version
    published_at: datetime | None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Tool:
    name: str
    kind: str
    link: str  # primary entry name in the bin dir
    repo: str = ""
    asset_template: str = ""
    inner_template: str = ""
    links: tuple[tuple[str, str], ...] = ()  # (link name, path relative to inner root)
    checksum: str = ""  # asset-sha256 | asset-sha256sum | sums-txt | none
    tag_template: str = ""  # e.g. "v{v}"; empty derives from repo conventions below
    raw: bool = False
    package: str = ""  # PyPI / npm package for uv-tool and npm-prefix kinds
    bin_name: str = ""  # executable name for uv-tool kind

    def tag_for(self, version: Version) -> str:
        if self.tag_template:
            return self.tag_template.format(v=version.text)
        return f"v{version.text}"

    def version_of(self, tag: str) -> Version:
        text = tag
        for prefix in ("jq-", "bun-", "helm-", "v"):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        return parse_version(text)


# kind=archive tools (GitHub release assets)
TOOLS: dict[str, Tool] = {
    "uv": Tool("uv", "archive", "uv", repo="astral-sh/uv",
               asset_template="uv-x86_64-unknown-linux-gnu.tar.gz",
               inner_template="uv-x86_64-unknown-linux-gnu",
               links=(("uv", "uv"), ("uvx", "uvx")), checksum="asset-sha256",
               tag_template="{v}"),
    "gh": Tool("gh", "archive", "gh", repo="cli/cli", tag_template="v{v}",
               asset_template="gh_{v}_linux_amd64.tar.gz",
               inner_template="gh_{v}_linux_amd64",
               links=(("gh", "bin/gh"),), checksum="sums-txt"),
    "ripgrep": Tool("ripgrep", "archive", "rg", repo="BurntSushi/ripgrep",
                    tag_template="{v}",
                    asset_template="ripgrep-{v}-x86_64-unknown-linux-musl.tar.gz",
                    inner_template="ripgrep-{v}-x86_64-unknown-linux-musl",
                    links=(("rg", "rg"),), checksum="asset-sha256"),
    "jq": Tool("jq", "archive", "jq", repo="jqlang/jq", tag_template="jq-{v}",
               asset_template="jq-linux-amd64", raw=True,
               links=(("jq", "jq-linux-amd64"),), checksum="sums-txt"),
    "pass-cli": Tool("pass-cli", "archive", "pass-cli-real", repo="protonpass/pass-cli",
                     tag_template="{v}", asset_template="pass-cli-linux-x86_64",
                     raw=True, links=(("pass-cli-real", "pass-cli-linux-x86_64"),),
                     checksum="asset-sha256"),
    "terraform": Tool("terraform", "terraform", "terraform", repo="hashicorp/terraform"),
    "kubectl": Tool("kubectl", "kubectl", "kubectl", repo="kubernetes/kubernetes"),
    "helm": Tool("helm", "helm", "helm", repo="helm/helm"),
    "aws-cli": Tool("aws-cli", "aws", "aws", repo="aws/aws-cli"),
    "snowflake-cli": Tool("snowflake-cli", "uv-tool", "snow", package="snowflake-cli", bin_name="snow"),
    "dbt": Tool("dbt", "uv-tool", "dbt", package="dbt", bin_name="dbt"),
    "python": Tool("python", "python", "python"),
    "yarn": Tool("yarn", "npm-prefix", "yarn", package="@yarnpkg/cli-dist", bin_name="yarn"),
    "pnpm": Tool("pnpm", "npm-prefix", "pnpm", package="pnpm", bin_name="pnpm"),
}

ORDER = (
    "uv", "python", "snowflake-cli", "dbt", "yarn", "pnpm",
    "gh", "terraform", "kubectl", "helm", "ripgrep", "jq", "pass-cli", "aws-cli",
)

PYTHON_TRACK = "3.14"


def _eligible(published: datetime | None, config: Config, now: datetime) -> bool:
    if published is None:
        return True
    return now.astimezone(timezone.utc) - published >= timedelta(
        days=config.runtime_min_release_age_days
    )


def _fetch_json(url: str, config: Config) -> Any:
    return json.loads(_request_bytes(url, config.runtime_network_timeout_seconds, MAX_METADATA_BYTES))


def _download(url: str, path: Path, config: Config) -> Path:
    path.write_bytes(_request_bytes(url, config.runtime_network_timeout_seconds, MAX_DOWNLOAD_BYTES))
    return path


def _verify(path: Path, expected: str, label: str) -> None:
    if _sha256(path).lower() != expected.strip().lower():
        raise BinaryUpdateError(f"{label}: checksum mismatch")


def _sums_hash(text: str, archive_name: str) -> str:
    for line in text.splitlines():
        fields = line.split(maxsplit=1)
        if len(fields) == 2 and fields[1].lstrip("*").split("/")[-1] == archive_name:
            return fields[0]
    raise BinaryUpdateError(f"checksum manifest is missing {archive_name}")


def _github_candidate(config: Config, now: datetime, tool: Tool) -> Candidate:
    data = _fetch_json(
        f"https://api.github.com/repos/{tool.repo}/releases?per_page=20", config
    )
    if not isinstance(data, list):
        raise BinaryUpdateError(f"{tool.repo}: release metadata is not a list")
    for item in data:
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
            continue
        tag = item.get("tag_name")
        published = item.get("published_at")
        if not isinstance(tag, str) or not isinstance(published, str):
            continue
        try:
            version = tool.version_of(tag)
        except RuntimeUpdateError:
            continue
        published_at = parse_release_timestamp(published)
        if _eligible(published_at, config, now):
            assets = {
                a["name"]: a["browser_download_url"]
                for a in item.get("assets", [])
                if isinstance(a, dict) and "name" in a and "browser_download_url" in a
            }
            return Candidate(version, published_at, {"assets": assets, "tag": tag})
    raise BinaryUpdateError(f"{tool.repo}: no release older than the minimum age")


def _managed_version(link: Path, tool: Tool, config: Config) -> Version | None:
    if not link.is_symlink():
        return None
    try:
        resolved = link.resolve(strict=True)
        resolved.relative_to(config.runtime_install_root.resolve())
    except (OSError, ValueError):
        return None
    for part in resolved.parts:
        if part.startswith(f"{tool.name}-"):
            try:
                return parse_version(part[len(tool.name) + 1:])
            except RuntimeUpdateError:
                return None
    return None


def _run_version(binary: Path, config: Config) -> str:
    result = subprocess.run(
        [str(binary), "--version"], check=False, capture_output=True, text=True,
        timeout=config.command_timeout_seconds,
    )
    if result.returncode != 0:
        raise BinaryUpdateError(f"{binary} --version failed")
    return result.stdout + result.stderr


def _semver_in(text: str) -> Version | None:
    match = re.search(r"\d+\.\d+\.\d+", text)
    if not match:
        return None
    try:
        return parse_version(match.group(0))
    except RuntimeUpdateError:
        return None


def _extract_tar(archive: Path, dest: Path) -> None:
    with tarfile.open(archive) as bundle:
        for member in bundle.getmembers():
            _safe_tar_path(dest, member.name,
                           member.linkname if member.issym() or member.islnk() else None)
            if not (member.isdir() or member.isreg() or member.issym() or member.islnk()):
                raise BinaryUpdateError(f"unsupported archive entry: {member.name}")
            bundle.extract(member, dest)


def _extract_zip(archive: Path, dest: Path) -> None:
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.infolist():
            _safe_tar_path(dest, member.filename)
            bundle.extract(member, dest)
            mode = (member.external_attr >> 16) & 0o777
            if mode and not member.is_dir():
                os.chmod(dest / member.filename, mode)


def _extract(archive: Path, dest: Path) -> None:
    if archive.name.endswith((".tar.gz", ".tgz", ".tar.xz")):
        _extract_tar(archive, dest)
    elif archive.name.endswith(".zip"):
        _extract_zip(archive, dest)
    else:
        raise BinaryUpdateError(f"unknown archive: {archive.name}")


def _candidate_archive(config: Config, now: datetime, tool: Tool) -> Candidate:
    return _github_candidate(config, now, tool)


def _install_archive(config: Config, tool: Tool, cand: Candidate) -> None:
    ver = cand.version.text
    asset_name = tool.asset_template.format(v=ver, version=ver)
    assets = cand.payload.get("assets", {})
    url = assets.get(asset_name)
    if not url:
        raise BinaryUpdateError(f"{tool.name}: asset {asset_name} not in release")
    bin_dir = config.runtime_bin_dir
    final = config.runtime_install_root / f"{tool.name}-{ver}"
    with tempfile.TemporaryDirectory(prefix=f".{tool.name}-{ver}-", dir=config.runtime_install_root) as work:
        work_dir = Path(work)
        archive = _download(url, work_dir / asset_name, config)
        if tool.checksum == "asset-sha256":
            _verify(archive, _request_bytes(assets[asset_name + ".sha256"],
                    config.runtime_network_timeout_seconds, MAX_METADATA_BYTES).decode().split()[0], asset_name)
        elif tool.checksum == "asset-sha256sum":
            _verify(archive, _sums_hash(_request_bytes(assets[asset_name + ".sha256sum"],
                    config.runtime_network_timeout_seconds, MAX_METADATA_BYTES).decode(), asset_name), asset_name)
        elif tool.checksum == "sums-txt":
            sums_url = assets.get("sha256sum.txt") or next(
                (u for n, u in assets.items() if n.endswith("_checksums.txt")), None)
            if not sums_url:
                raise BinaryUpdateError(f"{tool.name}: no checksum manifest in release")
            _verify(archive, _sums_hash(_request_bytes(sums_url,
                    config.runtime_network_timeout_seconds, MAX_METADATA_BYTES).decode(), asset_name), asset_name)
        elif tool.checksum:
            raise BinaryUpdateError(f"{tool.name}: unknown checksum mode {tool.checksum}")
        staged = work_dir / "staged"
        staged.mkdir()
        if tool.raw:
            shutil.copy2(archive, staged / asset_name)
            (staged / asset_name).chmod(0o755)
            inner = staged
        else:
            _extract(archive, staged)
            inner_name = tool.inner_template.format(v=ver, version=ver)
            inner = staged / inner_name if inner_name else staged
        links = {bin_dir / name: final / rel for name, rel in tool.links}
        # staged inner root moves to final; links point inside final
        move_root = inner
        target = final
        os.replace(move_root, target)
        _make_read_only(target)
        old = _switch_links(links)
        try:
            probe = bin_dir / tool.links[0][0]
            result = subprocess.run([str(probe), "--version"], check=False,
                                    capture_output=True, text=True,
                                    timeout=config.command_timeout_seconds)
            if result.returncode != 0:
                raise BinaryUpdateError(f"{probe} failed its version check")
        except (BinaryUpdateError, OSError, subprocess.SubprocessError):
            _restore_links(old)
            shutil.rmtree(target, ignore_errors=True)
            raise


def _install_simple_archive(config: Config, tool: Tool, cand: Candidate, url: str,
                            expected_sha: str, extract_kind: str, inner_rel: str,
                            file_rel: str | None) -> None:
    """Shared installer for terraform/kubectl/helm shaped downloads."""
    ver = cand.version.text
    bin_dir = config.runtime_bin_dir
    final = config.runtime_install_root / f"{tool.name}-{ver}"
    if final.exists():
        raise BinaryUpdateError(f"versioned install already exists: {final}")
    with tempfile.TemporaryDirectory(prefix=f".{tool.name}-{ver}-", dir=config.runtime_install_root) as work:
        work_dir = Path(work)
        archive = _download(url, work_dir / Path(url).name, config)
        _verify(archive, expected_sha, Path(url).name)
        staged = work_dir / "staged"
        staged.mkdir()
        if extract_kind == "tar":
            _extract_tar(archive, staged)
        elif extract_kind == "zip":
            _extract_zip(archive, staged)
        elif extract_kind == "raw":
            shutil.copy2(archive, staged / Path(file_rel).name)
            (staged / Path(file_rel).name).chmod(0o755)
        root = staged / inner_rel if inner_rel else staged
        os.replace(root, final)
        _make_read_only(final)
        links = {bin_dir / tool.link: final / file_rel} if file_rel else {
            bin_dir / name: final / rel for name, rel in tool.links}
        old = _switch_links(links)
        try:
            result = subprocess.run([str(bin_dir / tool.link), "--version"], check=False,
                                    capture_output=True, text=True,
                                    timeout=config.command_timeout_seconds)
            if result.returncode != 0:
                raise BinaryUpdateError(f"{bin_dir / tool.link} failed its version check")
        except (BinaryUpdateError, OSError, subprocess.SubprocessError):
            _restore_links(old)
            shutil.rmtree(final, ignore_errors=True)
            raise


def _candidate_terraform(config: Config, now: datetime, tool: Tool) -> Candidate:
    cand = _github_candidate(config, now, tool)
    return cand


def _install_terraform(config: Config, tool: Tool, cand: Candidate) -> None:
    ver = cand.version.text
    name = f"terraform_{ver}_linux_amd64.zip"
    base = f"https://releases.hashicorp.com/terraform/{ver}"
    sums = _request_bytes(f"{base}/terraform_{ver}_SHA256SUMS",
                           config.runtime_network_timeout_seconds, MAX_METADATA_BYTES).decode()
    _install_simple_archive(config, tool, cand, f"{base}/{name}",
                            _sums_hash(sums, name), "zip", "", "terraform")


def _install_kubectl(config: Config, tool: Tool, cand: Candidate) -> None:
    ver = cand.version.text
    url = f"https://dl.k8s.io/release/v{ver}/bin/linux/amd64/kubectl"
    sha = _request_bytes(url + ".sha256", config.runtime_network_timeout_seconds,
                         MAX_METADATA_BYTES).decode().split()[0]
    _install_simple_archive(config, tool, cand, url, sha, "raw", "", "kubectl")


def _install_helm(config: Config, tool: Tool, cand: Candidate) -> None:
    ver = cand.version.text
    name = f"helm-v{ver}-linux-amd64.tar.gz"
    url = f"https://get.helm.sh/{name}"
    sums = _request_bytes(url + ".sha256sum", config.runtime_network_timeout_seconds,
                          MAX_METADATA_BYTES).decode()
    _install_simple_archive(config, tool, cand, url, _sums_hash(sums, name),
                            "tar", "linux-amd64", "helm")


def _aws_candidate(config: Config, now: datetime, tool: Tool) -> Candidate:
    tags = _fetch_json("https://api.github.com/repos/aws/aws-cli/tags?per_page=30", config)
    if not isinstance(tags, list):
        raise BinaryUpdateError("aws-cli: tag metadata is not a list")
    for entry in tags:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name", "")
        text = name[1:] if name.startswith("v") else name
        if not re.fullmatch(r"2\.\d+\.\d+", text):
            continue
        commit = _fetch_json(
            f"https://api.github.com/repos/aws/aws-cli/commits/{entry['commit']['sha']}", config)
        published_at = parse_release_timestamp(commit["commit"]["committer"]["date"])
        if _eligible(published_at, config, now):
            return Candidate(parse_version(text), published_at, {"tag": name})
    raise BinaryUpdateError(f"aws-cli: no tag older than the minimum age")


def _install_aws(config: Config, tool: Tool, cand: Candidate) -> None:
    ver = cand.version.text
    bin_dir = config.runtime_bin_dir
    final = config.runtime_install_root / f"aws-cli-{ver}"
    if final.exists():
        raise BinaryUpdateError(f"versioned install already exists: {final}")
    url = f"https://awscli.amazonaws.com/awscli-exe-linux-x86_64-{ver}.zip"
    with tempfile.TemporaryDirectory(prefix=f".aws-cli-{ver}-", dir=config.runtime_install_root) as work:
        work_dir = Path(work)
        archive = _download(url, work_dir / "awscliv2.zip", config)
        extracted = work_dir / "x"
        extracted.mkdir()
        _extract_zip(archive, extracted)
        installer = extracted / "aws" / "install"
        installer.chmod(0o755)
        subprocess.run([str(installer), "-i", str(final), "-b", str(work_dir / "bin"), "--update"],
                       check=True, capture_output=True, text=True,
                       timeout=config.command_timeout_seconds)
        _make_read_only(final)
        links = {
            bin_dir / "aws": final / "v2/current/bin/aws",
            bin_dir / "aws_completer": final / "v2/current/bin/aws_completer",
        }
        old = _switch_links(links)
        try:
            result = subprocess.run([str(bin_dir / "aws"), "--version"], check=False,
                                    capture_output=True, text=True,
                                    timeout=config.command_timeout_seconds)
            if result.returncode != 0:
                raise BinaryUpdateError("aws failed its version check")
        except (BinaryUpdateError, OSError, subprocess.SubprocessError):
            _restore_links(old)
            shutil.rmtree(final, ignore_errors=True)
            raise


def _candidate_pypi(config: Config, now: datetime, tool: Tool) -> Candidate:
    data = _fetch_json(f"https://pypi.org/pypi/{tool.package}/json", config)
    ver_text = data["info"]["version"]
    version = parse_version(ver_text)
    files = data["releases"].get(ver_text, [])
    published = parse_release_timestamp(files[0]["upload_time_iso_8601"]) if files else None
    return Candidate(version, published, {})


def _uv_binary(config: Config) -> Path:
    candidate = config.runtime_bin_dir / "uv"
    if candidate.exists() or candidate.is_symlink():
        return candidate
    found = _find_tool(config, "uv", None)
    return found


def _install_uv_tool(config: Config, tool: Tool, cand: Candidate) -> None:
    uv = _uv_binary(config)
    subprocess.run([str(uv), "tool", "install", "--force", f"{tool.package}@{cand.version.text}"],
                   check=True, capture_output=True, text=True,
                   timeout=config.command_timeout_seconds)
    if not (config.runtime_bin_dir / tool.bin_name).exists():
        raise BinaryUpdateError(f"{tool.name}: uv did not create {tool.bin_name}")


def _candidate_npm(config: Config, now: datetime, tool: Tool) -> Candidate:
    data = _fetch_json(f"https://registry.npmjs.org/{tool.package}", config)
    latest = data["dist-tags"]["latest"]
    published = parse_release_timestamp(data["time"][latest])
    return Candidate(parse_version(latest), published, {})


def _install_npm_prefix(config: Config, tool: Tool, cand: Candidate) -> None:
    ver = cand.version.text
    bin_dir = config.runtime_bin_dir
    final = config.runtime_install_root / f"{tool.name}-{ver}"
    if final.exists():
        raise BinaryUpdateError(f"versioned install already exists: {final}")
    prefix = config.runtime_install_root / f".{tool.name}-{ver}-staging"
    shutil.rmtree(prefix, ignore_errors=True)
    subprocess.run([str(bin_dir / "npm"), "install", "-g", "--prefix", str(prefix),
                    f"{tool.package}@{ver}"],
                   check=True, capture_output=True, text=True,
                   timeout=config.command_timeout_seconds)
    os.replace(prefix, final)
    _make_read_only(final)
    links = {bin_dir / tool.bin_name: final / "bin" / tool.bin_name}
    old = _switch_links(links)
    try:
        result = subprocess.run([str(bin_dir / tool.bin_name), "--version"], check=False,
                                capture_output=True, text=True,
                                timeout=config.command_timeout_seconds)
        if result.returncode != 0:
            raise BinaryUpdateError(f"{bin_dir / tool.bin_name} failed its version check")
    except (BinaryUpdateError, OSError, subprocess.SubprocessError):
        _restore_links(old)
        shutil.rmtree(final, ignore_errors=True)
        raise


def _python_current(config: Config) -> Version | None:
    link = config.runtime_bin_dir / "python"
    try:
        found = subprocess.run([str(_uv_binary(config)), "python", "find", PYTHON_TRACK],
                               check=False, capture_output=True, text=True,
                               timeout=config.command_timeout_seconds)
        text = found.stdout.strip()
        match = re.search(r"cpython-(\d+\.\d+\.\d+)-", text)
        if match:
            return parse_version(match.group(1))
    except (BinaryUpdateError, RuntimeUpdateError, OSError, subprocess.SubprocessError):
        pass
    if link.exists():
        try:
            return _semver_in(_run_version(link, config))
        except (BinaryUpdateError, OSError, subprocess.SubprocessError):
            return None
    return None


def _install_python(config: Config, tool: Tool, cand: Candidate) -> None:
    uv = _uv_binary(config)
    subprocess.run([str(uv), "python", "install", PYTHON_TRACK], check=True,
                   capture_output=True, text=True, timeout=config.command_timeout_seconds)
    found = subprocess.run([str(uv), "python", "find", PYTHON_TRACK], check=True,
                           capture_output=True, text=True,
                           timeout=config.command_timeout_seconds).stdout.strip()
    if not found:
        raise BinaryUpdateError("python: uv did not report an interpreter")
    bin_dir = config.runtime_bin_dir
    links = {bin_dir / name: Path(found) for name in ("python", "python3", f"python{PYTHON_TRACK}")}
    _switch_links(links)
    result = subprocess.run([str(bin_dir / "python3"), "--version"], check=False,
                            capture_output=True, text=True,
                            timeout=config.command_timeout_seconds)
    if result.returncode != 0:
        raise BinaryUpdateError("python3 failed its version check")


RESOLVERS = {
    "archive": _candidate_archive,
    "terraform": _candidate_terraform,
    "kubectl": lambda c, n, t: _github_candidate(c, n, t),
    "helm": lambda c, n, t: _github_candidate(c, n, t),
    "aws": _aws_candidate,
    "uv-tool": _candidate_pypi,
    "npm-prefix": _candidate_npm,
    "python": lambda c, n, t: Candidate(_python_current(c) or Version(0, 0, 0), None, {}),
}

INSTALLERS = {
    "archive": _install_archive,
    "terraform": _install_terraform,
    "kubectl": _install_kubectl,
    "helm": _install_helm,
    "aws": _install_aws,
    "uv-tool": _install_uv_tool,
    "npm-prefix": _install_npm_prefix,
    "python": _install_python,
}
# archive installer signature differs; normalize below in _update_tool


def _current(config: Config, tool: Tool) -> Version | None:
    link = config.runtime_bin_dir / tool.link
    if tool.kind == "uv-tool":
        binary = config.runtime_bin_dir / tool.bin_name
        if not binary.exists():
            return None
        return _semver_in(_run_version(binary, config))
    if tool.kind == "python":
        return _python_current(config)
    return _managed_version(link, tool, config)


def _update_tool(config: Config, now: datetime, dry_run: bool, tool: Tool) -> dict[str, Any]:
    result: dict[str, Any] = {}
    current = _current(config, tool)
    if tool.kind in ("archive", "terraform", "kubectl", "helm", "aws", "npm-prefix"):
        if current is None:
            result["status"] = "unmanaged"
            result["current"] = None
            return result
    cand = RESOLVERS[tool.kind](config, now, tool)
    result["available"] = cand.version.text
    result["current"] = current.text if current else None
    if cand.published_at is not None:
        result["published_at"] = cand.published_at.isoformat()
    if tool.kind == "python":
        result["status"] = "eligible"
        if not dry_run:
            _install_python(config, tool, cand)
            result["status"] = "updated"
            updated = _current(config, tool)
            result["current"] = updated.text if updated else result["current"]
        return result
    if current is not None and cand.version <= current:
        result["status"] = "current"
        return result
    if not _eligible(cand.published_at, config, now):
        result["status"] = "waiting-release-age"
        return result
    result["status"] = "eligible"
    if not dry_run:
        INSTALLERS[tool.kind](config, tool, cand)
        result["status"] = "updated"
        result["current"] = cand.version.text
    return result


def update_binaries(config: Config, now: datetime, dry_run: bool) -> dict[str, Any]:
    """Check and safely update opted-in standalone binaries on Linux."""
    result: dict[str, Any] = {"status": "disabled", "tools": {}, "warnings": []}
    if not config.binary_updates_enabled or sys.platform != "linux":
        return result
    result["status"] = "checked"
    for name in ORDER:
        if name not in config.binary_tools:
            continue
        tool = TOOLS[name]
        try:
            result["tools"][name] = _update_tool(config, now, dry_run, tool)
        except (BinaryUpdateError, RuntimeUpdateError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            result["tools"][name] = {"status": "failed"}
            result["warnings"].append(f"{name} binary update skipped: {error}")
    for name in config.binary_tools:
        if name not in TOOLS:
            result["tools"][name] = {"status": "failed"}
            result["warnings"].append(f"{name} binary update skipped: unknown tool")
    return result
