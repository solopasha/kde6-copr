from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from .config import (
    LOGGER,
    MAX_REMOTE_ATTEMPTS,
    SAFE_COMPONENT,
    Config,
    PublishError,
    repository_profile,
    require_environment,
)
from .io import (
    command,
    load_mapping,
    parallel_map,
    remote_command,
    write_text,
)
from .models import InventoryEntry, read_inventory
from .packages import safe_rpm_name


@dataclass(frozen=True, slots=True)
class ReleaseMetadata:
    body: str
    assets: tuple[dict[str, object], ...]


_release_metadata: dict[tuple[str, str], ReleaseMetadata] = {}
_release_metadata_lock = Lock()


def clear_release_cache() -> None:
    with _release_metadata_lock:
        _release_metadata.clear()


def cache_release_metadata(config: Config, tag: str, metadata: ReleaseMetadata) -> None:
    with _release_metadata_lock:
        _release_metadata[config.github_repository, tag] = metadata


def release_metadata(
    config: Config,
    tag: str,
    *,
    missing_ok: bool = False,
    refresh: bool = False,
) -> ReleaseMetadata | None:
    with _release_metadata_lock:
        if not refresh and (config.github_repository, tag) in _release_metadata:
            return _release_metadata[config.github_repository, tag]
        try:
            release = load_mapping(
                remote_command(
                    "gh",
                    "release",
                    "view",
                    tag,
                    "-R",
                    config.github_repository,
                    "--json",
                    "assets,body",
                    capture_output=True,
                    attempts=1 if missing_ok else MAX_REMOTE_ATTEMPTS,
                ),
                f"release {tag}",
            )
        except subprocess.CalledProcessError:
            if missing_ok:
                _release_metadata.pop((config.github_repository, tag), None)
                return None
            raise
        body = release.get("body")
        assets = release.get("assets")
        if not isinstance(body, str):
            raise PublishError(f"Invalid body returned for release {tag}")
        if not isinstance(assets, list):
            raise PublishError(f"Invalid asset list returned for release {tag}")
        metadata = ReleaseMetadata(
            body,
            tuple(asset for asset in assets if isinstance(asset, dict)),
        )
        _release_metadata[config.github_repository, tag] = metadata
        return metadata


def release_asset_records(config: Config, tag: str) -> tuple[dict[str, object], ...]:
    metadata = release_metadata(config, tag)
    if metadata is None:
        raise PublishError(f"Release {tag} does not exist")
    return metadata.assets


def release_assets(config: Config, tag: str) -> set[str]:
    return {
        asset["name"]
        for asset in release_asset_records(config, tag)
        if isinstance(asset.get("name"), str)
    }


def parse_github_timestamp(value: object, description: str) -> datetime:
    if not isinstance(value, str):
        raise PublishError(f"Missing creation time for {description}")
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as error:
        raise PublishError(
            f"Invalid creation time for {description}: {value!r}"
        ) from error
    if timestamp.tzinfo is None:
        raise PublishError(
            f"Creation time lacks a timezone for {description}: {value!r}"
        )
    return timestamp


def release_asset_creation_times(config: Config, tag: str) -> dict[str, datetime]:
    creation_times: dict[str, datetime] = {}
    for asset in release_asset_records(config, tag):
        name = asset.get("name")
        if not isinstance(name, str):
            continue
        creation_times[name] = parse_github_timestamp(
            asset.get("createdAt"),
            f"{name} in release {tag}",
        )
    return creation_times


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def verify_asset(config: Config, tag: str, name: str, asset: dict[str, object]) -> None:
    expected = file_sha256(Path("incoming/rpms") / safe_rpm_name(name))
    digest = asset.get("digest")
    if not digest:
        # Older assets can lack a server-provided digest.
        with tempfile.TemporaryDirectory() as directory:
            remote_command(
                "gh",
                "release",
                "download",
                tag,
                "-R",
                config.github_repository,
                "--pattern",
                name,
                "--dir",
                directory,
            )
            digest = file_sha256(Path(directory) / name)
    if digest != expected:
        raise PublishError(f"Release asset checksum mismatch for {tag}/{name}")


def upload_asset(item: tuple[Config, str, str]) -> None:
    config, tag, name = item
    LOGGER.info("Uploading package %s to %s", name, tag)
    for attempt in range(1, MAX_REMOTE_ATTEMPTS + 1):
        try:
            command(
                "gh",
                "release",
                "upload",
                tag,
                Path("incoming/rpms") / safe_rpm_name(name),
                "-R",
                config.github_repository,
            )
            return
        except subprocess.CalledProcessError:
            metadata = release_metadata(config, tag, refresh=True)
            if metadata is not None:
                for asset in metadata.assets:
                    if asset.get("name") == name:
                        verify_asset(config, tag, name, asset)
                        return
            if attempt == MAX_REMOTE_ATTEMPTS:
                raise
            delay = 2 ** (attempt - 1)
            LOGGER.warning(
                "Upload of %s failed (attempt %d/%d); retrying in %d seconds",
                name,
                attempt,
                MAX_REMOTE_ATTEMPTS,
                delay,
            )
            time.sleep(delay)


def repofile_url(config: Config, branch: str, repository: str) -> str:
    filename = f"{config.repository}-{branch}-{config.releasever}.repo"
    return (
        f"https://{config.repository_owner}.github.io/"
        f"{config.repository}/{repository}/{filename}"
    )


def pages_repository_url(config: Config, repository: str) -> str:
    return (
        f"https://{config.repository_owner}.github.io/{config.repository}/{repository}/"
    )


