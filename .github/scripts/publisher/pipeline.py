"""Coordinate publication in the runner's disposable working tree."""

from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from . import (
    artifacts,
    deletion,
    releases,
    report,
    retention,
    site,
    snapshots,
    validation,
)
from .config import (
    LOGGER,
    PROFILES,
    REPOSITORY,
    REPOSITORY_NAME,
    SAFE_COMPONENT,
    Config,
    PublishError,
    SourcePackage,
    positive_setting,
    profile_order,
)
from .io import load_mapping, read_tsv, write_tsv
from .models import InventoryEntry


def batch_groups() -> list[Config]:
    groups = set()
    for path in Path("batch-descriptors").rglob("*.json"):
        document = load_mapping(path.read_text(encoding="utf-8"), str(path))
        profile = document.get("profile")
        release = str(document.get("releasever", ""))
        if (
            not isinstance(profile, str)
            or not release.isascii()
            or not release.isdigit()
        ):
            raise PublishError(f"Invalid repository group in {path}")
        groups.add((profile, release))
    if not groups:
        raise PublishError("Batch has no repository groups")
    return [
        Config.from_environment(group)
        for group in sorted(
            groups, key=lambda g: (profile_order(g[0]), int(g[1]), g[1])
        )
    ]


def retire_legacy_repositories(config: Config) -> None:
    """Retire unversioned repositories and testing overlays, excluding snapshots."""
    repo = Path("repo")
    state = Path("state")
    names = {path.parent.name for path in state.glob("*/inventory.tsv")}
    names.update(path.parent.parent.name for path in repo.glob("*/repodata/repomd.xml"))
    for name in sorted(names):
        if name in {"snapshots", "pruning"} or not SAFE_COMPONENT.fullmatch(name):
            continue
        base = name.removesuffix("-debuginfo")
        if REPOSITORY_NAME.fullmatch(base):
            continue
        inventory = state / name / "inventory.tsv"
        if inventory.is_file():
            inventory.with_name(".legacy-retired").touch()
        active = read_tsv(inventory, 5)
        if active:
            retired = inventory.with_name("retired.tsv")
            write_tsv(retired, [*read_tsv(retired, 5), *active], unique=True)
            write_tsv(inventory, ())

        directories = (repo / name, repo / f"{name}-debuginfo")
        if not any(directory.is_dir() for directory in directories):
            continue
        LOGGER.info("Retiring legacy repository %s", name)
        if base.endswith("-testing"):
            parent = base.removesuffix("-testing")
            match = REPOSITORY_NAME.fullmatch(parent)
            if (
                match
                and (not PROFILES or match[1] in PROFILES)
                and (repo / parent).is_dir()
            ):
                site.repofile(replace(config, branch=match[1], releasever=match[2]))
        for directory in directories:
            if directory.is_dir():
                shutil.rmtree(directory)


def prepare(config: Config) -> None:
    LOGGER.info("Preparing %s", config.logical_repository)
    releases.clear_release_cache()
    for directory in (Path("incoming"), Path("metadata-fragments")):
        if directory.exists():
            shutil.rmtree(directory)
    Path("incoming/rpms").mkdir(parents=True)
    for name in (config.logical_repository, config.debug_repository):
        (Path("repo") / name).mkdir(parents=True, exist_ok=True)
    config.inventory.parent.mkdir(parents=True, exist_ok=True)
    for path in (
        config.inventory,
        config.retired_inventory,
        config.applied_batches,
        config.applied_deletions,
    ):
        path.touch()


def finish_group(
    config: Config, before: set[SourcePackage], assignments: list[InventoryEntry]
) -> None:
    validation.validate(config)
    validation.repoclosure(config)
    site.repofile(config)
    releases.upload(config, assignments)
    report.summary(config, before)


def publish() -> None:
    retention_days = positive_setting(REPOSITORY["snapshot_retention_days"])
    groups = batch_groups()
    retire_legacy_repositories(groups[0])
    for config in groups:
        prepare(config)
        manifests = artifacts.batch(config)
        if manifests is None:
            continue
        before = report.capture_packages(config)
        packages = artifacts.download(config, manifests)
        assignments = artifacts.assign(config, packages)
        retention.metadata(config, assignments)
        finish_group(config, before, assignments)

    first = groups[0]
    snapshots.create_snapshot(
        repo_root=Path("repo"),
        state_root=Path("state"),
        current_date=datetime.now(UTC).date(),
        owner=first.repository_owner,
        project=first.repository,
        retention_days=retention_days,
    )
    site.site(first)


def delete() -> None:
    config = Config.from_environment()
    retire_legacy_repositories(config)
    prepare(config)
    before = report.capture_packages(config)
    deletion.delete_packages(config)
    finish_group(config, before, [])
    site.site(config)
