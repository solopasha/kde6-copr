from __future__ import annotations

import filecmp
import re
import shutil
from collections import defaultdict
from pathlib import Path

from .config import LOGGER, PACKAGE_KINDS, SAFE_COMPONENT, Config, PublishError
from .io import load_mapping, parallel_map, read_tsv, remote_command
from .models import InventoryEntry, Manifest, Package, read_inventory, write_inventory
from .packages import (
    package_is_excluded,
    package_kind,
    parse_bucket,
    release_matches_releasever,
    rpm_name_and_release,
    rpm_source_name,
    safe_rpm_name,
    select_bucket,
)
from .releases import release_assets


def pull_manifest(item: tuple[Path, str, str]) -> tuple[str, Path]:
    manifests_directory, reference, digest = item
    destination = manifests_directory / digest.removeprefix("sha256:")
    destination.mkdir(parents=True, exist_ok=True)
    LOGGER.info("Downloading package manifest %s", reference)
    remote_command("oras", "pull", reference, "-o", destination)
    return reference, destination


def resolve_manifest(item: tuple[str, str, str]) -> Manifest:
    package_name, image, tag = item
    descriptor = load_mapping(
        remote_command(
            "oras",
            "manifest",
            "fetch",
            "--descriptor",
            f"{image}:{tag}",
            capture_output=True,
        ),
        f"descriptor for {image}:{tag}",
    )
    digest = descriptor.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise PublishError(f"Invalid digest returned for {image}:{tag}")
    return Manifest(package_name, f"{image}@{digest}", digest)


def batch(config: Config) -> list[Manifest] | None:
    """Resolve only immutable artifact references declared by this batch."""
    config.applied_batches.parent.mkdir(parents=True, exist_ok=True)
    config.applied_batches.touch()
    applied = read_tsv(config.applied_batches, 2)
    if (config.batch_id, config.commit_sha) in applied:
        LOGGER.info("Batch %s was already committed; nothing to do", config.batch_id)
        return None

    descriptor_root = Path("batch-descriptors")
    descriptor_paths = sorted(descriptor_root.rglob("*.json"))
    if not descriptor_paths:
        raise PublishError(f"No descriptors found for batch {config.batch_id}")
    by_build: dict[int, tuple[str, str, str]] = {}
    for path in descriptor_paths:
        document = load_mapping(path.read_text(encoding="utf-8"), str(path))
        try:
            schema = document["schema"]
            batch_id = str(document["batch_id"])
            build_id = int(document["build_id"])
            commit_sha = str(document["commit_sha"]).lower()
            branch = str(document["branch"])
            profile = str(document["profile"])
            releasever = str(document["releasever"])
            package = str(document["package"])
            reference = str(document["oci_reference"])
        except (KeyError, TypeError, ValueError) as error:
            raise PublishError(f"Invalid batch descriptor {path}: {error}") from error
        if (
            schema != 1
            or batch_id != config.batch_id
            or commit_sha != config.commit_sha
        ):
            raise PublishError(
                f"Descriptor {path} does not belong to the requested batch"
            )
        if build_id < 1 or not SAFE_COMPONENT.fullmatch(package):
            raise PublishError(
                f"Descriptor {path} contains an invalid build or package"
            )
        expected_prefix = (
            f"ghcr.io/{config.github_repository.lower()}/{package.lower()}:"
        )
        if not reference.startswith(expected_prefix) or not SAFE_COMPONENT.fullmatch(
            reference.removeprefix(expected_prefix)
        ):
            raise PublishError(f"Descriptor {path} contains an unsafe OCI reference")
        if profile != config.branch or releasever != config.releasever:
            continue
        if branch != config.profile.source_branch:
            raise PublishError(f"Descriptor {path} has the wrong source branch")
        row = (package, reference.rsplit(":", 1)[0], reference.rsplit(":", 1)[1])
        previous = by_build.get(build_id)
        if previous is not None and previous != row:
            raise PublishError(f"Conflicting descriptors for build {build_id}")
        by_build[build_id] = row

    resolved = parallel_map(
        resolve_manifest, sorted(set(by_build.values())), config.max_parallel_transfers
    )
    known = {
        row.manifest_digest
        for path in (config.inventory, config.retired_inventory)
        for row in read_inventory(path)
    }
    return [manifest for manifest in resolved if manifest.digest not in known]


