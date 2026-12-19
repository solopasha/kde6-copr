from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .config import (
    LOGGER,
    PACKAGE_KINDS,
    Config,
    PathArgument,
    PublishError,
    repository_profile,
)
from .io import command
from .metadata import decompress_metadata, local_metadata_path
from .models import read_inventory
from .packages import parse_bucket, safe_rpm_name
from .releases import pages_repository_url


def repoclosure(config: Config) -> None:
    arguments: list[PathArgument] = [
        f"--repofrompath=new,repo/{config.logical_repository}/",
        "--check",
        "new",
        "--newest",
    ]
    for dependency_name in config.profile.dependency_repositories:
        dependency = repository_profile(dependency_name)
        repository = f"{dependency.name}-{config.releasever}"
        local_repository = Path("repo") / repository
        if (local_repository / "repodata/repomd.xml").is_file():
            repository_url = f"{local_repository}/"
        else:
            repository_url = pages_repository_url(config, repository)
        arguments.append(f"--repofrompath={dependency.name},{repository_url}")
    for best in (False, True):
        LOGGER.info("Checking repository closure%s", " with --best" if best else "")
        command("dnf", "repoclosure", *arguments, *(("--best",) if best else ()))


def verify_record(record: ET.Element, path: Path) -> bytes:
    raw = path.read_bytes()
    content = decompress_metadata(path)
    for prefix, payload in (("", raw), ("open-", content)):
        size = record.find(f"{{*}}{prefix}size")
        if size is not None and size.text != str(len(payload)):
            raise PublishError(f"Incorrect {prefix}size for {path}")
        checksum = record.find(f"{{*}}{prefix}checksum")
        if checksum is None and prefix:
            continue
        if checksum is None or not checksum.get("type"):
            raise PublishError(f"Missing checksum for {path}")
        try:
            actual = hashlib.new(checksum.attrib["type"], payload).hexdigest()
        except (ValueError, TypeError) as error:
            raise PublishError(f"Unsupported checksum for {path}") from error
        if checksum.text != actual:
            raise PublishError(f"Incorrect {prefix}checksum for {path}")
    return content


def primary_ids(
    config: Config,
    repository: Path,
    packages: list[ET.Element],
    expected: dict[str, str],
) -> set[str]:
    seen = set()
    ids = set()
    for package in packages:
        location = package.find("{*}location")
        if location is None:
            raise PublishError(f"Missing RPM location in {repository}")
        name = location.get("href", "")
        if name not in expected:
            raise PublishError(f"Unexpected RPM in {repository}: {name}")
        if name in seen:
            raise PublishError(f"Duplicate RPM in {repository}: {name}")
        seen.add(name)
        base = location.get("{http://www.w3.org/XML/1998/namespace}base")
        url = f"https://github.com/{config.github_repository}/releases/download/{expected[name]}/"
        if base != url:
            raise PublishError(f"Wrong release URL for {name} in {repository}")
        checksum = package.find("{*}checksum")
        if (
            checksum is None
            or not checksum.text
            or checksum.get("type") != "sha256"
            or not re.fullmatch("[0-9a-f]{64}", checksum.text)
        ):
            raise PublishError(f"Invalid RPM checksum for {name} in {repository}")
        if checksum.text in ids:
            raise PublishError(f"Duplicate package ID for {name} in {repository}")
        ids.add(checksum.text)
        rpm = Path("incoming/rpms") / name
        if rpm.is_file():
            with rpm.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != checksum.text:
                    raise PublishError(f"RPM checksum mismatch for {name}")
    missing = expected.keys() - seen
    if missing:
        raise PublishError(
            f"Missing RPMs in {repository}: {', '.join(sorted(missing))}"
        )
    return ids


def validate_repository(
    config: Config, repository: Path, expected: dict[str, str]
) -> None:
    repomd = repository / "repodata/repomd.xml"
    try:
        index = ET.parse(repomd).getroot()
    except (OSError, ET.ParseError) as error:
        raise PublishError(f"Unable to parse {repomd}: {error}") from error
    records = {}
    for record in index.findall("{*}data"):
        kind = record.get("type")
        if not kind or kind in records:
            raise PublishError(f"Missing or duplicate record type in {repomd}: {kind}")
        records[kind] = record
    if "primary" not in records:
        raise PublishError(f"No primary metadata in {repomd}")
    ids = set()
    for kind in sorted(records, key=lambda key: key != "primary"):
        record = records[kind]
        location = record.find("{*}location")
        if location is None or not location.get("href"):
            raise PublishError(f"Missing {kind} location in {repomd}")
        path = local_metadata_path(repository, location.attrib["href"], repomd)
        content = verify_record(record, path)
        if kind not in {"primary", "filelists", "other", "filelists-ext"}:
            continue
        try:
            root = ET.fromstring(content)
        except ET.ParseError as error:
            raise PublishError(f"Invalid XML in {path}: {error}") from error
        packages = root.findall("{*}package")
        if root.get("packages") != str(len(packages)):
            raise PublishError(f"Incorrect package count in {path}")
        if kind == "primary":
            ids = primary_ids(config, repository, packages, expected)
        elif len(packages) != len(ids) or {p.get("pkgid") for p in packages} != ids:
            raise PublishError(f"Package IDs differ from primary metadata in {path}")


def validate(config: Config) -> None:
    if not config.inventory.is_file():
        raise PublishError(f"Missing inventory: {config.inventory}")
    expected = {kind: {} for kind in PACKAGE_KINDS}
    seen = set()
    for row in read_inventory(config.inventory):
        name, kind, tag = row.filename, row.kind, row.release_tag
        parse_bucket(row, config, config.inventory)
        if safe_rpm_name(name) != name or name in seen:
            raise PublishError(f"Invalid or duplicate inventory RPM: {name}")
        seen.add(name)
        expected[kind][name] = tag
    for kind, entries in expected.items():
        validate_repository(
            config, Path("repo") / config.repository_for_kind(kind), entries
        )
