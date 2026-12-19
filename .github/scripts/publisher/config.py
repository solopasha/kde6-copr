from __future__ import annotations

import logging
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TypeAlias, TypeVar

LOGGER = logging.getLogger("publish-repo")
PathArgument: TypeAlias = str | os.PathLike[str]
Row: TypeAlias = tuple[str, ...]
Input = TypeVar("Input")
Output = TypeVar("Output")
PACKAGE_KINDS = ("packages", "debuginfo")
DEBUG_PACKAGE_SUFFIXES = ("-debuginfo", "-debugsource")
MAX_REMOTE_ATTEMPTS = 5
LOCAL_COMMAND_TIMEOUT = 30 * 60
REMOTE_COMMAND_TIMEOUT = 5 * 60


RPM_NAMESPACE = "http://linux.duke.edu/metadata/rpm"
REPOSITORY_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)-(\d+)$")
SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SAFE_GITHUB_REPOSITORY = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+$"
)


class PublishError(RuntimeError):
    """An expected publishing failure with a user-facing message."""


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    max_age: timedelta
    default_versions: int
    source_version_overrides: Mapping[str, int]
    always_keep_newest: bool


@dataclass(frozen=True, slots=True)
class RepositoryProfile:
    name: str
    display_name: str
    source_branch: str
    retention: RetentionPolicy
    dependency_repositories: tuple[str, ...] = ()
    default_excluded_sources: tuple[str, ...] = ()


with (
    Path(__file__).resolve().parents[1].joinpath("publisher.toml").open("rb") as stream
):
    SETTINGS = tomllib.load(stream)

REPOSITORY = SETTINGS["repository"]
SITE = SETTINGS.get("site", {})
PROFILES = SETTINGS.get("profiles", {})
GPG_KEY = REPOSITORY["gpg_key"]
if not re.fullmatch(r"https://\S+", GPG_KEY):
    raise PublishError("Expected an HTTPS signing key URL")


def positive_setting(value: int) -> int:
    if type(value) is not int or value < 1:
        raise PublishError(
            f"Expected a positive integer in publisher.toml, got {value!r}"
        )
    return value


RETENTION = SETTINGS["retention"]
DEFAULT_RETENTION_POLICY = RetentionPolicy(
    max_age=timedelta(days=positive_setting(RETENTION["max_age_days"])),
    default_versions=positive_setting(RETENTION["default_versions"]),
    source_version_overrides=MappingProxyType(
        {
            name: positive_setting(limit)
            for name, limit in RETENTION.get("overrides", {}).items()
        }
    ),
    always_keep_newest=True,
)

REPOSITORY_PROFILES: dict[str, RepositoryProfile] = {}
for name, options in PROFILES.items():
    source = options.get("source_branch", name)
    dependencies = options.get("dependencies", [])
    exclusions = options.get("exclude_sources", [])
    if not SAFE_COMPONENT.fullmatch(name) or not SAFE_COMPONENT.fullmatch(source):
        raise PublishError(f"Invalid profile or source branch: {name}")
    if (
        not isinstance(dependencies, list)
        or not isinstance(exclusions, list)
        or any(dep not in REPOSITORY_PROFILES for dep in dependencies)
    ):
        raise PublishError(
            f"Invalid profile {name}: declare dependencies before their consumers"
        )
    REPOSITORY_PROFILES[name] = RepositoryProfile(
        name,
        options.get("display_name", name.title()),
        source,
        DEFAULT_RETENTION_POLICY,
        tuple(dependencies),
        tuple(exclusions),
    )


def profile_order(name: str) -> tuple[int, str]:
    return (list(PROFILES).index(name) if name in PROFILES else len(PROFILES), name)


def repository_profile(name: str) -> RepositoryProfile:
    if not SAFE_COMPONENT.fullmatch(name):
        raise PublishError(f"Invalid repository profile: {name!r}")
    if PROFILES and name not in REPOSITORY_PROFILES:
        raise PublishError(f"Unknown repository profile: {name}")
    return REPOSITORY_PROFILES.get(name) or RepositoryProfile(
        name=name,
        display_name=name.title(),
        source_branch=name,
        retention=DEFAULT_RETENTION_POLICY,
    )


@dataclass(frozen=True, order=True, slots=True)
class SourcePackage:
    name: str
    epoch: str
    version: str
    release: str

    @classmethod
    def from_row(cls, row: Row, source: Path) -> SourcePackage:
        name, epoch, version, release = row
        if not all(row):
            raise PublishError(f"Empty source package field in {source}: {row!r}")
        if epoch == "(none)":
            epoch = "0"
        if not epoch.isdigit():
            raise PublishError(f"Invalid package epoch in {source}: {epoch!r}")
        return cls(name, epoch, version, release)

    @property
    def evr(self) -> str:
        epoch = "" if self.epoch == "0" else f"{self.epoch}:"
        return f"{epoch}{self.version}-{self.release}"

    @property
    def nvr(self) -> str:
        return f"{self.name}-{self.version}-{self.release}"

    @property
    def nevr(self) -> str:
        return f"{self.name}-{self.evr}"

    def as_row(self) -> Row:
        return self.name, self.epoch, self.version, self.release


