from __future__ import annotations

import csv
import json
import os
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import (
    LOCAL_COMMAND_TIMEOUT,
    LOGGER,
    MAX_REMOTE_ATTEMPTS,
    REMOTE_COMMAND_TIMEOUT,
    RPM_NAMESPACE,
    Input,
    Output,
    PathArgument,
    PublishError,
    Row,
)


def command(
    *arguments: PathArgument,
    capture_output: bool = False,
    timeout: int = LOCAL_COMMAND_TIMEOUT,
) -> str:
    args = [os.fspath(argument) for argument in arguments]
    LOGGER.debug("Running command: %s", " ".join(args))
    result = subprocess.run(
        args,
        check=True,
        encoding="utf-8",
        stdout=subprocess.PIPE if capture_output else None,
        timeout=timeout,
    )
    return result.stdout if capture_output else ""


def retry_operation(
    operation: Callable[[], Output],
    description: str,
    attempts: int = MAX_REMOTE_ATTEMPTS,
) -> Output:
    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == attempts:
                raise
            delay = 2 ** (attempt - 1)
            LOGGER.warning(
                "%s failed (attempt %d/%d); retrying in %d seconds",
                description,
                attempt,
                attempts,
                delay,
            )
            time.sleep(delay)
    raise AssertionError("retry loop exited unexpectedly")


def remote_command(
    *arguments: PathArgument,
    capture_output: bool = False,
    attempts: int = MAX_REMOTE_ATTEMPTS,
) -> str:
    return retry_operation(
        lambda: command(
            *arguments,
            capture_output=capture_output,
            timeout=REMOTE_COMMAND_TIMEOUT,
        ),
        f"Remote command {' '.join(os.fspath(argument) for argument in arguments[:4])}",
        attempts,
    )


def parallel_map(
    function: Callable[[Input], Output],
    items: Iterable[Input],
    max_workers: int,
) -> list[Output]:
    with ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="package-transfer"
    ) as executor:
        return list(executor.map(function, items))


def load_mapping(output: str, description: str) -> dict[str, object]:
    try:
        value = json.loads(output)
    except json.JSONDecodeError as error:
        raise PublishError(
            f"Invalid JSON returned for {description}: {error}"
        ) from error
    if not isinstance(value, dict):
        raise PublishError(f"Expected a JSON object for {description}")
    return value


def read_tsv(path: Path, columns: int) -> list[Row]:
    if not path.exists():
        return []
    rows: list[Row] = []
    with path.open(encoding="utf-8", newline="") as stream:
        for line_number, row in enumerate(csv.reader(stream, dialect="excel-tab"), 1):
            if not row or row == [""]:
                continue
            if len(row) != columns:
                raise PublishError(
                    f"{path}:{line_number}: expected {columns} fields, found {len(row)}"
                )
            if any(
                any(character in field for character in "\x00\n\r") for field in row
            ):
                raise PublishError(f"{path}:{line_number}: invalid control character")
            rows.append(tuple(row))
    return rows


def write_tsv(
    path: Path, rows: Iterable[Sequence[str]], *, unique: bool = False
) -> None:
    if unique:
        rows = sorted({tuple(row) for row in rows})
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, dialect="excel-tab", lineterminator="\n")
        writer.writerows(rows)


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def serialize_xml(root: ET.Element) -> bytes:
    if root.tag.startswith("{"):
        namespace = root.tag[1:].partition("}")[0]
        ET.register_namespace("", namespace)
    ET.register_namespace("rpm", RPM_NAMESPACE)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
