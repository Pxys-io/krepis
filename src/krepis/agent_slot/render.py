"""Render the agent-slot systemd units to a directory."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, TypedDict

from krepis.unit_memory import Memory

from . import job, lead, lead_run, network, wiki

if TYPE_CHECKING:
    from .deployment import Deployment
    from .settings import InputSettings, LiveSettings, StateBackupSettings


OVERRIDES = "systemd-overrides"
DROP_IN = "50-agent-slot.conf"


def timer_kinds(agent: LiveSettings) -> tuple[str, ...]:
    return ("slot", "swap", "health", *(kind for kind, settings in (
        ("wiki", agent.wiki), ("state-backup", agent.state_backup), ("inputs", agent.inputs),
        ("lead-check", agent.leads),
    ) if settings is not None))


def override_dir(agent: str, live: LiveSettings) -> tuple[str, ...]:
    return tuple(f"agent-{kind}@{agent}.timer.d" for kind in timer_kinds(live) if kind not in ("slot", "swap"))


def legacy_scheduled_units(kind: str, agent: str) -> tuple[str, str]:
    """Timer and service names shipped before the per-agent templates."""
    if kind == "lead-check":
        return f"agent-lead-{agent}-check.timer", f"agent-lead-{agent}@check.service"
    base = f"agent-wiki-{agent}" if kind == "wiki" else f"{agent}-{kind}"
    return f"{base}.timer", f"{base}.service"


class RenderRefused(ValueError):
    """A renderer refusal containing only fixed text, never configuration values."""


def duration(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def memory(limits: Memory) -> str:
    return "\n".join(limits.settings())


def state_directory(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    base = PurePosixPath("/var/lib")
    if path == base or not path.is_relative_to(base) or ".." in path.parts:
        raise RenderRefused("systemd state directories must be below /var/lib")
    return path.relative_to(base)


#: The health publisher's own work (heartbeat, S3, metrics); its unit adds the network probe's budget.
HEALTH_PUBLISH_S = 90


class ServiceOptions(TypedDict):
    python: str
    config: str
    path: str
    failure_page: str
    registry: str
    limits: Memory


def service_options(deployment: Deployment) -> ServiceOptions:
    current = Path(deployment.deploy.root) / "current"
    python = f"{current}/venv/bin/python -I"
    return ServiceOptions(python=python, config=f"--config {current}/config/{deployment.deploy.source.config.name}",
                          path="PATH=" + ":".join(deployment.systemd.path),
                          failure_page=f"{python} -m krepis.agent_slot.failure_page",
                          registry=deployment.systemd.failure_registry, limits=deployment.systemd.health_memory)


def render(deployment: Deployment, directory: Path) -> None:
    # The shared host CLI imports RenderRefused without the agent-slot-host extra.
    from nousergon_lib.host_release import BUSY, Deployer

    unit = deployment.systemd
    calendar = f"*-*-* *:{unit.timer_offset_minutes:02d}/{deployment.slot.slot_cadence}:00 UTC"
    release = deployment.deploy  # nousergon_lib.host_deploy reads the same section
    home = f"HOME={release.home}"
    options = service_options(deployment)
    path = options["path"]
    slot_state = state_directory(deployment.slot.state_root)
    # One swap template for every agent: each agent's root is `<one folder>/<agent>` (Deployment checks it).
    swap_state = state_directory(str(PurePosixPath(next(iter(deployment.live.values())).root).parent)) / "%i"
    # Every unit runs the active release's own interpreter and configuration copy.
    python, config = options["python"], options["config"]
    slot = f"{python} -m krepis.agent_slot.slot"
    promote = f"{python} -m krepis.agent_slot.promote"
    # Pages a failed run with the operator's registry text (UNIT_FAILURE_ALERT_REGISTRY).
    failure_page = options["failure_page"]
    allow = "".join(f" --allow-tcp-port {port}" for port in unit.guard_allow_tcp_ports)
    # Loaded before any agent container starts; the agent units bind to it (network.GUARD_UNIT).
    guard_service = f"""[Unit]
Description=Deny agent containers on the Podman bridge the host's own addresses and the instance metadata service
Wants=network-online.target
# A restart of the host firewall can flush every table: reload this one after it.
After=network-online.target nftables.service
PartOf=nftables.service
ReloadPropagatedFrom=nftables.service

