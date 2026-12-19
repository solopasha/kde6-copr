from __future__ import annotations

import bz2
import gzip
import hashlib
import lzma
import os
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlparse

from .config import (
    LOCAL_COMMAND_TIMEOUT,
    Config,
    PathArgument,
    PublishError,
    RetentionPolicy,
    SourcePackage,
)
from .io import command, serialize_xml
from .models import InventoryEntry
from .packages import package_is_excluded, safe_rpm_name


def generate_repository(
    config: Config, kind: str, output: str, assignments: list[InventoryEntry]
) -> None:
    repository = Path("repo") / output
    repository.mkdir(parents=True, exist_ok=True)
    sources: list[str] = []
    if (repository / "repodata/repomd.xml").is_file():
        sources.extend(("--repo", str(repository)))
    grouped: dict[str, list[InventoryEntry]] = defaultdict(list)
    for row in assignments:
        if row.kind == kind:
            grouped[row.release_tag].append(row)
    for tag, rows in sorted(grouped.items()):
        fragment = Path("metadata-fragments") / tag
        shutil.rmtree(fragment, ignore_errors=True)
        fragment.mkdir(parents=True)
        for entry in rows:
            name = entry.filename
            source = Path("incoming/rpms") / safe_rpm_name(name)
            if not source.is_file():
                raise PublishError(f"Missing RPM for metadata generation: {source}")
            os.link(source, fragment / name)
        command(
            "createrepo_c",
            "--baseurl",
            f"https://github.com/{config.github_repository}/releases/download/{tag}/",
            fragment,
        )
        sources.extend(("--repo", str(fragment)))
    if not sources:
        command("createrepo_c", repository)
    elif grouped:
        merged = Path(f"merged-{output}")
        shutil.rmtree(merged, ignore_errors=True)
        command("mergerepo_c", "--all", "-o", merged, *sources)
        generated = merged / "repodata"
        if not (generated / "repomd.xml").is_file():
            raise PublishError(f"mergerepo_c did not create metadata for {output}")
        shutil.rmtree(repository / "repodata", ignore_errors=True)
        generated.replace(repository / "repodata")


def repository_packages_by_source(
    repository: Path,
    latest_limit: int | None = None,
    excluded_sources: Sequence[str] = (),
    included_sources: Sequence[str] = (),
) -> dict[str, set[str]]:
    repo_id = f"retention-{repository.name}"
    arguments: list[PathArgument] = [
        "dnf",
        "-q",
        "--refresh",
        f"--repofrompath={repo_id},{repository}",
        f"--repo={repo_id}",
        "rq",
        "--qf",
        "%{source_name}\\t%{location}\\n",
    ]
    if latest_limit is not None:
        arguments.extend(("--latest-limit", str(latest_limit)))
    output = command(*arguments, capture_output=True)
    names: dict[str, set[str]] = defaultdict(set)
    for line in output.splitlines():
        source_name, separator, location = line.partition("\t")
        if not separator:
            source_name, separator, location = line.partition("\\t")
        if not separator:
            raise PublishError(
                f"Invalid package query output for {repository}: {line!r}"
            )
        if package_is_excluded(source_name, excluded_sources):
            continue
        if included_sources and source_name not in included_sources:
            continue
        name = unquote(Path(urlparse(location).path).name)
        if name:
            names[source_name].add(safe_rpm_name(name))
    return names


def repository_package_names(
    repository: Path,
    latest_limit: int | None = None,
    excluded_sources: Sequence[str] = (),
    included_sources: Sequence[str] = (),
) -> set[str]:
    return {
        name
        for names in repository_packages_by_source(
            repository,
            latest_limit,
            excluded_sources,
            included_sources,
        ).values()
        for name in names
    }


def repository_package_names_for_retention(
    repository: Path, policy: RetentionPolicy
) -> set[str]:
    retained = repository_package_names(repository, policy.default_versions)
    sources_by_limit: dict[int, list[str]] = defaultdict(list)
    for source_name, limit in policy.source_version_overrides.items():
        sources_by_limit[limit].append(source_name)
    for limit, source_names in sorted(sources_by_limit.items()):
        retained.update(
            repository_package_names(
                repository,
                latest_limit=limit,
                included_sources=source_names,
            )
        )
    return retained


def local_metadata_path(repository: Path, href: str, source: Path) -> Path:
    candidate = repository / href
    try:
        candidate.resolve(strict=True).relative_to(repository.resolve(strict=True))
    except (FileNotFoundError, ValueError) as error:
        raise PublishError(
            f"Unsafe or missing metadata path in {source}: {href}"
        ) from error
    return candidate


def compress_metadata(path: Path, content: bytes) -> bytes:
    if path.suffix == ".gz":
        return gzip.compress(content, mtime=0)
    if path.suffix == ".bz2":
        return bz2.compress(content)
    if path.suffix == ".xz":
        return lzma.compress(content)
    if path.suffix != ".zst":
        return content
    with tempfile.TemporaryDirectory(prefix="repo-metadata-") as directory:
        source = Path(directory) / "metadata.xml"
        destination = Path(directory) / "metadata.xml.zst"
        source.write_bytes(content)
        command("zstd", "-q", "-f", source, "-o", destination)
        return destination.read_bytes()