@dataclass(frozen=True, slots=True)
class Config:
    branch: str
    releasever: str
    github_repository: str
    repository: str
    repository_owner: str
    max_assets_per_release: int
    max_parallel_transfers: int
    excluded_sources: tuple[str, ...]
    batch_id: str
    commit_sha: str

    @property
    def profile(self) -> RepositoryProfile:
        return repository_profile(self.branch)

    @property
    def inventory(self) -> Path:
        return Path("state") / self.logical_repository / "inventory.tsv"

    @property
    def retired_inventory(self) -> Path:
        return self.inventory.with_name("retired.tsv")

    @property
    def applied_batches(self) -> Path:
        return self.inventory.with_name("applied-batches.tsv")

    @property
    def applied_deletions(self) -> Path:
        return self.inventory.with_name("applied-deletions.tsv")

    @property
    def package_list(self) -> Path:
        return Path("repo") / self.logical_repository / "packages.txt"

    @property
    def logical_repository(self) -> str:
        return f"{self.branch}-{self.releasever}"

    @property
    def debug_repository(self) -> str:
        return f"{self.logical_repository}-debuginfo"

    def repository_for_kind(self, kind: str) -> str:
        if kind == "packages":
            return self.logical_repository
        if kind == "debuginfo":
            return self.debug_repository
        raise PublishError(f"Unknown package kind: {kind!r}")

    @classmethod
    def from_environment(cls, group: tuple[str, str] | None = None) -> Config:
        names = (
            "branch",
            "releasever",
            "GITHUB_REPOSITORY",
            "REPOSITORY",
            "REPOSITORY_OWNER",
            "MAX_ASSETS_PER_RELEASE",
            "MAX_PARALLEL_TRANSFERS",
            "BATCH_ID",
            "COMMIT_SHA",
        )
        values = {
            key: os.environ.get(key, str(positive_setting(REPOSITORY[key.lower()])))
            for key in ("MAX_ASSETS_PER_RELEASE", "MAX_PARALLEL_TRANSFERS")
        }
        if group is not None:
            values["branch"], values["releasever"] = group
        for name in names:
            if name not in values:
                values[name] = require_environment(name)
        maximum = positive_integer(
            "MAX_ASSETS_PER_RELEASE", values["MAX_ASSETS_PER_RELEASE"]
        )
        parallel_transfers = positive_integer(
            "MAX_PARALLEL_TRANSFERS", values["MAX_PARALLEL_TRANSFERS"]
        )
        if not values["releasever"].isdigit():
            raise PublishError("releasever must be numeric")
        if not values["BATCH_ID"].isdigit() or int(values["BATCH_ID"]) < 1:
            raise PublishError("BATCH_ID must be a positive integer")
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", values["COMMIT_SHA"]):
            raise PublishError("COMMIT_SHA must be a Git commit SHA")
        for name in (
            "branch",
            "REPOSITORY",
            "REPOSITORY_OWNER",
        ):
            if not SAFE_COMPONENT.fullmatch(values[name]):
                raise PublishError(f"{name} contains unsafe characters")
        if not SAFE_GITHUB_REPOSITORY.fullmatch(values["GITHUB_REPOSITORY"]):
            raise PublishError("GITHUB_REPOSITORY must have the form owner/repository")
        profile = repository_profile(values["branch"])
        configured_exclusions = os.environ.get("EXCLUDE_SOURCES")
        excluded_sources = tuple(
            pattern
            for pattern in re.split(
                r"[\s,]+",
                configured_exclusions
                if configured_exclusions is not None
                else ",".join(profile.default_excluded_sources),
            )
            if pattern
        )
        for pattern in excluded_sources:
            if (
                "/" in pattern
                or "\\" in pattern
                or any(character in pattern for character in "\x00\n\r\t")
            ):
                raise PublishError(f"Invalid excluded source pattern: {pattern!r}")
        return cls(
            branch=values["branch"],
            releasever=values["releasever"],
            github_repository=values["GITHUB_REPOSITORY"],
            repository=values["REPOSITORY"],
            repository_owner=values["REPOSITORY_OWNER"],
            max_assets_per_release=maximum,
            max_parallel_transfers=parallel_transfers,
            excluded_sources=excluded_sources,
            batch_id=values["BATCH_ID"],
            commit_sha=values["COMMIT_SHA"].lower(),
        )


def require_environment(name: str) -> str:
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise PublishError(f"{name} is required")
    return value


def positive_integer(name: str, value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise PublishError(f"{name} must be an integer") from error
    if parsed < 1:
        raise PublishError(f"{name} must be greater than zero")
    return parsed
