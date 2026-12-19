#!/usr/bin/env python3
"""Publish and maintain the project's RPM repositories."""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from collections.abc import Sequence

from publisher import descriptors, pipeline, pruning, registry
from publisher.config import LOGGER, PublishError, require_environment


def publish() -> None:
    descriptors.fetch()
    pipeline.publish()


def promote() -> None:
    registry.promote(registry.digest(require_environment("CANDIDATE_DIGEST")))


def parse_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="enable debug logging",
    )
    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    commands = parser.add_subparsers(required=True)

    def command(name, handler, **defaults):
        subparser = commands.add_parser(name, parents=[common])
        subparser.set_defaults(handler=handler, **defaults)
        return subparser

    command("publish", publish)
    command("delete", pipeline.delete)
    command("restore", registry.restore)
    command("restore-prune", registry.restore, require_latest=True)
    command("save", registry.save)
    command("save-prune", registry.save, prune=True)
    command("promote", promote)
    command("prune-compact", pruning.compact_state)
    plan = command("prune-plan", pruning.plan_pruning)
    plan.add_argument("--retention-days", type=int, default=1)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    options = vars(parse_arguments(argv))
    handler = options.pop("handler")
    logging.basicConfig(
        format="%(levelname)s: %(message)s",
        level=logging.DEBUG if options.pop("verbose", False) else logging.INFO,
    )
    try:
        handler(**options)
    except PublishError as error:
        LOGGER.error("%s", error)
        return 1
    except subprocess.CalledProcessError as error:
        LOGGER.error(
            "Command failed with exit status %d: %s", error.returncode, error.cmd
        )
        return error.returncode or 1
    except subprocess.TimeoutExpired as error:
        LOGGER.error("Command timed out after %s seconds: %s", error.timeout, error.cmd)
        return 1
    except OSError as error:
        LOGGER.error("Operating system error: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
