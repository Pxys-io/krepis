"""Deployment checks for the public agent-slot CLI and metrics contract."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

# The deployment file's deploy section is nousergon_lib.host_deploy's (agent-slot-host extra).
pytest.importorskip("nousergon_lib.host_deploy")

from krepis.agent_slot import context, slot, swap
from krepis.agent_slot.__main__ import main
from krepis.agent_slot.deployment import Deployment
from krepis.agent_slot.metrics import HEALTH_COLUMNS, write_health_record
from krepis.agent_slot.render import render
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
    staged = tmp_path / "release.new"
    config = staged / "config/agent.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(yaml.safe_dump(document))
    output = staged / "systemd"
    assert main(["deploy", "--render", str(output), "--config", str(config)]) == 0
    deploy = host_deploy.load(config)
    assert sorted(deploy.enable) == sorted([
        "assistant-deploy.timer",
        "agent-slot@assistant.timer", "agent-swap@assistant.timer", "agent-wiki-assistant.timer",
        "assistant-state-backup.timer", "assistant-inputs.timer", "assistant-health.timer",
        "agent-lead-assistant-check.timer",
        "agent-slot@second.timer", "agent-swap@second.timer", "agent-wiki-second.timer",
        "second-state-backup.timer", "second-inputs.timer", "second-health.timer",
    ])
    host_release.Units(deploy.workers, deploy.enable).check(output)
    assert not (output / "agent-lead-second-check.timer").exists()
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
    assert len(services) == 6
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
    assert "--agent worker" in units["worker-health.service"]
    assert "Unit=worker-health.service" in units["worker-health.timer"].splitlines()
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


def test_every_live_agent_gets_its_own_health_and_job_units_and_shares_the_swap(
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
    for agent in (test_agent_slot.AGENT, "second"):
        assert {f"{agent}-health.service", f"{agent}-health.timer", f"agent-job-{agent}@.service"} <= names
    assert "--agent second" in (output / "second-health.service").read_text()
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


def test_shared_agent_defaults_give_the_same_bench_and_live_inputs_as_full_copies(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    """Two agents share their manifest and Agens config defaults; each agent's own files keep what differs."""
    git = test_agent_slot.git
    git(tmp_path, "init", "-q")
    host = tmp_path / "host"
    agents = (test_agent_slot.AGENT, "worker")
    for agent in agents:
        (host / "agents" / agent).mkdir(parents=True)
    (host / "core.md").write_text("core")
    document = test_agent_slot.config_document(settings, deployment)
    document["layout"] = {"agents_dir": "host/agents"}
    document["deploy"]["source"]["config"] = "host/config.yaml"
    config = host / "config.yaml"
    config.write_text(yaml.safe_dump(document))

    def candidate(shared: bool) -> str:
        if shared:
            (host / "agent_defaults.yaml").write_text(
                "image: {policies: [host/core.md]}\nslot:\n  config: host/agents/{agent}/agens-config.json\n"
                "  prompts:\n  - {case: hello, kind: talk, text: 'Hi {Agent}'}\n"
                "  secrets: {SHARED: /wrong}\nlive:\n  secrets: {SHARED_LIVE: /wrong}\n")
            (host / "agens-defaults.json").write_text(
                '{"health_path": "/run/{agent}/health.json", "leads": {"tracks": [{"number": 7}]}, '
                '"bash": {"timeout_s": 5, "workdir": "/work"}}')
        for agent in agents:
            folder = host / "agents" / agent
            manifest = f"name: {agent}\nslot:\n  secrets: {{KEY: /{agent}/key}}\n"
            if not shared:
                manifest += f"  config: host/agents/{agent}/agens-config.json\n"
            manifest += "  prompts:\n"
            if not shared:
                manifest += f"  - {{case: hello, kind: talk, text: Hi {agent.title()}}}\n"
            manifest += f"  - {{case: own, kind: talk, text: Own {agent}}}\nlive:\n  secrets: {{LIVE: /{agent}/live}}\n"
            if not shared:
                manifest += "image: {policies: [host/core.md]}\n"
            (folder / "agent.yaml").write_text(manifest)
            own = {"state_path": f"/var/lib/{agent}/state.db", "bash": {"timeout_s": 9}}
            if not shared:
                own.update(leads={"tracks": [{"number": 7}]}, health_path=f"/run/{agent}/health.json",
                           bash={"timeout_s": 9, "workdir": "/work"})
            (folder / "agens-config.json").write_text(
                json.dumps(own, indent=4) if not shared else json.dumps(own, indent=2, sort_keys=True))
        git(tmp_path, "add", ".")
        git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "candidate")
        return git(tmp_path, "rev-parse", "HEAD")

    full = candidate(False)
    shared = candidate(True)
    loaded, _ = Settings.load(config)
    layout = loaded.layout

    def inputs(sha: str, agent: str) -> tuple[dict[str, bytes], str]:
        out = tmp_path / sha / agent
        record = context.stage(tmp_path, sha, agent, out, layout, role=test_agent_slot.ROLE,
                               digest=test_agent_slot.DIGEST)
        manifest = slot.slot_manifest(tmp_path, sha, agent, layout)
        assert manifest.secrets == {"KEY": f"/{agent}/key"}
        assert manifest.live_secrets == {"LIVE": f"/{agent}/live"}
        committed = context.config_document(tmp_path, sha, manifest.config, layout, agent)
        slot.prepare_run_dir(out / "bench", config=slot.slot_config(committed, out / "role"), events=[])
        swap.atomic_json(out / "live.json", slot.pin_role(committed, out / "role"))
        files = {str(path.relative_to(out)): path.read_bytes() for path in out.rglob("*") if path.is_file()}
        return files, record["agent_inputs_sha256"]

    for agent in agents:
        assert inputs(shared, agent) == inputs(full, agent)