def repository_from_release_tag(config: Config, tag: str) -> str:
    for repository in (config.logical_repository, config.debug_repository):
        if re.fullmatch(rf"{re.escape(repository)}-rpm-\d{{4}}", tag):
            return repository
    raise PublishError(f"Invalid release tag for {config.logical_repository}: {tag}")


def release_notes(config: Config, tag: str) -> str:
    repository = repository_from_release_tag(config, tag)
    if repository == config.debug_repository:
        return ""
    profile = config.profile
    display_name = profile.display_name
    repository_id = f"{config.repository}-github:{profile.name}"
    commands: list[str] = []
    introduction = "Install the repository configuration with:"
    if profile.dependency_repositories:
        dependencies = [
            repository_profile(name) for name in profile.dependency_repositories
        ]
        dependency_names = ", ".join(
            dependency.display_name for dependency in dependencies
        )
        introduction = (
            f"{display_name} uses packages from {dependency_names}. Install all "
            "repository configurations with:"
        )
        for dependency in dependencies:
            dependency_repository = f"{dependency.name}-{config.releasever}"
            commands.append(
                "sudo dnf config-manager addrepo --from-repofile="
                + repofile_url(
                    config,
                    dependency.name,
                    dependency_repository,
                )
            )
    commands.append(
        "sudo dnf config-manager addrepo --from-repofile="
        + repofile_url(config, profile.name, config.logical_repository)
    )
    command_block = "\n".join(commands)
    summary = f"RPM packages from the {display_name} package stream."
    if profile.source_branch != profile.name:
        source = repository_profile(profile.source_branch)
        summary = (
            f"{display_name} packages built from the {source.display_name} "
            "package stream."
        )
    return f"""# {display_name} repository for Fedora {config.releasever}

{summary}

> This release stores RPM assets used by the repository metadata.
> Install the repository configuration instead of downloading RPMs manually.

## Enable the repository

{introduction}

```console
{command_block}
```

Repository ID: `{repository_id}`
"""


def update_release_notes(
    config: Config,
    tag: str,
    notes: str,
    metadata: ReleaseMetadata | None = None,
) -> None:
    if metadata is None:
        metadata = release_metadata(config, tag)
    if metadata is None:
        raise PublishError(f"Release {tag} does not exist")
    if metadata.body == notes:
        LOGGER.debug("Release description for %s is already current", tag)
        return
    LOGGER.info("Updating release description for %s", tag)
    remote_command(
        "gh",
        "release",
        "edit",
        tag,
        "-R",
        config.github_repository,
        "--notes",
        notes,
    )
    cache_release_metadata(config, tag, ReleaseMetadata(notes, metadata.assets))


def update_existing_release(config: Config, tag: str) -> None:
    metadata = release_metadata(config, tag, missing_ok=True)
    if metadata is not None:
        update_release_notes(config, tag, release_notes(config, tag), metadata)


def ensure_release(config: Config, tag: str) -> None:
    notes = release_notes(config, tag)
    metadata = release_metadata(config, tag, missing_ok=True)
    if metadata is not None:
        update_release_notes(config, tag, notes, metadata)
        return
    for attempt in range(1, MAX_REMOTE_ATTEMPTS + 1):
        try:
            command(
                "gh",
                "release",
                "create",
                tag,
                "-R",
                config.github_repository,
                "--title",
                tag,
                "--notes",
                notes,
            )
            cache_release_metadata(config, tag, ReleaseMetadata(notes, ()))
            return
        except subprocess.CalledProcessError:
            metadata = release_metadata(config, tag, missing_ok=True, refresh=True)
            if metadata is not None:
                update_release_notes(config, tag, notes, metadata)
                return
            if attempt == MAX_REMOTE_ATTEMPTS:
                raise
            delay = 2 ** (attempt - 1)
            LOGGER.warning(
                "Creation of %s failed (attempt %d/%d); retrying in %d seconds",
                tag,
                attempt,
                MAX_REMOTE_ATTEMPTS,
                delay,
            )
            time.sleep(delay)


def upload(config: Config, assignments: list[InventoryEntry]) -> None:
    if not config.inventory.is_file():
        raise PublishError(f"Missing inventory: {config.inventory}")
    grouped: dict[str, list[InventoryEntry]] = defaultdict(list)
    for row in assignments:
        grouped[row.release_tag].append(row)
    active_tags = {row.release_tag for row in read_inventory(config.inventory)}
    retired_tags = {row.release_tag for row in read_inventory(config.retired_inventory)}
    for tag in sorted(active_tags - grouped.keys()):
        update_existing_release(config, tag)
    for tag in sorted(retired_tags - active_tags):
        if not release_notes(config, tag):
            update_existing_release(config, tag)
    transfers: list[tuple[Config, str, str]] = []
    for tag, rows in sorted(grouped.items()):
        ensure_release(config, tag)
        existing = {
            asset.get("name"): asset for asset in release_asset_records(config, tag)
        }
        for entry in rows:
            name = entry.filename
            if name in existing:
                verify_asset(config, tag, name, existing[name])
            else:
                transfers.append((config, tag, name))
    parallel_map(upload_asset, transfers, config.max_parallel_transfers)
    generation = require_environment("PUBLISH_GENERATION")
    if not SAFE_COMPONENT.fullmatch(generation):
        raise PublishError("PUBLISH_GENERATION contains unsafe characters")
    write_generation_marker(config, generation)


def write_generation_marker(config: Config, generation: str) -> None:
    created_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    repository = config.logical_repository
    marker = {
        "created_at": created_at,
        "generation": generation,
        "repository": repository,
    }
    write_text(
        Path("repo") / repository / "generation.json",
        json.dumps(marker, indent=2, sort_keys=True) + "\n",
    )