def update_repomd_record(
    data: ET.Element, compressed: bytes, uncompressed: bytes
) -> None:
    fields: dict[str, str] = {
        "size": str(len(compressed)),
        "open-size": str(len(uncompressed)),
        "timestamp": str(int(time.time())),
    }
    for field, value in fields.items():
        element = data.find(f"{{*}}{field}")
        if element is not None:
            element.text = value
    for field, payload in (("checksum", compressed), ("open-checksum", uncompressed)):
        element = data.find(f"{{*}}{field}")
        if element is None:
            continue
        algorithm = element.get("type", "sha256")
        try:
            element.text = hashlib.new(algorithm, payload).hexdigest()
        except ValueError as error:
            raise PublishError(
                f"Unsupported repository checksum: {algorithm}"
            ) from error


def retain_repository_packages(repository: Path, retained_names: set[str]) -> None:
    repomd = repository / "repodata/repomd.xml"
    try:
        tree = ET.parse(repomd)
    except (OSError, ET.ParseError) as error:
        raise PublishError(f"Unable to parse {repomd}: {error}") from error
    root = tree.getroot()
    records = {data.get("type"): data for data in root.findall("./{*}data")}
    primary_record = records.get("primary")
    if primary_record is None:
        raise PublishError(f"No primary metadata record in {repomd}")

    retained_package_ids: set[str] = set()
    for metadata_type in ("primary", "filelists", "filelists-ext", "other"):
        data = records.get(metadata_type)
        if data is None:
            continue
        location = data.find("{*}location")
        href = location.get("href") if location is not None else None
        if not href:
            raise PublishError(f"No location for {metadata_type} metadata in {repomd}")
        path = local_metadata_path(repository, href, repomd)
        content = decompress_metadata(path)
        try:
            metadata_root = ET.fromstring(content)
        except ET.ParseError as error:
            raise PublishError(f"Invalid XML in {path}: {error}") from error
        packages = list(metadata_root.findall("{*}package"))
        for package in packages:
            if metadata_type == "primary":
                rpm_location = package.find("{*}location")
                rpm_href = (
                    rpm_location.get("href") if rpm_location is not None else None
                )
                keep = rpm_href is not None and Path(rpm_href).name in retained_names
                if keep:
                    checksum = package.find("{*}checksum")
                    if checksum is not None and checksum.text:
                        retained_package_ids.add(checksum.text)
            else:
                keep = package.get("pkgid") in retained_package_ids
            if not keep:
                metadata_root.remove(package)
        metadata_root.set("packages", str(len(metadata_root.findall("{*}package"))))
        uncompressed = serialize_xml(metadata_root)
        compressed = compress_metadata(path, uncompressed)
        path.write_bytes(compressed)
        update_repomd_record(data, compressed, uncompressed)

    for data in list(root.findall("./{*}data")):
        metadata_type = data.get("type", "")
        if not metadata_type.endswith(("_db", "_zck")):
            continue
        location = data.find("{*}location")
        href = location.get("href") if location is not None else None
        if href:
            local_metadata_path(repository, href, repomd).unlink(missing_ok=True)
        root.remove(data)
    revision = root.find("./{*}revision")
    if revision is not None:
        revision.text = str(time.time_ns())
    repomd.write_bytes(serialize_xml(root))


def repository_source_packages(repository: Path) -> set[SourcePackage]:
    if not (repository / "repodata/repomd.xml").is_file():
        return set()
    repo_id = f"summary-{repository.name}"
    output = command(
        "dnf",
        "-q",
        "--refresh",
        f"--repofrompath={repo_id},{repository}",
        f"--repo={repo_id}",
        "rq",
        "--qf",
        "%{source_name}\\t%{epoch}\\t%{version}\\t%{release}\\n",
        capture_output=True,
    )
    packages: set[SourcePackage] = set()
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) != 4:
            fields = line.split("\\t")
        if len(fields) != 4:
            raise PublishError(
                f"Invalid source package query output for {repository}: {line!r}"
            )
        packages.add(SourcePackage.from_row(tuple(fields), repository))
    return packages


def decompress_metadata(path: Path) -> bytes:
    try:
        if path.suffix == ".gz":
            with gzip.open(path, "rb") as stream:
                return stream.read()
        if path.suffix == ".bz2":
            with bz2.open(path, "rb") as stream:
                return stream.read()
        if path.suffix == ".xz":
            with lzma.open(path, "rb") as stream:
                return stream.read()
        if path.suffix == ".zst":
            return subprocess.run(
                ["zstd", "-qdc", os.fspath(path)],
                check=True,
                stdout=subprocess.PIPE,
                timeout=LOCAL_COMMAND_TIMEOUT,
            ).stdout
        return path.read_bytes()
    except (OSError, EOFError, lzma.LZMAError) as error:
        raise PublishError(f"Unable to read metadata {path}: {error}") from error
