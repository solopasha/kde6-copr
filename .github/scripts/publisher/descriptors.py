"""Fetch the complete set of indexed build descriptors for one batch."""

import re
import shutil
import subprocess
import time
from pathlib import Path

from .config import LOGGER, PublishError, require_environment
from .io import load_mapping, remote_command


def fetch() -> None:
    batch = require_environment("BATCH_ID")
    sha = require_environment("COMMIT_SHA").lower()
    repository = require_environment("GITHUB_REPOSITORY").lower()
    image = f"ghcr.io/{repository}/repository-batches"
    subject = f"{image}:batch-{batch}-{sha}"
    manifest = load_mapping(
        remote_command("oras", "manifest", "fetch", subject, capture_output=True),
        subject,
    )
    annotations = manifest.get("annotations")
    if (
        not isinstance(annotations, dict)
        or annotations.get("rpm-orchestrator.batch") != batch
        or str(annotations.get("org.opencontainers.image.revision")).lower() != sha
        or annotations.get("rpm-orchestrator.descriptor-mode") != "indexed-tags"
    ):
        raise PublishError(f"Incorrect batch subject {subject}")
    count = str(annotations.get("rpm-orchestrator.build-count"))
    if not re.fullmatch("[1-9][0-9]*", count):
        raise PublishError("Invalid batch build count")
    root = Path("batch-descriptors")
    if root.exists():
        shutil.rmtree(root)
    builds = set()
    missing = set(range(1, int(count) + 1))
    for attempt in range(7):
        for index in sorted(missing):
            directory = root / str(index)
            if directory.exists():
                shutil.rmtree(directory)
            directory.mkdir(parents=True)
            reference = f"{image}:descriptor-{batch}-{sha}-{index}"
            try:
                remote_command("oras", "pull", reference, "-o", directory, attempts=1)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                continue
            files = list(directory.rglob("*.json"))
            if len(files) != 1:
                continue
            path = files[0]
            data = load_mapping(path.read_text(encoding="utf-8"), str(path))
            build = data.get("build_id")
            if (
                str(data.get("batch_id")) != batch
                or str(data.get("commit_sha")).lower() != sha
                or data.get("batch_index") != index
                or not re.fullmatch("[1-9][0-9]*", str(build))
                or str(build) in builds
            ):
                raise PublishError(f"Invalid or duplicate build descriptor {reference}")
            builds.add(str(build))
            missing.remove(index)
        if not missing:
            return
        LOGGER.warning("Batch %s missing descriptors %s", batch, sorted(missing))
        if attempt < 6:
            time.sleep(2**attempt)
    raise PublishError(f"Incomplete batch {batch}")