def test_config_check_reads_shared_defaults_from_a_release_holding_only_the_product_folder(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    """With agents_dir equal to the product folder, shared files flatten into `{release}/config`."""
    agent = test_agent_slot.AGENT
    document = test_agent_slot.config_document(settings, deployment)
    document["layout"] = {"agents_dir": "host"}
    document["deploy"]["source"]["config"] = "host/config.yaml"
    product = tmp_path / "releases" / "candidate" / "config"
    (product / agent).mkdir(parents=True)
    config = product / "config.yaml"
    config.write_text(yaml.safe_dump(document))
    live = document["live"][agent]
    (product / "agent_defaults.yaml").write_text("slot:\n  config: host/{agent}/agens.json\n")
    (product / "agens-defaults.json").write_text(
        json.dumps({"state_path": live["state"], "health_path": live["health_path"]}))
    (product / agent / "agent.yaml").write_text(f"name: {agent}\n")
    (product / agent / "agens.json").write_text("{}")
    assert main(["config", "check", "--config", str(config)]) == 0


def test_each_shared_defaults_file_is_optional_and_leaves_the_other_inputs_unchanged(
    tmp_path: Path,
) -> None:
    git = test_agent_slot.git
    git(tmp_path, "init", "-q")
    folder = tmp_path / "host" / "agents" / test_agent_slot.AGENT
    folder.mkdir(parents=True)
    manifest = b"name: assistant\nimage: {}\nslot:\n  config: host/agents/assistant/agens.json\n  prompts: [{case: hello, kind: talk, text: Hello}]\n"
    config = b'{ "health_path": "/run/example/health.json" }'
    (folder / "agent.yaml").write_bytes(manifest)
    (folder / "agens.json").write_bytes(config)
    layout = context.Layout(agents_dir="host/agents")

    def commit(message: str) -> str:
        git(tmp_path, "add", ".")
        git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", message)
        return git(tmp_path, "rev-parse", "HEAD")

    sha = commit("own files")
    out = tmp_path / "none"
    context.stage(tmp_path, sha, test_agent_slot.AGENT, out, layout, role=test_agent_slot.ROLE,
                  digest=test_agent_slot.DIGEST)
    baseline_manifest = (out / "agent.yaml").read_bytes()
    baseline_config = (out / "config.json").read_bytes()
    assert yaml.safe_load(baseline_manifest) == yaml.safe_load(manifest)
    assert json.loads(baseline_config) == json.loads(config)

    (tmp_path / "host" / "agent_defaults.yaml").write_text(
        "slot:\n  prompts: [{case: shared, kind: talk, text: Shared}]\n")
    sha = commit("manifest defaults only")
    out = tmp_path / "manifest-only"
    context.stage(tmp_path, sha, test_agent_slot.AGENT, out, layout, role=test_agent_slot.ROLE,
                  digest=test_agent_slot.DIGEST)
    assert (out / "config.json").read_bytes() == baseline_config
    assert b"Shared" in (out / "agent.yaml").read_bytes()

    (tmp_path / "host" / "agent_defaults.yaml").unlink()
    (tmp_path / "host" / "agens-defaults.json").write_text('{"bash": {"timeout_s": 5}}')
    sha = commit("config defaults only")
    out = tmp_path / "config-only"
    context.stage(tmp_path, sha, test_agent_slot.AGENT, out, layout, role=test_agent_slot.ROLE,
                  digest=test_agent_slot.DIGEST)
    assert (out / "agent.yaml").read_bytes() == baseline_manifest
    assert json.loads((out / "config.json").read_bytes()) == {
        "bash": {"timeout_s": 5}, "health_path": "/run/example/health.json"}


def test_shared_defaults_present_in_git_but_missing_from_the_release_are_refused(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    git = test_agent_slot.git
    source = tmp_path / "deploy" / "source"
    (source / "host" / "agents" / test_agent_slot.AGENT).mkdir(parents=True)
    git(source, "init", "-q")
    (source / "host" / "agent_defaults.yaml").write_text("slot:\n  config: host/agents/{agent}/agens.json\n")
    (source / "host" / "agens-defaults.json").write_text("{}")
    git(source, "add", ".")
    git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "shared")
    agent = test_agent_slot.AGENT
    document = test_agent_slot.config_document(settings, deployment)
    document["layout"] = {"agents_dir": "host/agents"}
    document["deploy"]["root"] = str(tmp_path / "deploy")
    document["deploy"]["source"]["config"] = "host/config.yaml"
    product = tmp_path / "releases" / "candidate" / "config"
    (product / "agents" / agent).mkdir(parents=True)
    config = product / "config.yaml"
    config.write_text(yaml.safe_dump(document))
    live = document["live"][agent]
    (product / "agents" / agent / "agent.yaml").write_text(
        f"name: {agent}\nslot:\n  config: host/agents/{agent}/agens.json\n")
    (product / "agents" / agent / "agens.json").write_text(
        json.dumps({"state_path": live["state"], "health_path": live["health_path"]}))
    loaded, live_agents = Settings.load(config)
    assert loaded.layout.agents_dir == "host/agents" and agent in live_agents
    with pytest.raises(ValueError, match="missing from the release"):
        Deployment.load(config)
    with pytest.raises(SystemExit) as error:
        main(["config", "check", "--config", str(config)])
    assert error.value.code == 2


@pytest.mark.parametrize(("loader", "body"), [
    (context.manifest_defaults_document, b""),
    (context.manifest_defaults_document, b"  \n"),
    (context.config_defaults_document, b""),
    (context.config_defaults_document, b" \n"),
])
def test_empty_shared_defaults_file_is_refused_not_read_as_empty(loader, body: bytes) -> None:
    with pytest.raises(ValueError):
        loader(body, "shared defaults")


def test_shared_defaults_refuse_keys_that_collide_after_filling_in_the_agent_name() -> None:
    job = {"prompt": "p", "calendar": "* * * * *"}
    shared = {"live": {"jobs": {"{agent}": job, "assistant": job}}}
    with pytest.raises(ValueError, match="repeats a key"):
        context.with_defaults(shared, {}, "assistant")
    with pytest.raises(ValueError, match="repeats a key"):
        context.manifest_with_defaults(context.Layout("host/agents"), shared, {}, "assistant")


@pytest.mark.parametrize(("agent", "shared"), [
    ("secrets", {"slot": {"{agent}": {"KEY": "/param"}}, "live": {"{agent}": {"LIVE": "/live"}}}),
    ("slot", {"{agent}": {"secrets": {"KEY": "/param"}}}),
    ("live", {"{agent}": {"secrets": {"KEY": "/param"}}}),
])
def test_shared_defaults_never_bring_secret_references_after_the_name_is_filled_in(
    agent: str, shared: dict[str, object],
) -> None:
    own = {"name": agent, "slot": {"secrets": {"OWN": "/own"}}, "live": {"secrets": {"OWN_LIVE": "/own-live"}}}
    manifest = context.manifest_with_defaults(context.Layout("host/agents"), shared, own, agent)
    assert manifest["slot"] == {"secrets": {"OWN": "/own"}}
    assert manifest["live"] == {"secrets": {"OWN_LIVE": "/own-live"}}


@pytest.mark.parametrize("name", ["agens-defaults.json", "agent_defaults.yaml"])
def test_shared_defaults_outside_the_product_are_not_satisfied_by_a_flattened_release_file(
    tmp_path: Path, settings: Settings, deployment: LiveSettings, name: str,
) -> None:
    git = test_agent_slot.git
    agent = test_agent_slot.AGENT
    source = tmp_path / "deploy" / "source"
    (source / "host" / "agents" / agent).mkdir(parents=True)
    git(source, "init", "-q")
    content = '{"bash": {"timeout_s": 5}}' if name.endswith(".json") else "slot:\n  config: host/{agent}/agens.json\n"
    (source / name).write_text(content)
    (source / "host" / name).write_text(content)
    (source / "host" / "agents" / agent / "agent.yaml").write_text(
        f"name: {agent}\nslot:\n  config: host/agents/{agent}/agens.json\n")
    (source / "host" / "agents" / agent / "agens.json").write_text("{}")
    git(source, "add", ".")
    git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "shared")
    document = test_agent_slot.config_document(settings, deployment)
    document["layout"] = {"agents_dir": "host"}
    document["deploy"]["root"] = str(tmp_path / "deploy")
    document["deploy"]["source"]["config"] = "host/config.yaml"
    product = tmp_path / "releases" / "candidate" / "config"
    (product / "agents" / agent).mkdir(parents=True)
    config = product / "config.yaml"
    config.write_text(yaml.safe_dump(document))
    live = document["live"][agent]
    (product / "agents" / agent / "agent.yaml").write_text(
        f"name: {agent}\nslot:\n  config: host/agents/{agent}/agens.json\n")
    (product / "agents" / agent / "agens.json").write_text(
        json.dumps({"state_path": live["state"], "health_path": live["health_path"]}))
    (product / name).write_text(content)
    with pytest.raises(ValueError, match="missing from the release"):
        Deployment.load(config)