def download(config: Config, resolved: list[Manifest]) -> list[Package]:
    manifests = Path("incoming/manifests")
    rpms = Path("incoming/rpms")
    manifests.mkdir(parents=True, exist_ok=True)
    rpms.mkdir(parents=True, exist_ok=True)
    references_by_digest: dict[str, set[str]] = defaultdict(set)
    for manifest in resolved:
        reference, digest = manifest.reference, manifest.digest
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise PublishError(f"Invalid manifest digest: {digest!r}")
        references_by_digest[digest].add(reference)

    transfers = [
        (manifests, min(references), digest)
        for digest, references in sorted(references_by_digest.items())
    ]
    downloads = parallel_map(
        pull_manifest,
        transfers,
        config.max_parallel_transfers,
    )
    candidates_by_name: dict[str, str] = {}
    for _, destination in downloads:
        digest = f"sha256:{destination.name}"
        for rpm_file in destination.rglob("*.rpm"):
            name = safe_rpm_name(rpm_file.name)
            target = rpms / name
            if target.exists() and not filecmp.cmp(rpm_file, target, shallow=False):
                raise PublishError(f"Conflicting RPM assets have the same name: {name}")
            if not target.exists():
                shutil.copy2(rpm_file, target)
            candidates_by_name.setdefault(name, digest)
    known = {
        row.filename
        for path in (config.inventory, config.retired_inventory)
        for row in read_inventory(path)
    }
    new_rpms: list[Package] = []
    for name, digest in sorted(candidates_by_name.items()):
        rpm_path = rpms / name
        source_name = rpm_source_name(rpm_path)
        if package_is_excluded(source_name, config.excluded_sources):
            LOGGER.info("Skipping %s: source package %s is excluded", name, source_name)
            continue
        package_name, release = rpm_name_and_release(rpm_path)
        if not release_matches_releasever(release, config.releasever):
            LOGGER.info("Skipping %s: not built for Fedora %s", name, config.releasever)
        elif name not in known:
            kind = package_kind(package_name)
            new_rpms.append(Package(name, kind, digest))
    return new_rpms


def assign(config: Config, new_rpms: list[Package]) -> list[InventoryEntry]:
    inventory = read_inventory(config.inventory)
    retired = read_inventory(config.retired_inventory)
    bucket_history = [
        (row, parse_bucket(row, config, source))
        for source, rows in (
            (config.inventory, inventory),
            (config.retired_inventory, retired),
        )
        for row in rows
    ]
    assignments: list[InventoryEntry] = []
    for kind in PACKAGE_KINDS:
        repository_name = config.repository_for_kind(kind)
        kind_rows = [row for row in new_rpms if row.kind == kind]
        if not kind_rows:
            continue
        known_buckets = {bucket for row, bucket in bucket_history if row.kind == kind}

        bucket_counts: dict[int, int] = {}
        for bucket in sorted(known_buckets):
            tag = f"{repository_name}-rpm-{bucket:04d}"
            bucket_counts[bucket] = len(release_assets(config, tag))
            LOGGER.info(
                "Release bucket %s contains %d/%d assets",
                tag,
                bucket_counts[bucket],
                config.max_assets_per_release,
            )
        if not bucket_counts:
            bucket_counts[1] = 0

        for package in kind_rows:
            bucket = select_bucket(bucket_counts, config.max_assets_per_release)
            if bucket not in bucket_counts:
                bucket_counts[bucket] = 0
            tag = f"{repository_name}-rpm-{bucket:04d}"
            entry = InventoryEntry(
                package.filename, kind, bucket, tag, package.manifest_digest
            )
            inventory.append(entry)
            assignments.append(entry)
            bucket_counts[bucket] += 1
    write_inventory(config.inventory, inventory)
    return assignments
