"""Deployment checks for the public agent-slot CLI and metrics contract."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

# The deployment file's deploy section is nousergon_lib.host_deploy's (agent-slot-host extra).
pytest.importorskip("nousergon_lib.host_deploy")

from krepis.agent_slot.__main__ import main
from krepis.agent_slot.deployment import Deployment
from krepis.agent_slot.metrics import HEALTH_COLUMNS, write_health_record
from krepis.agent_slot.render import DROP_IN, OVERRIDES, render
from krepis.agent_slot.settings import LiveSettings, Runtime, Settings
from tests import test_agent_slot

deployment = test_agent_slot.deployment
settings = test_agent_slot.settings

UNITS = Path(__file__).with_name("fixtures") / "agent_slot_units"


@pytest.mark.parametrize(("keys", "value", "message"), [
    (("deploy", "root"), "/srv/ex ample", "deploy.root"),
    (("deploy", "home"), "/srv/50%h", "deploy.home"),
    (("deploy", "product"), "a b", "deploy.product"),
    (("live", "assistant", "health_publish", "label"), 'Gen 100%q "x"', "health_publish.label"),
])
def test_config_check_refuses_a_unit_value_with_a_space_percent_or_quote(
    tmp_path: Path, settings: Settings, deployment: LiveSettings, capsys: pytest.CaptureFixture[str],
    keys: tuple[str, ...], value: str, message: str,
) -> None:
    document = test_agent_slot.config_document(settings, deployment)
    section = document
    for key in keys[:-1]:
        section = section[key]
    section[keys[-1]] = value
    config = tmp_path / "agent.yaml"
    config.write_text(yaml.safe_dump(document))
    with pytest.raises(SystemExit) as error:
        main(["config", "check", "--config", str(config)])
    assert error.value.code == 2
    err = capsys.readouterr().err
    assert message in err
    assert value not in err


def test_render_keeps_the_committed_systemd_directives(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    document = test_agent_slot.config_document(settings, deployment)
    document["slot"]["state_root"] = "/var/lib/example-slot"
    document["live"][test_agent_slot.AGENT]["root"] = "/var/lib/example-agent/assistant"
    config = tmp_path / "agent.yaml"
    config.write_text(yaml.safe_dump(document))
    output = tmp_path / "units"
    assert main(["deploy", "--render", str(output), "--config", str(config)]) == 0
    assert {path.name: path.read_bytes() for path in output.iterdir()} == {
        path.name: path.read_bytes() for path in UNITS.iterdir()
    }


def test_render_derives_two_agents_timers_accounts_and_state_folders(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    from nousergon_lib import host_deploy, host_release

    document = test_agent_slot.config_document(settings, deployment)
    document["slot"]["state_root"] = "/var/lib/example-slot"
    document["deploy"]["enable"] = ["assistant-deploy.timer"]
    for name in ("assistant", "second"):
        block = test_agent_slot.config_document(settings, deployment, agent=name)["live"][name]
        block.update(account=f"svc-{name}", root=f"/var/lib/swap/{name}", state=f"/var/lib/{name}/state.db",
                     wiki={"remote": "git@github.com:example/wiki.git", "key_repo": f"/srv/{name}",
                           "key": "/wiki", "known_hosts": ["github.com ssh-ed25519 AAAA"]},
                     state_backup={"bucket": "example-backups", "key_prefix": "db", "check_id": "backup",
                                   "label": "Daily backup", "stale_after_s": 129600},
                     inputs={"bucket": "example-inputs", "files": {"record": "record"},
                             "check_id": "inputs", "label": "Inputs"})
        document["live"][name] = block
    document["live"]["assistant"].update(uid=987, leads={"secrets": {}})
    document["live"]["second"]["inputs"]["every_minutes"] = 5
    document["live"]["second"]["health_publish"]["stale_after_s"] = 600
    staged = tmp_path / "release.new"
    config = staged / "config/agent.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(yaml.safe_dump(document))
    output = staged / "systemd"
    assert main(["deploy", "--render", str(output), "--config", str(config)]) == 0
    deploy = host_deploy.load(config)
    assert sorted(deploy.enable) == sorted([
        "assistant-deploy.timer",
        "agent-slot@assistant.timer", "agent-swap@assistant.timer", "agent-wiki@assistant.timer",
        "agent-state-backup@assistant.timer", "agent-inputs@assistant.timer", "agent-health@assistant.timer",
        "agent-lead-check@assistant.timer",
        "agent-slot@second.timer", "agent-swap@second.timer", "agent-wiki@second.timer",
        "agent-state-backup@second.timer", "agent-inputs@second.timer", "agent-health@second.timer",
    ])
    host_release.Units(deploy.workers, deploy.enable).check(output)
    shared = {"agent-netguard.service", "assistant-deploy.timer", "assistant-deploy.service"}
    assert {path.name for path in output.iterdir()} - shared == {
        f"agent-{kind}@.{suffix}"
        for kind in ("slot", "swap", "health", "wiki", "inputs", "state-backup", "lead-check")
        for suffix in ("timer", "service")
    }
    for name, minutes, stale in (("assistant", 15, "20m"), ("second", 5, "10m")):
        overrides = staged / OVERRIDES
        assert f"OnCalendar=*:0/{minutes}\n" in (overrides / f"agent-inputs@{name}.timer.d" / DROP_IN).read_text()
        assert f"X-DeadManStaleness={stale}\n" in (overrides / f"agent-health@{name}.timer.d" / DROP_IN).read_text()
    assert not (overrides / "agent-lead-check@second.timer.d").exists()
    assert {p.name: p.read_text() for p in (staged / "sysusers.d").iterdir()} == {
        "agent-assistant.conf": "u svc-assistant 987\n",
        "agent-second.conf": "u svc-second -\n",
    }
    assert {p.name: p.read_text() for p in (staged / "tmpfiles.d").iterdir()} == {
        "agent-assistant.conf": "d /var/lib/assistant 0700 svc-assistant svc-assistant -\n"
                                "d /var/lib/swap/assistant 0700 root root -\n"
                                "d /var/lib/example-slot/assistant 0700 root root -\n",
        "agent-second.conf": "d /var/lib/second 0700 svc-second svc-second -\n"
                             "d /var/lib/swap/second 0700 root root -\n"
                             "d /var/lib/example-slot/second 0700 root root -\n",
    }


def test_runtime_lead_units_render_with_the_agent_as_the_instance(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    import subprocess

    from krepis.agent_slot.unit_install import start_lead

    doc = test_agent_slot.config_document(settings, deployment)
    doc["live"]["assistant"].update(root="/var/lib/example-agent/assistant", leads={"secrets": {}})
    config = tmp_path / "agent.yaml"
    config.write_text(yaml.safe_dump(doc))
    units = tmp_path / "run"
    calls: list[list[str]] = []

    def run(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    for op in ("fire-42", "run-0123456789abcdef"):
        name = f"agent-lead-{op}@assistant.service"
        assert start_lead(config, "assistant", op, units=units, run=run)
        assert calls[-2:] == [["systemctl", "daemon-reload"], ["systemctl", "start", "--no-block", name]]
        text = (units / name).read_text()
        assert f"--agent assistant --op {op}\n" in text
        assert f"--agent assistant --op {op} --cleanup\n" in text
        assert "MemoryHigh=96M\n" in text and "MemoryMax=128M\n" in text


def test_host_convergence_retires_legacy_scheduled_units(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    from nousergon_lib import host_deploy, host_release

    from krepis.agent_slot.unit_install import install

    doc = test_agent_slot.config_document(settings, deployment)
    doc["live"]["assistant"]["root"] = "/var/lib/example-agent/assistant"
    root = tmp_path / "deploy"
    doc["deploy"]["root"] = str(root)
    old = root / "releases" / "legacy"
    staged = root / "releases" / "next.new"
    new = staged.with_suffix("")
    for release in (old, staged):
        (release / "config").mkdir(parents=True)
    config = staged / "config/agent.yaml"
    config.write_text(yaml.safe_dump(doc))
    render(Deployment.load(config), staged / "systemd")
    staged.rename(new)
    config = new / "config/agent.yaml"

    legacy = "assistant-health.timer"
    host_units = tmp_path / "systemd"
    wants = host_units / "timers.target.wants"
    wants.mkdir(parents=True)
    current = root / "current"
    current.symlink_to(old)
    (old / "systemd").mkdir()
    (old / "systemd" / legacy).write_text("[Timer]\nOnCalendar=*:0/5\n[Install]\nWantedBy=timers.target\n")
    (host_units / legacy).symlink_to(current / "systemd" / legacy)
    (wants / legacy).symlink_to(host_units / legacy)
    active = {legacy}

    def run(argv: list[str]) -> str:
        assert argv[0] == "systemctl"
        if argv[1] == "enable":
            for unit in argv[2:]:
                link = wants / unit
                if not link.is_symlink():
                    link.symlink_to(host_units / host_release.template(unit))
        if argv[1] == "start":
            assert argv[2] == "--no-block"
            for unit in argv[3:]:
                if unit == "agent-health@assistant.timer":
                    drop_in = (host_units / f"{unit}.d" / DROP_IN).read_text()
                    assert f"Conflicts={legacy} assistant-health.service\n" in drop_in
                    active.discard(legacy)
                active.add(unit)
        if argv[1] == "show":
            return f"ActiveState={'active' if argv[2] in active else 'inactive'}\nInvocationID=timer"
        return ""

    deployer = host_release.Deployer(host_deploy.spec(host_deploy.load(config)), run=run, units_dir=host_units)
    install(config, host_units)
    current.unlink()
    current.symlink_to(new)
    for _ in range(2):
        deployer.converge(new)
        assert active == {"assistant-deploy.timer", "agent-slot@assistant.timer", "agent-swap@assistant.timer",
                          "agent-health@assistant.timer"}
        assert {p.name for p in wants.iterdir()} == active
        assert not (host_units / legacy).is_symlink()


def test_every_agent_slot_service_declares_memory_high_and_max(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    """A host that totals its units' memory limits refuses to deploy when a unit lacks either one."""
    document = test_agent_slot.config_document(settings, deployment)
    document["slot"]["state_root"] = "/var/lib/example-slot"
    document["live"][test_agent_slot.AGENT]["root"] = "/var/lib/example-agent/assistant"
    output = tmp_path / "units"
    render(Deployment.model_validate(document), output)
    services = {path.name: path.read_text().splitlines() for path in output.glob("*.service")}
    assert len(services) == 5
    for name, lines in services.items():
        for setting in ("MemoryHigh", "MemoryMax"):
            assert sum(line.startswith(f"{setting}=") for line in lines) == 1, (name, setting)


