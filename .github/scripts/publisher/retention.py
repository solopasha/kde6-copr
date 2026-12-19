from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from .config import LOGGER, Config
from .io import read_tsv, write_text, write_tsv
from .metadata import (
    generate_repository,
    repository_package_names,
    repository_package_names_for_retention,
    repository_source_packages,
    retain_repository_packages,
)
from .models import InventoryEntry, read_inventory, write_inventory
from .releases import release_asset_creation_times


def packages_within_retention_period(
    config: Config,
    assignments: list[InventoryEntry],
    current_time: datetime | None = None,
    eligible_names: set[str] | None = None,
) -> set[str]:
    inventory = read_inventory(config.inventory)
    if eligible_names is None:
        eligible_names = {row.filename for row in inventory}
    new_names = {row.filename for row in assignments}
    retained = set(new_names)
    cutoff = (current_time or datetime.now(UTC)) - config.profile.retention.max_age
    rows_by_tag: dict[str, list[InventoryEntry]] = defaultdict(list)
    for row in inventory:
        if row.filename in eligible_names and row.filename not in new_names:
            rows_by_tag[row.release_tag].append(row)
    for tag, rows in sorted(rows_by_tag.items()):
        creation_times = release_asset_creation_times(config, tag)
        for entry in rows:
            name = entry.filename
            created_at = creation_times.get(name)
            if created_at is None:
                LOGGER.warning(
                    "Keeping %s because its creation time is unavailable in %s",
                    name,
                    tag,
                )
                retained.add(name)
            elif created_at >= cutoff:
                retained.add(name)
    return retained


def apply_retention(config: Config, assignments: list[InventoryEntry]) -> None:
    inventory = read_inventory(config.inventory)
    eligible_inventory_names = {row.filename for row in inventory}
    retained_names: set[str] = set()
    policy = config.profile.retention
    recent_names = packages_within_retention_period(
        config, assignments, eligible_names=eligible_inventory_names
    )
    for repository_name in (config.logical_repository, config.debug_repository):
        repository = Path("repo") / repository_name
        eligible_names = repository_package_names(
            repository, excluded_sources=config.excluded_sources
        )
        eligible_names.intersection_update(eligible_inventory_names)
        retain_repository_packages(repository, eligible_names)

        current_names = repository_package_names(repository)
        newest_names = (
            repository_package_names(repository, latest_limit=1)
            if policy.always_keep_newest
            else set()
        )
        age_retained_names = (current_names & recent_names) | newest_names
        expired_count = len(current_names - age_retained_names)
        if expired_count:
            LOGGER.info(
                "Retiring %d RPMs older than %d days from %s",
                expired_count,
                policy.max_age.days,
                repository_name,
            )
        retain_repository_packages(repository, age_retained_names)
        retained = repository_package_names_for_retention(repository, policy)
        retain_repository_packages(repository, retained)
        retained_names.update(retained)

    active = [row for row in inventory if row.filename in retained_names]
    newly_retired = [row for row in inventory if row.filename not in retained_names]
    retired = read_inventory(config.retired_inventory)
    write_inventory(config.inventory, active)
    write_inventory(config.retired_inventory, (*retired, *newly_retired))
    if newly_retired:
        LOGGER.info("Retired %d RPM assets", len(newly_retired))


def metadata(config: Config, assignments: list[InventoryEntry]) -> None:
    generate_repository(config, "packages", config.logical_repository, assignments)
    generate_repository(config, "debuginfo", config.debug_repository, assignments)
    apply_retention(config, assignments)
    packages = repository_source_packages(Path("repo") / config.logical_repository)
    content = "".join(
        f"{nvr}\n" for nvr in sorted({package.nvr for package in packages})
    )
    write_text(config.package_list, content)
    write_tsv(
        config.applied_batches,
        (*read_tsv(config.applied_batches, 2), (config.batch_id, config.commit_sha)),
        unique=True,
    )
