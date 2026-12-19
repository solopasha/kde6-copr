"""In-memory publication records and the persistent five-column inventory."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .config import PublishError
from .io import read_tsv, write_tsv


@dataclass(frozen=True, order=True, slots=True)
class Manifest:
    package: str
    reference: str
    digest: str


@dataclass(frozen=True, slots=True)
class Package:
    filename: str
    kind: str
    manifest_digest: str


@dataclass(frozen=True, slots=True)
class InventoryEntry:
    filename: str
    kind: str
    bucket: int
    release_tag: str
    manifest_digest: str

    def row(self) -> tuple[str, ...]:
        return (
            self.filename,
            self.kind,
            str(self.bucket),
            self.release_tag,
            self.manifest_digest,
        )


def read_inventory(path: Path) -> list[InventoryEntry]:
    entries = []
    for name, kind, bucket, tag, digest in read_tsv(path, 5):
        if not bucket.isascii() or not bucket.isdecimal() or int(bucket) < 1:
            raise PublishError(f"Invalid bucket in {path}: {bucket!r}")
        entries.append(InventoryEntry(name, kind, int(bucket), tag, digest))
    return entries


def write_inventory(path: Path, entries: Iterable[InventoryEntry]) -> None:
    write_tsv(path, (entry.row() for entry in entries), unique=True)