def test_second_agent_renders_and_upserts_with_its_configured_identity(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    document = test_agent_slot.config_document(settings, deployment, agent="worker")
    document["slot"]["state_root"] = "/var/lib/example-slot"
    document["live"]["worker"]["root"] = "/var/lib/example-agent/worker"
    config = Deployment.model_validate(document)
    health = config.live["worker"].health_publish
    assert health is not None
    output = tmp_path / "units"
    render(config, output)
    units = {path.name: path.read_text() for path in output.iterdir()}
    assert "--agent %i" in units["agent-health@.service"]
    assert (tmp_path / OVERRIDES / "agent-health@worker.timer.d" / DROP_IN).is_file()
    writes: list[tuple[str, tuple[object, ...]]] = []

    class Connection:
        def cursor(self) -> Connection:
            return self

        def execute(self, sql: str, parameters: tuple[object, ...]) -> None:
            writes.append((sql, parameters))

        def commit(self) -> None:
            pass

        def close(self) -> None:
            pass

    sample = {
        "run_id": "sample_check:2025-01-02",
        "observed_at": "2025-01-02T23:59:00Z",
        "state": "degraded",
        "state_reason": "agent disconnected",
        "sample": {"jobs": {"delivered": 7, "failed": 2}},
    }
    assert write_health_record(sample, connect=Connection, health=health) is None
    [(sql, parameters)] = writes
    row = dict(zip(HEALTH_COLUMNS, parameters, strict=True))
    assert "INSERT INTO praxis.runs" in sql
    assert row["run_id"] == "worker-checks:2025-01-02"
    assert row["key"] == row["kind"] == "worker-heartbeat"
    assert row["name"] == "Worker heartbeat"
    assert row["source"] == "worker-publisher"
    assert re.search(r"\bgen\b|gen-", str((units, row)), re.IGNORECASE) is None
    assert row["call_count"] == 7 and row["doing"] == '{"failed": 2, "tool_failures": null}'


def test_adding_an_agent_does_not_rename_the_existing_templates(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    """A second agent in `live` is watched like the first: without its own health units nobody is told it stopped.
    A root that is not `<one folder>/<agent>` is refused, because the shared swap template derives it."""
    document = test_agent_slot.config_document(settings, deployment)
    document["slot"]["state_root"] = "/var/lib/example-slot"
    first = document["live"][test_agent_slot.AGENT]
    first["root"] = "/var/lib/example-agent/assistant"
    second = json.loads(json.dumps(first))
    second.update(root="/var/lib/example-agent/second", unit="second.service", container_name="second")
    second["health_publish"].update(check_id="second_health", label="Second agent")
    document["live"]["second"] = second
    output = tmp_path / "units"
    render(Deployment.model_validate(document), output)
    names = {path.name for path in output.iterdir()}
    assert {"agent-health@.service", "agent-health@.timer"} <= names
    assert "--agent %i" in (output / "agent-health@.service").read_text()
    for agent in (test_agent_slot.AGENT, "second"):
        assert (tmp_path / OVERRIDES / f"agent-health@{agent}.timer.d" / DROP_IN).is_file()
    assert "StateDirectory=example-agent/%i\n" in (output / "agent-swap@.service").read_text()
    second["root"] = "/var/lib/elsewhere/second"
    with pytest.raises(ValueError, match="<one folder>/<its name>"):
        Deployment.model_validate(document)


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("drift", [None, "state_path", "health_path"])
def test_config_check_refuses_an_agent_config_whose_state_or_heartbeat_differs_from_live(
    tmp_path: Path, settings: Settings, deployment: LiveSettings, capsys: pytest.CaptureFixture[str],
    drift: str | None, shared: bool,
) -> None:
    """A backup or health check that reads another file than the agent writes still looks sound, so the two homes of
    each path must agree before a release is activated."""
    agent = test_agent_slot.AGENT
    document = test_agent_slot.config_document(settings, deployment)
    document["layout"] = {"agents_dir": "host"}
    if shared:
        document["layout"]["manifest_defaults"] = {"slot": {"config": "host/{agent}/agens.json"}}
    document["deploy"]["source"]["config"] = "host/config.yaml"
    folder = tmp_path / "host"
    (folder / agent).mkdir(parents=True)
    config = folder / "config.yaml"
    config.write_text(yaml.safe_dump(document))
    live = document["live"][agent]
    own = {"state_path": live["state"], "health_path": live["health_path"]}
    if drift:
        own[drift] = "/var/lib/elsewhere/file"
    (folder / agent / "agent.yaml").write_text(
        f"name: {agent}\n" + ("" if shared else f"slot:\n  config: host/{agent}/agens.json\n"))
    (folder / agent / "agens.json").write_text(json.dumps(own))
    if drift is None:
        assert main(["config", "check", "--config", str(config)]) == 0
        return
    with pytest.raises(SystemExit) as error:
        main(["config", "check", "--config", str(config)])
    assert error.value.code == 2
    assert f"{drift} in its agent config differs from live.{agent}" in capsys.readouterr().err


@pytest.mark.parametrize(("secrets", "runner"), [({"ROUTINE_TOKEN": "/x"}, "routine"),
                                               ({"ROUTINE_TOKEN": "/x", "APP_ID": "/a", "APP_KEY": "/k"}, "routine"),
                                               ({}, "api")])
def test_config_check_refuses_leads_without_the_github_app_credentials_their_check_reads(
    tmp_path: Path, settings: Settings, deployment: LiveSettings, capsys: pytest.CaptureFixture[str],
    secrets: dict[str, str], runner: str,
) -> None:
    """A routine lead's container holds only `leads.secrets`; without the App's credentials every check fails and a
    fire's lease is never settled. API-only leads read no comments, so they pass with none."""
    agent = test_agent_slot.AGENT
    document = test_agent_slot.config_document(settings, deployment)
    document["layout"] = {"agents_dir": "host"}
    document["deploy"]["source"]["config"] = "host/config.yaml"
    document["live"][agent]["leads"] = {"secrets": secrets}
    folder = tmp_path / "host"
    (folder / agent).mkdir(parents=True)
    config = folder / "config.yaml"
    config.write_text(yaml.safe_dump(document))
    live = document["live"][agent]
    own = {"state_path": live["state"], "health_path": live["health_path"],
           "bash": {"github_app": {"app_id_env": "APP_ID", "private_key_env": "APP_KEY"}},
           "leads": {"tracks": [{"runner": runner, "repo": "example/tools", "number": 7}]}}
    (folder / agent / "agent.yaml").write_text(f"name: {agent}\nslot:\n  config: host/{agent}/agens.json\n")
    (folder / agent / "agens.json").write_text(json.dumps(own))
    if "APP_KEY" in secrets or runner == "api":
        assert main(["config", "check", "--config", str(config)]) == 0
        return
    with pytest.raises(SystemExit):
        main(["config", "check", "--config", str(config)])
    assert "leads.secrets lacks its agent config's GitHub App credentials" in capsys.readouterr().err


def test_live_defaults_give_every_agent_the_settings_its_name_implies_and_its_own_block_wins(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    """An agent's own block that only repeats its name can drift; one that is lost in the merge runs the wrong agent."""
    document = test_agent_slot.config_document(settings, deployment, agent="worker")
    block = document["live"]["worker"]
    block["root"] = "/var/lib/example-agent/worker"
    config = tmp_path / "agent.yaml"
    config.write_text(yaml.safe_dump(document))
    full = Deployment.load(config)
    shared = json.loads(json.dumps(block).replace("worker", "{agent}").replace("Worker", "{Agent}"))
    label = shared["health_publish"].pop("label")
    document["live_defaults"] = shared
    document["live"]["worker"] = {"health_publish": {"label": label}}
    config.write_text(yaml.safe_dump(document))
    assert Deployment.load(config) == full
    assert Runtime.read(config).live == full.live
    document["live"]["worker"]["state"] = "/var/lib/elsewhere/state.db"
    config.write_text(yaml.safe_dump(document))
    assert Deployment.load(config).live["worker"].state == "/var/lib/elsewhere/state.db"
    document["live_defaults"]["untrue"] = 1
    config.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError, match="untrue"):
        Deployment.load(config)
