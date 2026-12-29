"""Render the router host's systemd units to a directory."""
from __future__ import annotations

from pathlib import Path

from krepis.host_units import Units
from krepis.unit_memory import Memory

from .settings import RUNTIME, Deployment

PROXY_UNIT = "litellm-proxy.service"
IDENTITY_UNIT = "litellm-proxy-identity"
IDENTITY_MEMORY = Memory(high="192M", max="256M")
#: Someone waits for every answer, so on a busy host the router goes before the jobs, which have 100 or less.
CPU_WEIGHT = 1000


def _restart_metric(deployment: Deployment) -> str:
    metric = deployment.systemd.restart_metric
    if metric is None:
        return ""
    dimensions = ",".join(f"{k}={v}" for k, v in metric.dimensions.items())
    stated = f" --dimensions {dimensions}" if dimensions else ""
    # `-`: a failed emit must never fail the stop transaction.
    return (
        f"ExecStopPost=-{metric.aws} cloudwatch put-metric-data --namespace {metric.namespace}"
        f" --metric-name {metric.name} --value 1 --unit Count{stated}"
        f" --region {deployment.router.region}\n"
    )


def render(deployment: Deployment, directory: Path) -> None:
    router, unit = deployment.router, deployment.systemd
    command = f"{router.venv}/bin/python -I -m krepis.router_host"
    config = f"--config {unit.config_path}"
    needs = " ".join(("network-online.target", *([router.local_database.unit] if router.local_database else ())))
    # Each start brings a new proof, because a provider takes each one once. `-`: without one the other providers are served.
    identity = f"ExecStartPre=-{command} identity {config}\n" if router.proves_identity else ""
    # No start limit: after an outage of the secret store the router comes back without anyone acting.
    # A crash loop still shows, because the deployer reports a worker that does not stay up.
    # KillMode=mixed: at a stop litellm writes the spend it holds, through its database engine, a child process. systemd
    # ends every process at once by default, the engine too, and then the write fails.
    proxy = f"""[Unit]
Description=LiteLLM model router proxy (port {router.listen.port})
After={needs}
Wants={needs}
StartLimitIntervalSec=0

[Service]
Type=simple
User={router.user}
RuntimeDirectory={Path(RUNTIME).name}
RuntimeDirectoryMode=0700
{identity}ExecStart={command} serve {config}
ExecStartPost={command} ready {config}
Restart=always
RestartSec={unit.restart_s}
TimeoutStartSec={unit.timeout_start_s}
KillMode=mixed
TimeoutStopSec={unit.timeout_stop_s}
CPUWeight={CPU_WEIGHT}
{_restart_metric(deployment)}
[Install]
WantedBy=multi-user.target
"""
    units = Units(deployment.deploy, router.path)
    units.files[PROXY_UNIT] = proxy
    if router.proves_identity:
        # A sign-in lives twice as long as its proof still had, so 20 minutes or more. To renew it litellm needs a new proof.
        units.files[f"{IDENTITY_UNIT}.service"] = "\n".join((
            "[Unit]", "Description=Renew the proof of identity that the router signs in with", "", "[Service]", "Type=oneshot",
            f"User={router.user}", f"ExecStart={command} identity {config}", "TimeoutStartSec=60", "NoNewPrivileges=yes",
            *IDENTITY_MEMORY.settings(), ""))
        units.timer(IDENTITY_UNIT, "Renew the router's proof of identity", "OnActiveSec=1min", "OnUnitInactiveSec=4min")
    units.deployer(unit.deploy_memory)
    units.write(directory)