[Service]
Type=oneshot
RemainAfterExit=yes
RuntimeDirectory={network.GUARD_DIRECTORY}
ExecStartPre={python} -m krepis.agent_slot.network render --podman {deployment.slot.podman} --output {network.GUARD_FILE}{allow}
ExecStart=nft -f {network.GUARD_FILE}
ExecStartPost={python} -m krepis.agent_slot.network check
ExecReload=nft -f {network.GUARD_FILE}
ExecReload={python} -m krepis.agent_slot.network check
ExecStop=nft delete table inet {network.GUARD_TABLE}
{memory(unit.health_memory)}
StandardOutput=journal
StandardError=journal
"""
    slot_service = f"""[Unit]
OnSuccess=agent-swap@%i.service
Description=Staging slot: agent %i's image at the latest main commit
Wants=network-online.target
After=network-online.target {network.GUARD_UNIT}
BindsTo={network.GUARD_UNIT}

[Service]
Type=oneshot
ExecStart={slot} run --agent %i {config}
Environment={home}
Environment=UNIT_FAILURE_ALERT_REGISTRY={unit.failure_registry}
Environment={path}
StateDirectory={slot_state}
StateDirectoryMode=0700
PrivateTmp=yes
Nice=10
IOSchedulingClass=idle
Delegate=yes
{memory(unit.slot_memory)}
TasksMax=256
TimeoutStartSec=50min
ExecStopPost=-{failure_page} slot {config} --agent %i
StandardOutput=journal
StandardError=journal
"""
    slot_timer = f"""[Unit]
X-RouterWriteWindow=hourly-utc
Description=Staging slot for agent %i, every {deployment.slot.slot_cadence} minutes
X-DeadManStaleness={duration(unit.slot_dead_man_minutes * 60)}

[Timer]
Unit=agent-slot@%i.service
OnCalendar={calendar}
AccuracySec=30s

[Install]
WantedBy=timers.target
"""
    swap_service = f"""[Unit]
Description=Promote agent %i only to its slot-passed image and recover failed health
After=network-online.target agent-slot@%i.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart={promote} run --agent %i {config}
ExecStopPost={promote} recover --agent %i {config}
Environment={home}
Environment={path}
StateDirectory={swap_state}
StateDirectoryMode=0700
{memory(unit.swap_memory)}
TasksMax=256
TimeoutStartSec=35min
TimeoutStopSec=3min
Restart=on-failure
RestartSec=30
RestartPreventExitStatus=2
StandardOutput=journal
StandardError=journal
"""
    swap_timer = f"""[Unit]
Description=Promote agent %i and recover failed health every {deployment.slot.slot_cadence} minutes

[Timer]
Unit=agent-swap@%i.service
OnCalendar={calendar}
AccuracySec=30s

[Install]
WantedBy=timers.target
"""
    deploy_base = f"{release.product}-deploy"
    deploy_service = f"""[Unit]
Description=Reconcile {release.product} with its configuration repository and pinned host release
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={python} -m nousergon_lib.host_deploy {config} deploy
SuccessExitStatus={BUSY}
Environment=HOME=/var/cache/{deploy_base}
Environment={path}
CacheDirectory={deploy_base}
TimeoutStartSec=2h
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelModules=yes
LockPersonality=yes
RestrictRealtime=yes
ReadWritePaths={release.root} {Deployer.units_dir}
{memory(unit.deploy_memory)}
StandardOutput=journal
StandardError=journal
"""
    deploy_timer = f"""[Unit]
Description=Reconcile {release.product} every five minutes

[Timer]
OnBootSec=2min
OnUnitInactiveSec=5min
RandomizedDelaySec=30
Unit={deploy_base}.service

