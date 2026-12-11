#!/usr/bin/env python3
"""Synchronize the latest RootHide .deb releases into this APT repository."""

from __future__ import annotations

import hashlib
import os
import pathlib
import subprocess
import sys
from typing import Any

import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEBS = ROOT / "debs"
API = "https://api.github.com"
ARCH = "iphoneos-arm64e"
SOURCES = [
    {
        "repo": "jumeny/unbound",
        "label": "Unbound",
        "tag_prefix": "roothide-",
        "asset_suffix": ".deb",
        "exclude_suffixes": (".sha256",),
        "token_env": None,
    },
    {
        "repo": "jumeny/VirtualMac",
        "label": "VirtualMac",
        "tag_prefix": "roothide-",
        "asset_suffix": ".deb",
        "exclude_suffixes": (),
        "token_env": None,
    },
    {
        "repo": "jumeny/InputBridge",
        "label": "InputBridge",
        "tag_prefix": None,
        "asset_suffix": ".deb",
        "exclude_suffixes": (),
        "token_env": "INPUTBRIDGE_READ_TOKEN",
    },
]


def api_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def get_latest_deb(source: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    token_name = source["token_env"]
    token = os.environ.get(token_name) if token_name else None

    if token_name and not token:
        print(f"::warning::Skipping {source['label']}: add the {token_name} Actions secret to include its private release.")
        return None

    url = f"{API}/repos/{source['repo']}/releases?per_page=100"
    response = requests.get(url, headers=api_headers(token), timeout=30)
    response.raise_for_status()
    releases = response.json()

    for release in releases:
        if release.get("draft"):
            continue
        if source["tag_prefix"] and not release.get("tag_name", "").startswith(source["tag_prefix"]):
            continue

        for asset in release.get("assets", []):
            name = asset.get("name", "")
            if not name.endswith(source["asset_suffix"]):
                continue
            if any(name.endswith(suffix) for suffix in source["exclude_suffixes"]):
                continue
            return release, asset

    print(f"::warning::No matching RootHide .deb release found for {source['label']}.")
    return None


def download_asset(source: dict[str, Any], asset: dict[str, Any], destination: pathlib.Path) -> None:
    token_name = source["token_env"]
    token = os.environ.get(token_name) if token_name else None
    headers = api_headers(token)
    headers["Accept"] = "application/octet-stream"

    url = f"{API}/repos/{source['repo']}/releases/assets/{asset['id']}"
    response = requests.get(url, headers=headers, timeout=120)
    response.raise_for_status()

    # GitHub may return JSON metadata instead of the binary if the asset endpoint
    # does not negotiate an octet-stream response.
    if response.headers.get("Content-Type", "").startswith("application/json"):
        raise RuntimeError(f"GitHub returned asset metadata instead of the .deb for {asset['name']}")

    destination.write_bytes(response.content)
    if not destination.exists() or destination.stat().st_size == 0:
        raise RuntimeError(f"Downloaded asset is empty: {asset['name']}")


def package_field(deb: pathlib.Path, field: str) -> str:
    result = subprocess.run(
        ["dpkg-deb", "-f", str(deb), field],
        check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def add_roothide_metadata(packages_file: pathlib.Path) -> None:
    raw = packages_file.read_text(encoding="utf-8").strip()
    if not raw:
        return

    paragraphs = []
    for paragraph in raw.split("\n\n"):
        fields = paragraph.splitlines()
        if not any(line.startswith("Package: ") for line in fields):
            continue
        if not any(line.startswith("RootHide: ") for line in fields):
            fields.append("RootHide: true")
        tags = next((line[5:].strip() for line in fields if line.startswith("Tag: ")), "")
        if "roothide::compatible" not in tags:
            new_tags = f"{tags}, roothide::compatible" if tags else "roothide::compatible"
            fields = [line for line in fields if not line.startswith("Tag: ")]
            fields.append(f"Tag: {new_tags}")
        paragraphs.append("\n".join(fields))

    packages_file.write_text("\n\n".join(paragraphs) + "\n", encoding="utf-8")


def write_release_file() -> None:
    entries = []
    for name in ("Packages", "Packages.gz"):
        path = ROOT / name
        data = path.read_bytes()
        entries.append((hashlib.sha256(data).hexdigest(), len(data), name))

    lines = [
        "Origin: jumeny",
        "Label: jumeny",
        "Suite: stable",
        "Codename: ios",
        f"Architectures: {ARCH}",
        "Components: main",
        "Description: Minimal RootHide package repository",
        "SHA256:",
    ]
    for digest, size, name in entries:
        lines.append(f" {digest} {size} {name}")
    (ROOT / "Release").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    DEBS.mkdir(exist_ok=True)
    for item in DEBS.iterdir():
        if item.is_file():
            item.unlink()

    synced = 0
    for source in SOURCES:
        selected = get_latest_deb(source)
        if not selected:
            continue

        release, asset = selected
        filename = pathlib.Path(asset["name"]).name
        destination = DEBS / filename
        print(f"Syncing {source['label']} {release.get('tag_name')} -> {filename}")
        download_asset(source, asset, destination)

        architecture = package_field(destination, "Architecture")
        if architecture != ARCH:
            destination.unlink(missing_ok=True)
            raise RuntimeError(
                f"Refusing {filename}: Architecture is {architecture!r}, expected {ARCH!r}"
            )
        # Verify that the file is a readable Debian package before indexing it.
        package_field(destination, "Package")
        package_field(destination, "Version")
        synced += 1

    if synced == 0:
        raise RuntimeError("No RootHide packages were synchronized.")

    subprocess.run(
        ["dpkg-scanpackages", "-m", "-a", ARCH, "debs", "/dev/null"],
        cwd=ROOT, check=True, stdout=(ROOT / "Packages").open("w", encoding="utf-8")
    )
    add_roothide_metadata(ROOT / "Packages")

    import gzip
    with (ROOT / "Packages").open("rb") as source, gzip.open(ROOT / "Packages.gz", "wb", compresslevel=9) as target:
        target.write(source.read())

    write_release_file()
    print(f"Indexed {synced} RootHide package(s).")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"::error::{exc}")
        raise
