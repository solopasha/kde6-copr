from __future__ import annotations

import fnmatch
import re
from collections.abc import Sequence
from pathlib import Path

from .config import DEBUG_PACKAGE_SUFFIXES, Config, PublishError
from .io import command
from .models import InventoryEntry


def safe_rpm_name(name: str) -> str:
    safe_name = name.replace("~", "_").replace("^", "_")
    if Path(safe_name).name != safe_name or not safe_name.endswith(".rpm"):
        raise PublishError(f"Unsafe RPM filename: {name!r}")
    return safe_name


def rpm_name_and_release(path: Path) -> tuple[str, str]:
    output = command(
        "rpm", "-qp", "--qf", "%{NAME}\t%{RELEASE}", path, capture_output=True
    ).strip()
    fields = output.split("\t")
    if len(fields) != 2 or any(
        not field or any(character in field for character in "\n\r") for field in fields
    ):
        raise PublishError(f"Unable to determine package name and release for {path}")
    return fields[0], fields[1]


def release_matches_releasever(release: str, releasever: str) -> bool:
    return re.search(rf"\.fc{re.escape(releasever)}(?:[._]|$)", release) is not None


def rpm_source_name(path: Path) -> str:
    source_name = command(
        "dnf", "-q", "rq", "--qf", "%{source_name}", path, capture_output=True
    ).strip()
    if not source_name or "\n" in source_name:
        raise PublishError(f"Unable to determine a unique source name for {path}")
    return source_name


def package_kind(package_name: str) -> str:
    if package_name.endswith(DEBUG_PACKAGE_SUFFIXES):
        return "debuginfo"
    return "packages"


def package_is_excluded(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def parse_bucket(entry: InventoryEntry, config: Config, source: Path) -> int:
    name, kind, bucket, tag = (
        entry.filename,
        entry.kind,
        entry.bucket,
        entry.release_tag,
    )
    repository = config.repository_for_kind(kind)
    expected_tag = f"{repository}-rpm-{bucket:04d}"
    if tag != expected_tag:
        raise PublishError(
            f"Invalid release tag in {source} for {name}: expected {expected_tag}, found {tag}"
        )
    return bucket


def select_bucket(bucket_counts: dict[int, int], maximum: int) -> int:
    available = [bucket for bucket, count in bucket_counts.items() if count < maximum]
    return min(available) if available else max(bucket_counts, default=0) + 1
