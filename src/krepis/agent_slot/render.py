"""Render the agent-slot systemd units to a directory."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from krepis.unit_memory import Memory

from . import lead, lead_run, network, wiki

if TYPE_CHECKING:
    from .deployment import Deployment
    from .settings import InputSettings, LiveSettings, StateBackupSettings


def template_bases(live: Mapping[str, LiveSettings]) -> dict[str, dict[str, str]]:
    """Each agent's template base (`agent-<kind>@` or `agent-<kind>-<agent>@`) for every optional kind.

    Agents that share the same cadence or threshold share one template; an agent with its own setting gets a
    template of its own, so no agent inherits another's schedule or dead-man limit."""
    def health(agent: LiveSettings) -> int | None:
        return agent.health_publish.stale_after_s if agent.health_publish is not None else None

    def inputs(agent: LiveSettings) -> int | None:
        return agent.inputs.every_minutes if agent.inputs is not None else None

    def state_backup(agent: LiveSettings) -> int | None:
        return agent.state_backup.stale_after_s if agent.state_backup is not None else None

    def wiki(agent: LiveSettings) -> int | None:
        return agent.wiki.minute if agent.wiki is not None else None

    def lead_check(agent: LiveSettings) -> int | None:
        return agent.leads.check_minutes if agent.leads is not None else None

    kinds: dict[str, Callable[[LiveSettings], int | None]] = {
        "health": health,
        "inputs": inputs,
        "state-backup": state_backup,
        "wiki": wiki,
        "lead-check": lead_check,
    }
    bases: dict[str, dict[str, str]] = {kind: {} for kind in kinds}
    for kind, key in kinds.items():
        keyed = {name: value for name, agent in live.items() if (value := key(agent)) is not None}
        if not keyed:
            continue
        shared = len(set(keyed.values())) == 1
        for name in keyed:
            bases[kind][name] = f"agent-{kind}@" if shared else f"agent-{kind}-{name}@"
    return bases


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


def render(deployment: Deployment, directory: Path) -> None:
    # The shared host CLI imports RenderRefused without the agent-slot-host extra.
    from nousergon_lib.host_release import BUSY, Deployer

    unit = deployment.systemd
    calendar = f"*-*-* *:{unit.timer_offset_minutes:02d}/{deployment.slot.slot_cadence}:00 UTC"
    release = deployment.deploy  # nousergon_lib.host_deploy reads the same section
    home = f"HOME={release.home}"
    path = "PATH=" + ":".join(unit.path)
    slot_state = state_directory(deployment.slot.state_root)
    # One swap template for every agent: each agent's root is `<one folder>/<agent>` (Deployment checks it).
    swap_state = state_directory(str(PurePosixPath(next(iter(deployment.live.values())).root).parent)) / "%i"
    # Every unit runs the active release's own interpreter and configuration copy.
    current = PurePosixPath(release.root) / "current"
    interpreter = current / "venv/bin/python"
    config_file = current / "config" / release.source.config.name
    python = f"{interpreter} -I"
    config = f"--config {config_file}"
    slot = f"{python} -m krepis.agent_slot.slot"
    promote = f"{python} -m krepis.agent_slot.promote"
    # Pages a failed run with the operator's registry text (UNIT_FAILURE_ALERT_REGISTRY).
    failure_page = f"{python} -m krepis.agent_slot.failure_page"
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
ExecStart={python} -m nousergon_lib.host_deploy --config {config_file} deploy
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
    bases = template_bases(deployment.live)
    # host_release accepts only unit files in systemd/. The drop-ins sit alongside it.
    sysusers = directory.parent / "sysusers.d"
    tmpfiles = directory.parent / "tmpfiles.d"
    for folder in (directory, sysusers, tmpfiles):
        folder.mkdir(parents=True, exist_ok=True)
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

        units += agent_units(name, agent, python=python, config=config, path=path, calendar=calendar,
                             cadence=deployment.slot.slot_cadence, failure_page=failure_page,
                             registry=unit.failure_registry, limits=unit.health_memory,
                             bases={kind: values[name] for kind, values in bases.items() if name in values})
    for name, body in units:
        _ = (directory / name).write_text(body, encoding="utf-8")

    # host_deploy reads enable again from the staged release after the render command exits.
    if directory.name == "systemd" and directory.parent.name.endswith(".new"):
        deployment.write_staged_enable(directory.parent / "config" / release.source.config.name)


