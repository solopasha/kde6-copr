from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from .config import LOGGER, SAFE_COMPONENT, Config, PublishError, require_environment
from .io import read_tsv, write_text, write_tsv
from .metadata import (
    repository_packages_by_source,
    repository_source_packages,
    retain_repository_packages,
)
from .models import read_inventory, write_inventory


def deletion_request() -> tuple[str, tuple[str, ...]]:
    deletion_id = require_environment("DELETE_ID")
    if not SAFE_COMPONENT.fullmatch(deletion_id):
        raise PublishError("DELETE_ID contains unsafe characters")
    packages = tuple(
        sorted(
            set(
                filter(
                    None,
                    re.split(r"[\s,]+", require_environment("DELETE_PACKAGES")),
                )
            )
        )
    )
    if not packages:
        raise PublishError("DELETE_PACKAGES must contain at least one source package")
    for package in packages:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._-]*", package):
            raise PublishError(f"Invalid source package name: {package!r}")
    return deletion_id, packages


def delete_packages(config: Config) -> None:
    deletion_id, requested = deletion_request()
    inventory = read_inventory(config.inventory)
    retired = read_inventory(config.retired_inventory)
    previously_deleted = {row[0] for row in read_tsv(config.applied_deletions, 2)}
    repositories = (
        (config.logical_repository, "packages"),
        (config.debug_repository, "debuginfo"),
    )
    names_by_source: dict[str, set[str]] = defaultdict(set)
    for repository_name, _ in repositories:
        repository = Path("repo") / repository_name
        if not (repository / "repodata/repomd.xml").is_file():
            raise PublishError(f"Missing repository metadata: {repository}")
        for source, names in repository_packages_by_source(repository).items():
            names_by_source[source].update(names)

    unknown = sorted(set(requested) - names_by_source.keys() - previously_deleted)
    if unknown:
        raise PublishError(
            "Source packages are not present in the repository: " + ", ".join(unknown)
        )
    deleted_names = {
        name for source in requested for name in names_by_source.get(source, ())
    }
    inventory_names = {row.filename for row in inventory}
    missing_inventory = sorted(deleted_names - inventory_names)
    if missing_inventory:
        raise PublishError(
            "Repository packages are missing from inventory: "
            + ", ".join(missing_inventory)
        )

    active = [row for row in inventory if row.filename not in deleted_names]
    deleted = [row for row in inventory if row.filename in deleted_names]
    write_inventory(config.inventory, active)
    write_inventory(config.retired_inventory, (*retired, *deleted))

    for repository_name, kind in repositories:
        retained = {row.filename for row in active if row.kind == kind}
        retain_repository_packages(Path("repo") / repository_name, retained)
    packages = repository_source_packages(Path("repo") / config.logical_repository)
    write_text(
        config.package_list,
        "".join(f"{package.nvr}\n" for package in sorted(packages)),
    )
    LOGGER.info(
        "Deleted %d RPMs for source packages %s",
        len(deleted_names),
        ", ".join(requested),
    )
    write_tsv(
        config.applied_deletions,
        (
            *read_tsv(config.applied_deletions, 2),
            *((source, deletion_id) for source in requested),
        ),
        unique=True,
    )