def test_config_relative_defaults_present_in_git_but_missing_from_release_are_refused(
    tmp_path: Path, settings: Settings, deployment: LiveSettings,
) -> None:
    git = test_agent_slot.git
    agent = test_agent_slot.AGENT
    source = tmp_path / "deploy" / "source"
    (source / "host" / "agents" / agent).mkdir(parents=True)
    git(source, "init", "-q")
    (source / "host" / "agents" / agent / "agent.yaml").write_text(
        f"name: {agent}\nslot:\n  config: host/agents/{agent}/agens.json\n")
    (source / "host" / "agents" / agent / "agens.json").write_text("{}")
    (source / "host" / "agents" / agent / "agens-defaults.json").write_text(
        '{"bash": {"timeout_s": 5}}')
    git(source, "add", ".")
    git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "shared")
    document = test_agent_slot.config_document(settings, deployment)
    document["layout"] = {"agents_dir": "host/agents"}
    document["deploy"]["root"] = str(tmp_path / "deploy")
    document["deploy"]["source"]["config"] = "host/config.yaml"
    product = tmp_path / "releases" / "candidate" / "config"
    (product / "agents" / agent).mkdir(parents=True)
    config = product / "config.yaml"
    config.write_text(yaml.safe_dump(document))
    live = document["live"][agent]
    (product / "agents" / agent / "agent.yaml").write_text(
        f"name: {agent}\nslot:\n  config: host/agents/{agent}/agens.json\n")
    (product / "agents" / agent / "agens.json").write_text(
        json.dumps({"state_path": live["state"], "health_path": live["health_path"]}))
    with pytest.raises(ValueError, match="missing from the release"):
        Deployment.load(config)


def test_unreadable_committed_shared_defaults_are_refused_not_treated_as_absent(tmp_path: Path) -> None:
    git = test_agent_slot.git
    git(tmp_path, "init", "-q")
    (tmp_path / "host").mkdir()
    (tmp_path / "host" / "agent_defaults.yaml").write_text("slot: {}\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "shared")
    sha = git(tmp_path, "rev-parse", "HEAD")
    blob = git(tmp_path, "rev-parse", f"{sha}:host/agent_defaults.yaml")
    (tmp_path / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(subprocess.CalledProcessError):
        context.optional_show(tmp_path, sha, "host/agent_defaults.yaml")
