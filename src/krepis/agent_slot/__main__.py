"""Validate an agent-slot deployment or render its systemd units."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from krepis import host_cli

from .deployment import Deployment, agent_config_refusals
from .render import render

if TYPE_CHECKING:
    from .slot import ObjectStore


def main(argv: list[str] | None = None, *, s3: ObjectStore | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "job-condition":
        from . import job

        return job.condition_main(raw[1:], s3=s3)
    parser = host_cli.arguments("krepis.agent_slot", __doc__)
    args = parser.parse_args(raw)
    deployment = host_cli.deployment(parser, args, Deployment, render)
    if deployment is not None and args.command == "config" and (refusals := agent_config_refusals(args.config,
                                                                                                    deployment)):
        parser.refuse("; ".join(refusals))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