[Install]
WantedBy=timers.target
"""
    units = [
        (network.GUARD_UNIT, guard_service),
        (f"{deploy_base}.service", deploy_service),
        (f"{deploy_base}.timer", deploy_timer),
        ("agent-slot@.service", slot_service),
        ("agent-slot@.timer", slot_timer),
        ("agent-swap@.service", swap_service),
        ("agent-swap@.timer", swap_timer),
    ]
    # host_release accepts only unit files in systemd/. The drop-ins sit alongside it.
    sysusers = directory.parent / "sysusers.d"
    tmpfiles = directory.parent / "tmpfiles.d"
    for folder in (directory, sysusers, tmpfiles):
        folder.mkdir(parents=True, exist_ok=True)
    templates: dict[str, str] = {}
    for name, agent in sorted(deployment.live.items()):
        state = PurePosixPath(agent.state).parent
        if len(state.parts) < 3 or state == PurePosixPath("/var/lib") or ".." in state.parts:
            raise RenderRefused("an agent needs its own state folder")
        account = agent.account
        uid = agent.uid if agent.uid is not None else "-"
        _ = (sysusers / f"agent-{name}.conf").write_text(f"u {account} {uid}\n", encoding="utf-8")
        _ = (tmpfiles / f"agent-{name}.conf").write_text(
            f"d {state} 0700 {account} {account} -\n"
            f"d {agent.root} 0700 root root -\n"
            f"d {deployment.slot.state_root}/{name} 0700 root root -\n", encoding="utf-8")

        for filename, body in agent_units("%i", agent, calendar=calendar,
                                          cadence=deployment.slot.slot_cadence, **options):
            if filename.endswith(".timer"):
                instance = filename.replace("@.", f"@{name}.")
                folder = directory.parent / OVERRIDES / f"{instance}.d"
                folder.mkdir(parents=True, exist_ok=True)
                kind = filename.removeprefix("agent-").removesuffix("@.timer")
                timer, service = legacy_scheduled_units(kind, name)
                # systemd stops the old timer and any firing it left behind before the replacement starts.
                # host_release removes the old enablement links as part of convergence.
                drop_in = body.split("\n[Install]", 1)[0].replace(
                    "[Unit]\n", f"[Unit]\nConflicts={timer} {service}\nAfter={timer} {service}\n", 1)
                _ = (folder / DROP_IN).write_text(drop_in, encoding="utf-8")
                body = "[Timer]\n\n[Install]\nWantedBy=timers.target\n"
            templates[filename] = body
    for name, body in [*units, *templates.items()]:
        _ = (directory / name).write_text(body, encoding="utf-8")

    # host_deploy reads enable again from the staged release after the render command exits.
    if directory.name == "systemd" and directory.parent.name.endswith(".new"):
        deployment.write_staged_enable(directory.parent / "config" / release.source.config.name)


def agent_units(name: str, agent: LiveSettings, *, python: str, config: str, path: str, calendar: str, cadence: int,
                failure_page: str, registry: str, limits: Memory) -> list[tuple[str, str]]:
    """Templates and per-agent timer settings for the configured scheduled operations."""
    health = agent.health_publish
    assert health is not None  # Deployment validates every live agent.
    publish = f"{python} -m krepis.agent_slot.publish_agens_health {config} --agent {name}"
    health_base = "agent-health@"
    health_service_name = f"{health_base}.service"
    health_service = f"""[Unit]
Description=Publish agent {name}'s health
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={publish}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
ExecStopPost=-{failure_page} health {config} --agent {name}
TimeoutStartSec={HEALTH_PUBLISH_S + network.PROBE_BUDGET_S}
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    health_timer = f"""[Unit]
X-RouterWriteWindow=hourly-utc
Description=Republish {health.label} every {cadence} minutes
X-DeadManStaleness={duration(health.stale_after_s)}

[Timer]
OnCalendar={calendar}
AccuracySec=30s
Unit=agent-health@%i.service

[Install]
WantedBy=timers.target
"""
    units = [(health_service_name, health_service), (f"{health_base}.timer", health_timer)]
    if agent.leads is not None:
        units += lead_units(agent.leads.check_minutes, agent=name, python=python, config=config, path=path,
                            failure_page=failure_page, registry=registry, limits=limits)
    if agent.state_backup is not None:
        units += state_backup_units(agent.state_backup, agent=name, python=python, config=config,
                                    failure_page=failure_page, registry=registry, limits=limits)
    if agent.wiki is not None:
        units += wiki_units(agent.wiki.minute, agent=name, python=python, config=config, path=path,
                            failure_page=failure_page, registry=registry, limits=limits)
    if agent.inputs is not None:
        units += input_units(agent.inputs, agent=name, python=python, config=config, failure_page=failure_page,
                             registry=registry, limits=limits)
    return units


def job_service(name: str, job_name: str, live_unit: str, *, python: str, config: str, path: str,
                failure_page: str, registry: str, limits: Memory) -> str:
    return f"""[Unit]
Description=Agent {name}: scheduled job {job_name} in the live container
After={live_unit}

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.job {config} --agent {name} --job {job_name}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
Environment={path}
ExecStopPost=-{failure_page} job {config} --agent {name} --job {job_name}
TimeoutStartSec={job.EXEC_TIMEOUT_S + 2 * 60}
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""


def input_units(inputs: InputSettings, *, agent: str, python: str, config: str, failure_page: str, registry: str,
                limits: Memory) -> list[tuple[str, str]]:
    """Render the inputs copy and its cadence."""
    base = "agent-inputs@"
    service = f"""[Unit]