def agent_units(name: str, agent: LiveSettings, *, python: str, config: str, path: str, calendar: str, cadence: int,
                failure_page: str, registry: str, limits: Memory,
                bases: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """One live agent's own units: its health publisher and timer and, when set, its track leads, daily state
    backup, wiki and inputs. Every template instance is `agent-<kind>@<agent>`; the slot, swap, guard and deploy
    units are shared by every agent."""
    health = agent.health_publish
    assert health is not None  # Deployment validates every live agent.
    chosen = bases or {}
    base = chosen.get("health", "agent-health@")
    publish = f"{python} -m krepis.agent_slot.publish_agens_health {config} --agent %i"
    health_service_name = f"{base}.service"
    health_service = f"""[Unit]
Description=Publish agent %i health
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={publish}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
ExecStopPost=-{failure_page} health {config} --agent %i
TimeoutStartSec={HEALTH_PUBLISH_S + network.PROBE_BUDGET_S}
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    health_timer = f"""[Unit]
X-RouterWriteWindow=hourly-utc
Description=Republish agent %i health every {cadence} minutes
X-DeadManStaleness={duration(health.stale_after_s)}

[Timer]
OnCalendar={calendar}
AccuracySec=30s
Unit={base}%i.service

[Install]
WantedBy=timers.target
"""
    units = [(health_service_name, health_service), (f"{base}.timer", health_timer)]
    if agent.leads is not None:
        units += lead_units(agent.leads.check_minutes, agent=name, python=python, config=config, path=path,
                            failure_page=failure_page, registry=registry, limits=limits,
                            base=chosen.get("lead-check", "agent-lead-check@"))
    if agent.state_backup is not None:
        units += state_backup_units(agent.state_backup, agent=name, python=python, config=config,
                                    failure_page=failure_page, registry=registry, limits=limits,
                                    base=chosen.get("state-backup", "agent-state-backup@"))
    if agent.wiki is not None:
        units += wiki_units(agent.wiki.minute, agent=name, python=python, config=config, path=path,
                            failure_page=failure_page, registry=registry, limits=limits,
                            base=chosen.get("wiki", "agent-wiki@"))
    if agent.inputs is not None:
        units += input_units(agent.inputs, agent=name, python=python, config=config, failure_page=failure_page,
                             registry=registry, limits=limits,
                             base=chosen.get("inputs", "agent-inputs@"))
    return units


def input_units(inputs: InputSettings, *, agent: str, python: str, config: str, failure_page: str, registry: str,
                limits: Memory, base: str = "agent-inputs@") -> list[tuple[str, str]]:
    """`agent-inputs@<agent>` service and timer (`fetch_inputs`): the records the agent reads, copied in by the host."""
    service = f"""[Unit]
Description=Copy in the records agent %i reads
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.fetch_inputs {config} --agent %i
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
ExecStopPost=-{failure_page} inputs {config} --agent %i
TimeoutStartSec=5min
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    timer = f"""[Unit]
Description=Copy in the records agent %i reads every {inputs.every_minutes} minutes
X-DeadManStaleness={duration(3 * inputs.every_minutes * 60)}

[Timer]
OnCalendar=*:0/{inputs.every_minutes}
Persistent=true
AccuracySec=30s
Unit={base}%i.service

[Install]
WantedBy=timers.target
"""
    return [(f"{base}.service", service), (f"{base}.timer", timer)]


def lead_units(check_minutes: int, *, agent: str, python: str, config: str, path: str, failure_page: str,
               registry: str, limits: Memory, base: str = "agent-lead-check@") -> list[tuple[str, str]]:
    """`agent-lead-check@<agent>` on its timer: it runs `agens lead --op check` in its own container with the
    lead's credentials (`krepis.agent_slot.lead`), and pages through `failure_page` on failure. Its stop hook
    removes the instance's credential ramfs, so a killed run leaves none behind."""
    service = f"""[Unit]
Description=Agent %i: track lead check
Wants=network-online.target
After=network-online.target {network.GUARD_UNIT}
BindsTo={network.GUARD_UNIT}

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.lead {config} --agent %i --op check
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
Environment={path}
ExecStopPost=-{python} -m krepis.agent_slot.lead {config} --agent %i --op check --cleanup
ExecStopPost=-{failure_page} lead {config} --agent %i --op check
TimeoutStartSec={max(lead.RUN_TIMEOUT_S, lead_run.UNIT_LIMIT_S) + 2 * 60}
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    timer = f"""[Unit]
Description=Check agent %i's track leads every {check_minutes} minutes
X-DeadManStaleness={duration(3 * check_minutes * 60)}

[Timer]
OnCalendar=*:0/{check_minutes}
AccuracySec=30s
Unit={base}%i.service

[Install]
WantedBy=timers.target
"""
    return [(f"{base}.service", service), (f"{base}.timer", timer)]


def wiki_units(minute: int, *, agent: str, python: str, config: str, path: str, failure_page: str,
               registry: str, limits: Memory, base: str = "agent-wiki@") -> list[tuple[str, str]]:
    """`agent-wiki@<agent>` every hour (`krepis.agent_slot.wiki`): reports and its page hourly, consolidation in `wiki.hour_utc`,
    in containers of its own, the deploy key only in the git steps. Its stop hook removes every step's container and credential ramfs after a killed run."""
    service = f"""[Unit]
Description=Agent %i: wiki consolidation
Wants=network-online.target
After=network-online.target {network.GUARD_UNIT}
BindsTo={network.GUARD_UNIT}

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.wiki {config} --agent %i
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
Environment={path}
ExecStopPost=-{python} -m krepis.agent_slot.wiki {config} --agent %i --cleanup
ExecStopPost=-{failure_page} wiki {config} --agent %i
TimeoutStartSec={wiki.UNIT_LIMIT_S}
{memory(limits)}
StandardOutput=journal
StandardError=journal
"""
    timer = f"""[Unit]
Description=Publish agent %i's reports and page hourly and consolidate its wiki notes nightly
X-DeadManStaleness={duration(2 * 24 * 3600)}

[Timer]
OnCalendar=*-*-* *:{minute:02d}:00 UTC
Persistent=true
AccuracySec=1min
Unit={base}%i.service

[Install]
WantedBy=timers.target
"""
    return [(f"{base}.service", service), (f"{base}.timer", timer)]


#: The daily backup's fixed off-peak start, after the overnight batch and before the US day.
STATE_BACKUP_CALENDAR = "*-*-* 04:17:00 UTC"


def state_backup_units(backup: StateBackupSettings, *, agent: str, python: str, config: str, failure_page: str,
                       registry: str, limits: Memory, base: str = "agent-state-backup@") -> list[tuple[str, str]]:
    """`agent-state-backup@<agent>` service and its daily timer (`backup_state`)."""
    service = f"""[Unit]
Description=Back up agent %i state database daily
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart={python} -m krepis.agent_slot.backup_state {config} --agent %i
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
ExecStopPost=-{failure_page} state-backup {config} --agent %i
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
Description=Back up agent %i state database daily
X-DeadManStaleness={duration(backup.stale_after_s)}

[Timer]
OnCalendar={STATE_BACKUP_CALENDAR}
Persistent=true
AccuracySec=1min
Unit={base}%i.service

[Install]
WantedBy=timers.target
"""
    return [(f"{base}.service", service), (f"{base}.timer", timer)]
