"""Publish immutable candidates and reconcile interrupted Pages deployments."""

import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from .config import (
    LOGGER,
    REMOTE_COMMAND_TIMEOUT,
    SAFE_COMPONENT,
    PublishError,
    require_environment,
)
from .io import load_mapping, remote_command, retry_operation, write_text


def image() -> str:
    return f"ghcr.io/{require_environment('GITHUB_REPOSITORY').lower()}/repodata"


def optional_query(*args: str) -> str | None:
    def query() -> str | None:
        result = subprocess.run(
            ["oras", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=REMOTE_COMMAND_TIMEOUT,
        )
        if not result.returncode:
            return result.stdout
        if re.search(
            r"manifest[ _]unknown|name[ _]unknown|\b404\b|: not found\s*$",
            result.stderr,
            re.IGNORECASE,
        ):
            return None
        LOGGER.error("%s", result.stderr.strip())
        result.check_returncode()

    return retry_operation(query, "Query repository state", 3)


def digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("sha256:[0-9a-f]{64}", value):
        raise PublishError(f"Invalid candidate digest {value!r}")
    return value


def resolve(tag: str) -> str | None:
    output = optional_query("manifest", "fetch", "--descriptor", f"{image()}:{tag}")
    if output is None:
        return None
    return digest(load_mapping(output, tag).get("digest"))


def annotations(candidate: str) -> dict[str, str]:
    ref = f"{image()}@{digest(candidate)}"
    raw = remote_command("oras", "manifest", "fetch", ref, capture_output=True)
    data = load_mapping(raw, ref).get("annotations")
    if (
        not isinstance(data, dict)
        or not data.get("publisher.parent")
        or not re.fullmatch(r"[0-9]+", str(data.get("publisher.run")))
        or not SAFE_COMPONENT.fullmatch(str(data.get("publisher.generation", "")))
    ):
        raise PublishError(f"Missing publication identity in {ref}")
    return data


def promote(candidate: str) -> None:
    current = resolve("latest")
    if candidate == current:
        return
    info = annotations(candidate)
    if info["publisher.parent"] != (current or "initial"):
        raise PublishError("Refusing to overwrite newer repository state")
    if (
        not info["publisher.generation"].startswith("prune-")
        and resolve("pending") != candidate
    ):
        raise PublishError("A different publication superseded this candidate")
    remote_command("oras", "tag", f"{image()}@{candidate}", "latest")


def deployed_generation(generation: str) -> str | None:
    owner, project = require_environment("GITHUB_REPOSITORY").split("/")
    url = f"https://{owner}.github.io/{project}/generation.json?candidate={generation}"
    try:
        with urlopen(url, timeout=30) as response:
            marker = load_mapping(response.read().decode(), url)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    if not isinstance(marker.get("generation"), str):
        raise PublishError("Invalid Pages generation marker")
    return marker["generation"]


def reconcile(current: str | None) -> str | None:
    pending = resolve("pending")
    if not pending or pending == current:
        return current
    info = annotations(pending)
    if info["publisher.parent"] != (current or "initial"):
        return current
    generation = info["publisher.generation"]
    live = deployed_generation(generation)
    if live == generation:
        if os.environ.get("DRY_RUN") == "true":
            raise PublishError("Pending Pages recovery requires a non-dry run")
        LOGGER.info("Recovering deployed generation %s", generation)
        promote(pending)
        return pending
    # A cached Pages response must never hide a successful deployment.
    run = info["publisher.run"]
    repo = require_environment("GITHUB_REPOSITORY")
    jobs = load_mapping(
        remote_command(
            "gh", "api", f"repos/{repo}/actions/runs/{run}/jobs", capture_output=True
        ),
        "deployment jobs",
    )
    pages = [job for job in jobs["jobs"] if job["name"] == "pages"]
    if len(pages) != 1 or pages[0]["conclusion"] not in (
        "failure",
        "skipped",
        "cancelled",
    ):
        raise PublishError(
            f"Cannot confirm deployed generation {generation}. Retry after Pages updates."
        )
    return current


def restore(require_latest: bool = False) -> None:
    current = reconcile(resolve("latest"))
    if current:
        remote_command("oras", "pull", f"{image()}@{current}", "-o", ".")
    elif require_latest:
        raise PublishError("Pruning requires committed state")
    else:
        raw = optional_query("repo", "tags", "--format", "json", image())
        tags = load_mapping(raw, image()).get("tags", []) if raw else []
        for tag in sorted(set(tags)):
            if tag.startswith("latest-"):
                remote_command("oras", "pull", f"{image()}:{tag}", "-o", ".")
    for path in (Path("repo"), Path("state")):
        path.mkdir(exist_ok=True)
    with Path(require_environment("GITHUB_ENV")).open("a", encoding="utf-8") as env:
        print(f"PUBLISH_PARENT={current or 'initial'}", file=env)


def save(prune: bool = False) -> None:
    parent = require_environment("PUBLISH_PARENT")
    if parent != "initial":
        digest(parent)
    generation = require_environment(
        "PRUNE_GENERATION" if prune else "PUBLISH_GENERATION"
    )
    if not SAFE_COMPONENT.fullmatch(generation):
        raise PublishError("Unsafe generation")
    if not prune:
        marker = {
            "generation": generation,
            "batch_id": require_environment("BATCH_ID"),
            "commit_sha": require_environment("COMMIT_SHA"),
            "created_at": datetime.now(UTC).isoformat(),
        }
        write_text(Path("repo/generation.json"), json.dumps(marker) + "\n")
    tag = f"candidate-{generation}"
    remote_command(
        "oras",
        "push",
        "--annotation",
        f"publisher.parent={parent}",
        "--annotation",
        f"publisher.generation={generation}",
        "--annotation",
        f"publisher.run={require_environment('GITHUB_RUN_ID')}",
        f"{image()}:{tag}",
        "repo",
        "state",
    )
    candidate = resolve(tag)
    if not candidate:
        raise PublishError(f"Candidate {tag} missing after push")
    if prune:
        promote(candidate)
        return
    remote_command("oras", "tag", f"{image()}@{candidate}", "pending")
    with Path(require_environment("GITHUB_OUTPUT")).open(
        "a", encoding="utf-8"
    ) as output:
        print(f"digest={candidate}", file=output)