Description=Copy in the records agent {agent} reads
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.fetch_inputs {config} --agent {agent}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
ExecStopPost=-{failure_page} inputs {config} --agent {agent}
TimeoutStartSec=5min
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    timer = f"""[Unit]
Description=Copy in the records {agent} reads every {inputs.every_minutes} minutes
X-DeadManStaleness={duration(3 * inputs.every_minutes * 60)}

[Timer]
OnCalendar=*:0/{inputs.every_minutes}
Persistent=true
AccuracySec=30s

[Install]
WantedBy=timers.target
"""
    return [(f"{base}.service", service), (f"{base}.timer", timer)]


def lead_units(check_minutes: int, *, agent: str, python: str, config: str, path: str, failure_page: str,
               registry: str, limits: Memory) -> list[tuple[str, str]]:
    service = lead_service(agent, "check", python=python, config=config, path=path,
                           failure_page=failure_page, registry=registry, limits=limits)
    timer = f"""[Unit]
Description=Check agent {agent}'s track leads every {check_minutes} minutes
X-DeadManStaleness={duration(3 * check_minutes * 60)}

[Timer]
OnCalendar=*:0/{check_minutes}
AccuracySec=30s

[Install]
WantedBy=timers.target
"""
    return [("agent-lead-check@.service", service), ("agent-lead-check@.timer", timer)]


def lead_service(agent: str, op: str, *, python: str, config: str, path: str, failure_page: str,
                 registry: str, limits: Memory) -> str:
    return f"""[Unit]
Description=Agent {agent}: track lead {op}
Wants=network-online.target
After=network-online.target {network.GUARD_UNIT}
BindsTo={network.GUARD_UNIT}

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.lead {config} --agent {agent} --op {op}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
Environment={path}
ExecStopPost=-{python} -m krepis.agent_slot.lead {config} --agent {agent} --op {op} --cleanup
ExecStopPost=-{failure_page} lead {config} --agent {agent} --op {op}
TimeoutStartSec={max(lead.RUN_TIMEOUT_S, lead_run.UNIT_LIMIT_S) + 2 * 60}
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""


def wiki_units(minute: int, *, agent: str, python: str, config: str, path: str, failure_page: str,
               registry: str, limits: Memory) -> list[tuple[str, str]]:
    """`agent-wiki@<agent>.service` every hour: reports and its page hourly, consolidation in `wiki.hour_utc`,
    in containers of its own, the deploy key only in the git steps. Its stop hook removes every step's container and credential ramfs after a killed run."""
    base = "agent-wiki@"
    service = f"""[Unit]
Description=Agent {agent}: wiki consolidation
Wants=network-online.target
After=network-online.target {network.GUARD_UNIT}
BindsTo={network.GUARD_UNIT}

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.wiki {config} --agent {agent}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
Environment={path}
ExecStopPost=-{python} -m krepis.agent_slot.wiki {config} --agent {agent} --cleanup
ExecStopPost=-{failure_page} wiki {config} --agent {agent}
TimeoutStartSec={wiki.UNIT_LIMIT_S}
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    timer = f"""[Unit]
Description=Publish agent {agent}'s reports and page hourly and consolidate its wiki notes nightly
X-DeadManStaleness={duration(2 * 24 * 3600)}

[Timer]
OnCalendar=*-*-* *:{minute:02d}:00 UTC
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
"""
    return [(f"{base}.service", service), (f"{base}.timer", timer)]


#: The daily backup's fixed off-peak start, after the overnight batch and before the US day.
STATE_BACKUP_CALENDAR = "*-*-* 04:17:00 UTC"


def state_backup_units(backup: StateBackupSettings, *, agent: str, python: str, config: str, failure_page: str,
                       registry: str, limits: Memory) -> list[tuple[str, str]]:
    """Render the daily state backup and its dead-man threshold."""
    base = "agent-state-backup@"
    service = f"""[Unit]
Description=Back up agent {agent}'s state
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.backup_state {config} --agent {agent}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
ExecStopPost=-{failure_page} state-backup {config} --agent {agent}
PrivateTmp=yes
UMask=0077
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=30min
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    timer = f"""[Unit]
Description=Back up {backup.label} daily
X-DeadManStaleness={duration(backup.stale_after_s)}

[Timer]
OnCalendar={STATE_BACKUP_CALENDAR}
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
"""
    return [(f"{base}.service", service), (f"{base}.timer", timer)]
