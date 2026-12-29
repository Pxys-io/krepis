"""Prepare systemd instance drop-ins before host_release enables the new timers."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from nousergon_lib.host_release import Deployer

from . import lead, lead_run
from .context import AGENT
from .live import atomic_text
from .render import DROP_IN, OVERRIDES, lead_service, override_dir, service_options
from .settings import Settings
from .slot import Runner, run_command


def install(config: Path, units: Path) -> None:
    settings, agents = Settings.load(config)
    source = config.parent.parent / OVERRIDES
    current = Path(settings.deploy_root) / "current" / OVERRIDES
    links: dict[Path, Path] = {}
    for agent, live in sorted(agents.items()):
        for name in override_dir(agent, live):
            if not (source / name / DROP_IN).is_file():
                raise ValueError("missing timer drop-in")
            link = units / name / DROP_IN
            # Relative links are not host_release's enablement links. They follow `current` on rollback too.
            target = Path(os.path.relpath(current / name / DROP_IN, link.parent))
            if link.parent.is_symlink() or (os.path.lexists(link) and (
                    not link.is_symlink() or link.readlink() != target)):
                raise ValueError("timer drop-in belongs to another owner")
            if not link.is_symlink():
                links[link] = target
    created: list[Path] = []
    folders: list[Path] = []
    try:
        for link, target in links.items():
            if not link.parent.exists():
                link.parent.mkdir()
                folders.append(link.parent)
            link.symlink_to(target)
            created.append(link)
    except OSError:
        for link in reversed(created):
            link.unlink()
        for folder in reversed(folders):
            folder.rmdir()
        raise


def start_lead(config: Path, agent: str, op: str, *, units: Path = Path("/run/systemd/system"),
               run: Runner = run_command) -> bool:
    """An operation with a runtime id needs its own instance file, not a template per agent."""
    from .deployment import Deployment

    if not AGENT.fullmatch(agent) or not lead.OP.fullmatch(op) or op == "check":
        raise ValueError("a lead run or fire is required")
    config = config.resolve(strict=True)
    deployment = Deployment.load(config, staged=True)
    if agent not in deployment.live or deployment.live[agent].leads is None:
        raise ValueError("a live agent with leads is required")
    name = lead_run.unit(agent, op.removeprefix("run-")) if lead.is_run(op) else f"agent-lead-{op}@{agent}.service"
    path = units / name
    body = lead_service(agent, op, **service_options(deployment))
    atomic_text(path, body + f"ExecStopPost=-/usr/bin/rm -f {path}\n")
    return all(run(argv, timeout=60).returncode == 0 for argv in (
        ["systemctl", "daemon-reload"], ["systemctl", "start", "--no-block", name],
    ))


def main() -> int:
    config, *preflight = sys.argv[1:]
    if preflight:
        # host_deploy has already expanded the original check's release and config paths.
        result = run_command(preflight, timeout=600)
        if result.returncode:
            return result.returncode
    try:
        install(Path(config), Deployer.units_dir)
    except (OSError, ValueError) as error:
        print(f"timer drop-ins: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
