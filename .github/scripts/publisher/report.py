from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path

from .config import (
    Config,
    PublishError,
    SourcePackage,
    require_environment,
)
from .metadata import repository_source_packages


def capture_packages(config: Config) -> set[SourcePackage]:
    return repository_source_packages(Path("repo") / config.logical_repository)


def summary_section(title: str, entries: Sequence[str]) -> str:
    lines = [f"<details><summary>{title} ({len(entries)})</summary>", ""]
    lines.extend(f"- {markdown_code(entry)}" for entry in entries)
    if not entries:
        lines.append("None.")
    lines.extend(("", "</details>"))
    return "\n".join(lines)


def markdown_code(value: str) -> str:
    longest_run = max(
        (len(match.group()) for match in re.finditer(r"`+", value)), default=0
    )
    fence = "`" * (longest_run + 1)
    padding = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{fence}{padding}{value}{padding}{fence}"


def package_version_groups(packages: Iterable[SourcePackage]) -> list[str]:
    versions: dict[str, set[str]] = defaultdict(set)
    for package in packages:
        versions[package.name].add(package.evr)
    return [
        f"{name}: {', '.join(sorted(package_versions))}"
        for name, package_versions in sorted(versions.items())
    ]


def summary(config: Config, before: set[SourcePackage]) -> None:
    repository = Path("repo") / config.logical_repository
    if not (repository / "repodata/repomd.xml").is_file():
        raise PublishError(f"Missing repository metadata: {repository}")
    after = repository_source_packages(repository)
    before_names = {package.name for package in before}
    after_names = {package.name for package in after}
    added = package_version_groups(
        package for package in after if package.name not in before_names
    )
    updated = package_version_groups(
        package for package in after - before if package.name in before_names
    )
    removed_versions = sorted(
        package.nevr for package in before - after if package.name in after_names
    )
    removed = sorted(before_names - after_names)
    content = "\n".join(
        (
            f"## Repository update: {config.logical_repository}",
            "",
            "| Change | Count |",
            "| --- | ---: |",
            f"| Added | {len(added)} |",
            f"| Updated | {len(updated)} |",
            f"| Removed versions | {len(removed_versions)} |",
            f"| Removed | {len(removed)} |",
            "",
            summary_section("Added packages", added),
            "",
            summary_section("Updated packages", updated),
            "",
            summary_section("Removed package versions", removed_versions),
            "",
            summary_section("Removed packages", removed),
            "",
        )
    )
    summary_path = Path(require_environment("GITHUB_STEP_SUMMARY"))
    try:
        with summary_path.open("a", encoding="utf-8") as stream:
            stream.write(content)
    except OSError as error:
        raise PublishError(
            f"Unable to write workflow summary {summary_path}: {error}"
        ) from error
