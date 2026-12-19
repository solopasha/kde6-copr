"""Plan and compact retired assets for the scheduled pruning workflow."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import REPOSITORY_NAME, PublishError, Row
from .io import read_tsv, write_tsv


def parse_timestamp(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as error:
        raise PublishError(f"Invalid retirement timestamp: {value!r}") from error
    if timestamp.tzinfo is None:
        raise PublishError(f"Retirement timestamp lacks timezone: {value!r}")
    return timestamp.astimezone(UTC)


def timestamp_text(timestamp: datetime) -> str:
    return timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")


def repository_state_directories(state_root: Path) -> list[Path]:
    return sorted(
        inventory.parent
        for inventory in state_root.rglob("inventory.tsv")
        if "pruning" not in inventory.relative_to(state_root).parts
    )


def current_state(state_root: Path) -> tuple[set[Row], set[tuple[str, str]]]:
    retired: set[Row] = set()
    active_assets: set[tuple[str, str]] = set()
    for directory in repository_state_directories(state_root):
        retired.update(read_tsv(directory / "retired.tsv", 5))
        active_assets.update(
            (row[0], row[3]) for row in read_tsv(directory / "inventory.tsv", 5)
        )
    return retired, active_assets


def plan(
    state_root: Path,
    assets_path: Path,
    retention_days: int,
    now: datetime,
) -> int:
    if retention_days < 0:
        raise PublishError("Retention days cannot be negative")
    ledger_path = state_root / "pruning/retired-assets.tsv"
    recorded: dict[Row, str] = {}
    for row in read_tsv(ledger_path, 6):
        asset = row[:5]
        parse_timestamp(row[5])
        recorded[asset] = row[5]

    retired, active_assets = current_state(state_root)
    now_text = timestamp_text(now)
    ledger = [(*row, recorded.get(row, now_text)) for row in retired]
    write_tsv(ledger_path, ledger, unique=True)

    cutoff = now.astimezone(UTC) - timedelta(days=retention_days)
    eligible = {
        (row[0], row[3])
        for row in retired
        if (row[0], row[3]) not in active_assets
        and parse_timestamp(recorded.get(row, now_text)) <= cutoff
    }
    write_tsv(assets_path, eligible, unique=True)
    return len(eligible)


def compact(state_root: Path, assets_path: Path) -> int:
    deleted_assets = set(read_tsv(assets_path, 2))
    removed = 0
    for directory in repository_state_directories(state_root):
        retired_path = directory / "retired.tsv"
        retired = read_tsv(retired_path, 5)
        retained = [row for row in retired if (row[0], row[3]) not in deleted_assets]
        removed += len(retired) - len(retained)
        write_tsv(retired_path, retained, unique=True)
        if directory.parent == state_root and not retained:
            clean_legacy_state(directory)

    ledger_path = state_root / "pruning/retired-assets.tsv"
    ledger = read_tsv(ledger_path, 6)
    write_tsv(
        ledger_path,
        (row for row in ledger if (row[0], row[3]) not in deleted_assets),
    )
    return removed


def clean_legacy_state(directory: Path) -> None:
    marker = directory / ".legacy-retired"
    if (
        not marker.is_file()
        or REPOSITORY_NAME.fullmatch(directory.name.removesuffix("-debuginfo"))
        or read_tsv(directory / "inventory.tsv", 5)
        or read_tsv(directory / "retired.tsv", 5)
    ):
        return
    known = {
        "inventory.tsv",
        "retired.tsv",
        "applied-batches.tsv",
        "applied-deletions.tsv",
        marker.name,
    }
    files = list(directory.iterdir())
    if all(path.is_file() and path.name in known for path in files):
        for path in files:
            path.unlink()
        directory.rmdir()


def state_root() -> Path:
    state = Path("state")
    if not state.is_dir():
        raise PublishError("Repository state missing")
    return state


def plan_pruning(retention_days: int) -> None:
    configured = os.environ.get("PRUNE_NOW")
    now = parse_timestamp(configured) if configured else datetime.now(UTC)
    count = plan(state_root(), Path("prune-assets.tsv"), retention_days, now)
    print(f"Planned {count} retired release assets for deletion")


def compact_state() -> None:
    count = compact(state_root(), Path("prune-assets.tsv"))
    print(f"Removed {count} retired inventory records")
