from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone

import pytest

from krepis.agent_slot import context, lead, live, render, secret_files, wiki
from krepis.agent_slot.settings import Settings, WikiSettings
from krepis.unit_memory import Memory

AGENT = "assistant"
HOST = "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
WIKI = WikiSettings(remote="git@github.com:example/wiki.git", key_repo="/srv/wiki-key-host",
                    key="/example/wiki-deploy-key", known_hosts=[HOST], secrets={"ROUTER_KEY": "/example/router-key"})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_files, "LEAD_ROOT", str(tmp_path / "lead-credentials"))
    settings = Settings(layout=context.Layout(agents_dir="images"), bucket="example", check_prefix="checks",
                        region="test-region", podman="podman", cosign="/usr/bin/cosign",
                        deploy_root=str(tmp_path / "deploy"), config_folder="images/assistant",
                        state_root=str(tmp_path / "state"), slot_secrets=str(tmp_path / "credentials"), slot_cadence=5,
                        metrics_dsn_parameter="/example/postgres-dsn", mount="/usr/bin/mount", umount="/usr/bin/umount")
    deployment = live.LiveSettings(
        unit="assistant.service", bundle_unit=str(tmp_path / "assistant.service"),
        quadlet_path=str(tmp_path / "assistant.container"), generator=str(tmp_path / "generator"),
        state="/var/lib/agent/state.db", root=str(tmp_path / "assistant"), credential_dir=str(tmp_path / "credentials"),
        python="/usr/bin/python3", image_uid=1000, account="assistant", container_name="assistant",
        config_target="/etc/agent/config.json", description="Example assistant",
        committed_hold="images/assistant/hold.json", installed_hold=str(tmp_path / "hold.json"), cadence=20,
        health_fresh_seconds=60, wiki=WIKI.model_copy(update={"key_repo": str(tmp_path / "wiki-key")}))
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"wiki": {"repo_path": "/var/lib/agent/wiki", "inbox_path": "/var/lib/agent/notes"}}))
    mounts = tmp_path / "mounts"
    mounts.write_text("none / ext4 rw 0 0\n")
    return settings, deployment, config, mounts


def runner(config, mounts, codes=None, finished=None, errors=None):
    """A podman stand-in: the live container's mounts, then each step's exit code; it records what each step saw."""
    binds = json.dumps([{"Destination": "/var/lib/agent", "Source": "/srv/state", "RW": True},
                        {"Destination": "/etc/agent/config.json", "Source": str(config), "RW": False},
                        {"Destination": "/etc/agent/role", "Source": "/srv/role", "RW": False},
                        {"Destination": secret_files.MOUNT, "Source": "/run/live-credentials", "RW": False}])
    calls, seen = [], {}
    line = {"event": "wiki_consolidate_finished", "status": "merged", "commits": 1, "pending_notes": 0,
            "oldest_pending_seconds": 0, **(finished or {})}
    line = {key: value for key, value in line.items() if value is not ...}  # ... drops a field

    def command(argv, *, timeout):
        calls.append(argv)
        if "inspect" in argv:
            return subprocess.CompletedProcess(argv, 0, f'"sha256:abc"\t["node", "cli.js"]\t{binds}\n', "")
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 0, "", "")
        name = next(part for part in argv if part.startswith("--name=")).removeprefix(f"--name=agent-wiki-{AGENT}-")
        directory = secret_files.LEAD_ROOT + f"/{AGENT}/wiki-{name}"
        seen[name] = sorted(os.listdir(directory))
        code = (codes or {}).get(name, 0)
        out = {"consolidate": json.dumps(line) + "\n",
               "publish": json.dumps({"event": "reports_publish_finished", "published": 2}) + "\n"}.get(name, "")
        return subprocess.CompletedProcess(argv, code, out, (errors or {}).get(name, ""))
    return calls, seen, command


def go(setup, command, hour=9):
    settings, deployment, _, mounts = setup
    published = []

    class Store:
        def put_object(self, **kwargs):
            published.append(json.loads(kwargs["Body"]))

    def mount(directory):
        mounts.write_text(mounts.read_text() + f"{secret_files.MEMORY_FS} {directory} {secret_files.MEMORY_FS} rw 0 0\n")

    def release(directory):
        mounts.write_text("".join(line + "\n" for line in mounts.read_text().splitlines()
                                  if line.split()[1] != str(directory)))

    status, line = wiki.run(settings=settings, agent=AGENT, deployment=deployment, command=command,
                            resolve=lambda name: f"value-of-{name}", mount=mount, release=release, s3=Store(),
                            build=lambda **kwargs: {"status": kwargs["status"]},
                            now=datetime(2026, 12, 27, hour, 23, tzinfo=timezone.utc), mounts=str(mounts),
                            identity=lambda _: (os.getuid(), os.getgid()))
    return status, line, published


def runs(calls):
    return [argv for argv in calls if argv[1] == "run"]


def test_the_deploy_key_reaches_only_the_git_steps_never_the_step_that_calls_the_model(setup):
    """The model step gets the router key alone; the key and pinned host keys go only to the two git steps."""
    _, _, config, mounts = setup
    calls, seen, command = runner(config, mounts)
    status, line, published = go(setup, command)
    assert (status, line["outcome"], published) == (0, "ok", [{"status": "ok"}])
    assert seen == {"sync": ["KNOWN_HOSTS", "WIKI_DEPLOY_KEY"], "consolidate": ["ROUTER_KEY"],
                    "push": ["KNOWN_HOSTS", "WIKI_DEPLOY_KEY"]}
    sync, merge, push = runs(calls)
    assert sync[sync.index("sha256:abc") + 3:] == ["sync", wiki.KEY_REPO_MOUNT, WIKI.remote]
    assert merge[-6:] == ["wiki", "consolidate", "--config", "/etc/agent/config.json", "--run-id",
                          "2026-12-27T09:23:00Z"]
    # Only the git steps know how to use a key, and trust no host key but the pinned ones.
    assert not any(part.startswith("--env=GIT_SSH_COMMAND") for part in merge)
    assert any("StrictHostKeyChecking=yes" in part for part in sync)
    # Every live mount but the live credentials, with its own write flag.
    volumes = [[part.split(":", 1)[1] for part in argv if part.startswith("--volume=")] for argv in (sync, merge, push)]
    # The key steps see the key repository and, to push, the mirror read-only: never the state folder or the role.
    assert volumes[0] == [f"{wiki.KEY_REPO_MOUNT}:rw", f"{lead.LEAD_MOUNT}:ro"]
    assert volumes[2] == [f"{wiki.KEY_REPO_MOUNT}:rw", "/var/lib/agent/wiki.git:ro", f"{lead.LEAD_MOUNT}:ro"]
    # The model step sees every live mount but the live credentials, and the key repository read-only.
    assert "/var/lib/agent:rw" in volumes[1] and "/etc/agent/role:ro" in volumes[1]
    assert f"{wiki.KEY_REPO_MOUNT}:ro" in volumes[1] and not any("live-credentials" in part for part in merge)
    assert not os.path.exists(secret_files.LEAD_ROOT + f"/{AGENT}/wiki-sync")


def test_a_remote_that_moved_apart_from_the_mirror_is_refused_before_any_model_call(setup):
    _, _, config, mounts = setup
    calls, _, command = runner(config, mounts, codes={"sync": wiki.DIVERGED})
    status, line, published = go(setup, command)
    assert (status, line["reason"], published, len(runs(calls))) == (1, "wiki_mirror_diverged", [], 1)


@pytest.mark.parametrize("step", ["sync", "push"])
def test_a_failed_git_step_names_git_s_own_error_in_the_journal_but_never_in_the_envelope(setup, step):
    """A git step that exits 128 says why (a refused key, a missing branch) without a rerun by hand."""
    _, _, config, mounts = setup
    said = "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.\n"
    _, _, command = runner(config, mounts, codes={step: 128}, errors={step: said})
    status, line, published = go(setup, command)
    assert (status, line["reason"], line["exit_code"]) == (1, f"wiki_{step}_failed", 128)
    assert line["git_error"] == ("git@github.com: Permission denied (publickey). | "
                                 "fatal: Could not read from remote repository.")
    assert all("Permission" not in json.dumps(envelope) for envelope in published)


def test_a_failed_consolidation_still_pushes_what_the_mirror_already_holds(setup):
    """Last night's commit that its push missed goes out, and the failure still pages with Agens's own line."""
    _, _, config, mounts = setup
    calls, _, command = runner(config, mounts, codes={"consolidate": 1}, finished={"status": "failed"})
    status, line, _ = go(setup, command)
    assert (status, line["reason"], line["agens"]["status"]) == (1, "wiki_consolidate_failed", "failed")
    assert len(runs(calls)) == 3


def test_notes_waiting_past_the_limit_turn_the_record_to_attention_and_page(setup):
    _, _, config, mounts = setup
    _, _, command = runner(config, mounts, finished={"oldest_pending_seconds": WIKI.stale_after_s + 1})
    status, line, published = go(setup, command)
    # The record says attention, and the run fails so the stop hook pages: a backlog waits for a person.
    assert (status, line["reason"], published) == (1, "wiki_notes_stale", [{"status": "attention"}])


@pytest.mark.parametrize("paths", [
    {"repo_path": "/elsewhere/wiki", "inbox_path": "/var/lib/agent/notes"},
    {"repo_path": "/var/lib/agent/wiki.git", "inbox_path": "/var/lib/agent/notes"},
    {"repo_path": "/var/lib/agent/../wiki", "inbox_path": "/var/lib/agent/notes"},
    {"repo_path": "/var/lib/agent/wiki"},
])
def test_a_working_copy_or_inbox_outside_the_state_folder_or_in_the_mirror_is_refused(paths):
    with pytest.raises(wiki.Refused, match="wiki_paths_refused"):
        wiki.wiki_paths({"wiki": paths}, "/var/lib/agent")


def test_reports_publish_every_hour_with_no_credentials_and_an_hour_with_nothing_to_do_starts_no_container(setup):
    """Reports linked in Slack must resolve within the hour; the publish step never holds the router or deploy key."""
    _, _, config, mounts = setup
    calls, _, command = runner(config, mounts)
    assert go(setup, command, hour=10)[:2] == (0, {"event": "agent_wiki", "agent": AGENT,
                                                   "check_id": wiki.check_id(AGENT), "outcome": "skipped"})
    assert runs(calls) == []
    config.write_text(json.dumps({"wiki": {"repo_path": "/var/lib/agent/wiki", "inbox_path": "/var/lib/agent/notes"},
                                  "reports": {"outbox_path": "/var/lib/agent/reports-outbox"}}))
    calls, seen, command = runner(config, mounts)
    status, line, published = go(setup, command, hour=10)
    assert (status, line["mode"], line["published"], published) == (0, "reports", 2, [])
    assert seen == {"sync": ["KNOWN_HOSTS", "WIKI_DEPLOY_KEY"], "publish": [], "push": ["KNOWN_HOSTS", "WIKI_DEPLOY_KEY"]}
    assert runs(calls)[1][-6:-2] == ["wiki", "publish-reports", "--config", "/etc/agent/config.json"]
    # In the consolidation hour both run, publish first; a failed publish still lets the push carry what is ready.
    calls, seen, command = runner(config, mounts, codes={"publish": 1})
    status, line, _ = go(setup, command)
    assert (status, line["reason"], list(seen)) == (1, "wiki_publish_failed", ["sync", "publish", "consolidate", "push"])


def test_the_night_s_unit_runs_on_its_timer_and_cleans_up_after_a_killed_run():
    units = dict(render.wiki_units(53, agent=AGENT, python="/usr/bin/python3", config="--config /etc/x.yaml",
                                   path="PATH=/usr/bin", failure_page="/usr/bin/page", registry="/etc/r",
                                   limits=Memory(high="96M", max="128M")))
    service, timer = units[f"agent-wiki-{AGENT}.service"], units[f"agent-wiki-{AGENT}.timer"]
    assert f"-m krepis.agent_slot.wiki --config /etc/x.yaml --agent {AGENT} --cleanup" in service
    assert f"/usr/bin/page wiki --config /etc/x.yaml --agent {AGENT}" in service
    assert f"TimeoutStartSec={wiki.UNIT_LIMIT_S}" in service and "OnCalendar=*-*-* *:53:00 UTC" in timer


def test_a_key_repository_inside_a_live_mount_is_refused(setup):
    settings, deployment, config, mounts = setup
    inside = deployment.model_copy(update={"wiki": WIKI.model_copy(update={"key_repo": "/srv/state/key"})})
    calls, _, command = runner(config, mounts)
    status, line, _ = go((settings, inside, config, mounts), command)
    assert (status, line["reason"], runs(calls)) == (1, "wiki_key_repo_refused", [])


def test_the_scripts_carry_a_night_s_commit_to_the_remote_and_never_run_the_mirror_s_hooks(tmp_path):
    """Real git: an unfinished first clone is redone, the model side's commit reaches the remote, a hook planted
    in the model-writable mirror never runs in a key step, another agent's push is merged with, and only a
    conflicting edit is refused."""
    def git(*args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

    def sh(script, *args):
        return subprocess.run(["sh", "-c", script, "step", *args], capture_output=True, text=True,
                              env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "1",
                                   "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null"}, check=False).returncode

    who = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    remote, seed, key, state = tmp_path / "remote.git", tmp_path / "seed", tmp_path / "key", tmp_path / "state"
    git("init", "-q", "--bare", "-b", "main", str(remote))
    git("clone", "-q", str(remote), str(seed))
    (seed / "index.md").write_text("one\n")
    git("-C", str(seed), "add", ".")
    git("-C", str(seed), *who, "commit", "-qm", "one")
    git("-C", str(seed), "push", "-q", "origin", "main")
    (key / "wiki.git").mkdir(parents=True)  # a first clone that never finished
    state.mkdir()
    mirror, work = state / "wiki.git", state / "wiki"
    assert sh(wiki.SYNC, str(key), str(remote)) == 0
    assert sh(wiki.MERGE, str(key), str(mirror), str(work), "true") == 0
    git("-C", str(work), *who, "commit", "-q", "--allow-empty", "-m", "two")
    git("-C", str(work), "push", "-q", "origin", "main")
    marker = tmp_path / "hook-ran"
    for hook in ("pre-push", "reference-transaction", "post-update"):
        (mirror / "hooks" / hook).write_text(f"#!/bin/sh\ntouch {marker}\n")
        (mirror / "hooks" / hook).chmod(0o755)
    assert sh(wiki.PUSH, str(key), str(mirror), str(remote)) == 0
    assert git("--git-dir", str(remote), "log", "--format=%s", "main").split() == ["two", "one"]
    assert not marker.exists()
    # Another agent pushes to the same wiki between this agent's sync and push: the push merges the two and goes out,
    # and the mirror follows the merged history at the next run, with no person.
    git("-C", str(seed), "pull", "-q")
    (seed / "other.md").write_text("other agent\n")
    git("-C", str(seed), "add", ".")
    git("-C", str(seed), *who, "commit", "-qm", "other")
    git("-C", str(seed), "push", "-q", "origin", "main")
    (work / "mine.md").write_text("mine\n")
    git("-C", str(work), "add", ".")
    git("-C", str(work), *who, "commit", "-qm", "mine")
    git("-C", str(work), "push", "-q", "origin", "main")
    assert sh(wiki.PUSH, str(key), str(mirror), str(remote)) == 0
    assert set(git("--git-dir", str(remote), "log", "--format=%s", "main").splitlines()) == {
        "Merge the wiki's main", "mine", "other", "two", "one"}
    assert sh(wiki.SYNC, str(key), str(remote)) == 0
    assert sh(wiki.MERGE, str(key), str(mirror), str(work), "true") == 0
    assert git("--git-dir", str(mirror), "rev-parse", "main") == git("--git-dir", str(remote), "rev-parse", "main")
    # Edits on nearby lines, and the same item added once nested and once top level: both edits are kept, and a rerun
    # with the same tips changes nothing (a patch replay would drop one or fail the next run).
    git("-C", str(seed), "pull", "-q")
    (seed / "list.md").write_text("a\nb\nc\nd\n")
    git("-C", str(seed), "add", ".")
    git("-C", str(seed), *who, "commit", "-qm", "list")
    git("-C", str(seed), "push", "-q", "origin", "main")
    assert sh(wiki.SYNC, str(key), str(remote)) == 0
    assert sh(wiki.MERGE, str(key), str(mirror), str(work), "true") == 0
    git("-C", str(work), "fetch", "-q")
    git("-C", str(work), "reset", "-q", "--hard", "origin/main")
    (seed / "list.md").write_text("a\n- x\nb\nc\nd\n")
    git("-C", str(seed), *who, "commit", "-qam", "theirs near")
    git("-C", str(seed), "push", "-q", "origin", "main")
    (work / "list.md").write_text("a\nb\nc\n  - x\nd\n")
    git("-C", str(work), *who, "commit", "-qam", "ours near")
    git("-C", str(work), "push", "-q", "origin", "main")
    assert sh(wiki.PUSH, str(key), str(mirror), str(remote)) == 0
    assert git("--git-dir", str(remote), "show", "main:list.md") == "a\n- x\nb\nc\n  - x\nd"
    tip = git("--git-dir", str(remote), "rev-parse", "main")
    assert sh(wiki.PUSH, str(key), str(mirror), str(remote)) == 0
    assert git("--git-dir", str(remote), "rev-parse", "main") == tip
    assert sh(wiki.SYNC, str(key), str(remote)) == 0
    assert sh(wiki.MERGE, str(key), str(mirror), str(work), "true") == 0
    # Two agents editing the same lines is the one case a person settles.
    git("-C", str(seed), "pull", "-q")
    (seed / "index.md").write_text("theirs\n")
    git("-C", str(seed), *who, "commit", "-qam", "theirs")
    git("-C", str(seed), "push", "-q", "origin", "main")
    git("-C", str(work), "fetch", "-q")
    git("-C", str(work), "reset", "-q", "--hard", "origin/main")
    (work / "index.md").write_text("ours\n")
    git("-C", str(work), *who, "commit", "-qam", "ours")
    git("-C", str(work), "push", "-q", "origin", "main")
    assert sh(wiki.PUSH, str(key), str(mirror), str(remote)) == wiki.DIVERGED


@pytest.mark.parametrize("finished", [{"oldest_pending_seconds": "soon"}, {"oldest_pending_seconds": ...}])
def test_an_unreadable_consolidation_result_fails_instead_of_reading_as_healthy(setup, finished):
    _, _, config, mounts = setup
    _, _, command = runner(config, mounts, finished=finished)
    status, line, published = go(setup, command)
    assert (status, line["reason"], published) == (1, "wiki_result_unread", [])


def test_a_key_repository_reached_through_a_symlink_into_a_live_mount_is_refused(setup, tmp_path):
    settings, deployment, config, mounts = setup
    os.symlink("/srv/state", tmp_path / "detour")
    inside = deployment.model_copy(update={"wiki": WIKI.model_copy(update={"key_repo": str(tmp_path / "detour/key")})})
    calls, _, command = runner(config, mounts)
    status, line, _ = go((settings, inside, config, mounts), command)
    assert (status, line["reason"], runs(calls)) == (1, "wiki_key_repo_refused", [])


def _snapshot_store(old=None, get_error=None):
    import io

    class Store:
        def __init__(self):
            self.old = old
            self.puts = []

        def get_object(self, *, Bucket, Key):
            if get_error is not None:
                raise get_error
            if self.old is None:
                raise KeyError(Key)
            return {"Body": io.BytesIO(json.dumps(self.old).encode())}

        def put_object(self, **kwargs):
            self.puts.append((kwargs, json.loads(kwargs["Body"])))

    return Store()


def _role(tmp_path, *, rules=True):
    role = tmp_path / "role"
    role.mkdir()
    if rules:
        (role / context.WIKI_SCAN_RULES).write_text(
            'title = "wiki test"\n[[rules]]\nid = "test-secret"\ndescription = "test"\n'
            "regex = '''secret-token-[0-9]{4}'''\n", encoding="utf-8")
    return role


def _snapshot_runner(config, mounts, role, pages, *, commit, committed_at, code=0, links=None):
    from pathlib import Path

    binds = json.dumps([{"Destination": "/var/lib/agent", "Source": "/srv/state", "RW": True},
                        {"Destination": "/etc/agent/config.json", "Source": str(config), "RW": False},
                        {"Destination": "/etc/agent/role", "Source": str(role), "RW": False},
                        {"Destination": secret_files.MOUNT, "Source": "/run/live-credentials", "RW": False}])

    def command(argv, *, timeout):
        if "inspect" in argv:
            return subprocess.CompletedProcess(argv, 0, f'"sha256:abc"\t["node", "cli.js"]\t{binds}\n', "")
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 0, "", "")
        root = None
        for part in argv:
            if part.startswith("--volume="):
                host, destination, _mode = part.removeprefix("--volume=").rsplit(":", 2)
                if destination == wiki.SNAPSHOT_MOUNT:
                    root = Path(host)
        assert root is not None
        for relative, text in pages.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for relative, target in (links or {}).items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, path)
        return subprocess.CompletedProcess(argv, code, f"{commit}\n{committed_at}\n", "")

    return command


def _git_remote(tmp_path, pages, *, links=None):
    def git(*args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

    who = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    remote, seed = tmp_path / "remote.git", tmp_path / "seed"
    git("init", "-q", "--bare", "-b", "main", str(remote))
    git("clone", "-q", str(remote), str(seed))
    for relative, text in pages.items():
        path = seed / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    for relative, target in (links or {}).items():
        path = seed / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, path)
    git("-C", str(seed), "add", "-A")
    git("-C", str(seed), *who, "commit", "-qm", "seed")
    git("-C", str(seed), "push", "-q", "origin", "main")
    commit = git("--git-dir", str(remote), "rev-parse", "main")
    committed_at = git("--git-dir", str(remote), "show", "-s", "--format=%cI", "main")
    return remote, commit, committed_at


def _git_snapshot_runner(config, mounts, role, remote):
    from pathlib import Path

    binds = json.dumps([{"Destination": "/var/lib/agent", "Source": "/srv/state", "RW": True},
                        {"Destination": "/etc/agent/config.json", "Source": str(config), "RW": False},
                        {"Destination": "/etc/agent/role", "Source": str(role), "RW": False},
                        {"Destination": secret_files.MOUNT, "Source": "/run/live-credentials", "RW": False}])

    def command(argv, *, timeout):
        if "inspect" in argv:
            return subprocess.CompletedProcess(argv, 0, f'"sha256:abc"\t["node", "cli.js"]\t{binds}\n', "")
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if wiki.SNAPSHOT in argv:
            root = None
            for part in argv:
                if part.startswith("--volume="):
                    host, destination, _mode = part.removeprefix("--volume=").rsplit(":", 2)
                    if destination == wiki.SNAPSHOT_MOUNT:
                        root = Path(host)
            assert root is not None
            result = subprocess.run(["sh", "-c", wiki.SNAPSHOT, "snapshot", str(root), str(remote)],
                                    capture_output=True, text=True, check=False,
                                    env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"})
            return subprocess.CompletedProcess(argv, result.returncode, result.stdout, result.stderr)
        return subprocess.CompletedProcess(argv, 0, "", "")

    return command


def _go_snapshot(setup, tmp_path, command, store, *, build=None):
    settings, deployment, _, mounts = setup

    def mount(directory):
        mounts.write_text(mounts.read_text() + f"{secret_files.MEMORY_FS} {directory} {secret_files.MEMORY_FS} rw 0 0\n")

    def release(directory):
        mounts.write_text("".join(line + "\n" for line in mounts.read_text().splitlines()
                                  if line.split()[1] != str(directory)))

    return wiki.snapshot(settings=settings, agent=AGENT, deployment=deployment, command=command,
                         resolve=lambda name: f"value-of-{name}", mount=mount, release=release, s3=store,
                         now=datetime(2026, 12, 27, 9, 23, tzinfo=timezone.utc), mounts=str(mounts),
                         identity=lambda _: (os.getuid(), os.getgid()), build=build)


def test_snapshot_reads_hand_merged_page(setup, tmp_path):
    """Real git: the snapshot reads the page another writer merged into the wiki's remote main."""
    _, _, config, mounts = setup
    role = _role(tmp_path)
    pages = {
        "index.md": "---\nname: Index\ndescription: Shared page\nupdated: 2026-12-27T08:00:00Z\n---\n# Shared\n\nBody.\n",
        "experts/assistant/notes.md": "---\nname: Notes\ndescription: Assistant notes\nupdated: 2026-12-26\n---\nAssistant body.\n",
    }
    remote, commit, committed_at = _git_remote(tmp_path, pages)
    store = _snapshot_store()
    command = _git_snapshot_runner(config, mounts, role, remote)
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["event"], line["outcome"]) == (0, "wiki_snapshot", "uploaded")
    assert line["commit"] == commit and line["pages"] == 2
    [(put, document)] = store.puts
    assert put["Key"] == "checks/wiki/snapshot.json"
    assert document == {
        "schema": 1,
        "commit": commit,
        "committed_at": committed_at,
        "generated_at": "2026-12-27T09:23:00Z",
        "pages": [
            {"path": "experts/assistant/notes.md", "name": "Notes", "description": "Assistant notes",
             "updated": "2026-12-26", "body": "Assistant body.\n"},
            {"path": "index.md", "name": "Index", "description": "Shared page",
             "updated": "2026-12-27T08:00:00Z", "body": "# Shared\n\nBody.\n"},
        ],
    }


@pytest.mark.skipif(__import__("shutil").which("gitleaks") is None, reason="gitleaks not on PATH")
def test_snapshot_scan_refuses_secret(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    secret = "secret-" + "token-1234"
    pages = {"index.md": f"---\nname: Index\n---\n{secret}\n"}
    old = {"schema": 1, "commit": "old", "committed_at": "2026-12-26T08:00:00+00:00",
           "generated_at": "2026-12-26T09:00:00Z", "pages": []}
    store = _snapshot_store(old)
    remote, _, _ = _git_remote(tmp_path, pages)
    command = _git_snapshot_runner(config, mounts, role, remote)
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"], line["pages"]) == (
        1, "refused", "wiki_snapshot_refused", 1)
    assert store.puts == []


def test_snapshot_unchanged_skips(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    old = {"schema": 1, "commit": "c" * 40, "committed_at": "2026-12-27T08:00:00+00:00",
           "generated_at": "2026-12-27T09:00:00Z", "pages": []}
    store = _snapshot_store(old)
    command = _snapshot_runner(config, mounts, role, {"index.md": "---\nname: Index\n---\nBody.\n"},
                               commit="c" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"], line["pages"]) == (
        0, "unchanged", "wiki_snapshot_unchanged", 1)
    assert store.puts == []


def test_snapshot_never_follows_a_page_symlink_out_of_the_checkout(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: Outside\n---\nnot a wiki page\n", encoding="utf-8")
    remote, commit, _ = _git_remote(tmp_path, {}, links={"index.md": str(outside)})
    store = _snapshot_store()
    command = _git_snapshot_runner(config, mounts, role, remote)
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"]) == (0, "uploaded")
    [(_, document)] = store.puts
    assert document["commit"] == commit and document["pages"] == []


def test_snapshot_requires_the_role_scan_rules(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path, rules=False)
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, {"index.md": "---\nname: Index\n---\nBody.\n"},
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"], line["pages"]) == (
        1, "error", "wiki_snapshot_scan_failed", 1)
    assert store.puts == []


@pytest.mark.skipif(__import__("shutil").which("gitleaks") is None, reason="gitleaks not on PATH")
def test_snapshot_scans_a_page_that_starts_like_a_pdf(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    secret = "secret-" + "token-1234"
    remote, _, _ = _git_remote(tmp_path, {"index.md": f"%PDF-1.4\n{secret}\n"})
    store = _snapshot_store()
    command = _git_snapshot_runner(config, mounts, role, remote)
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"]) == (1, "refused", "wiki_snapshot_refused")
    assert store.puts == []


def test_snapshot_fails_when_gitleaks_did_not_read_the_whole_page(tmp_path, monkeypatch):
    from pathlib import Path

    rules = _role(tmp_path) / context.WIKI_SCAN_RULES
    folder = tmp_path / "pages"
    folder.mkdir()
    (folder / "index.md").write_text("wiki page\nsecret\n", encoding="utf-8")
    monkeypatch.setattr(wiki.subprocess, "run",
                        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "", "scanned ~0 bytes (0)"))
    assert wiki.scan(Path(folder), rules) == 2


def test_snapshot_unchanged_old_snapshot_is_not_stale(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    old = {"schema": 1, "commit": "c" * 40, "committed_at": "2026-12-27T04:00:00+00:00",
           "generated_at": "2026-12-27T05:00:00Z", "pages": []}
    store = _snapshot_store(old)
    command = _snapshot_runner(config, mounts, role, {"index.md": "---\nname: Index\n---\nBody.\n"},
                               commit="c" * 40, committed_at="2026-12-27T04:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"], line["pages"]) == (
        0, "unchanged", "wiki_snapshot_unchanged", 1)
    assert store.puts == []


def test_snapshot_publishes_a_freshness_check_that_goes_stale_after_three_hours(setup, tmp_path):
    from krepis.agent_slot.publish_agens_health import load_builder

    _, _, config, mounts = setup
    role = _role(tmp_path)
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, {"index.md": "---\nname: Index\n---\nBody.\n"},
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store, build=load_builder())
    assert (status, line["outcome"]) == (0, "uploaded")
    check = wiki.snapshot_check_id(AGENT)
    assert [put["Key"] for put, _ in store.puts] == [
        "checks/wiki/snapshot.json", f"checks/{check}/latest.json"]
    envelope = store.puts[1][1]
    assert envelope["check_id"] == check and envelope["status"] == "ok"
    assert envelope["valid_until"] == "2026-12-27T12:23:00+00:00"


def test_snapshot_store_read_failure_is_not_treated_as_absent(setup, tmp_path):
    class ClientError(Exception):
        response = {"Error": {"Code": "AccessDenied"}}

    _, _, config, mounts = setup
    role = _role(tmp_path)
    store = _snapshot_store(get_error=ClientError())
    command = _snapshot_runner(config, mounts, role, {"index.md": "---\nname: Index\n---\nBody.\n"},
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"], line["pages"]) == (
        1, "error", "wiki_snapshot_read_failed", 1)
    assert store.puts == []


def test_snapshot_with_no_pages_does_not_publish_a_child_folder(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role,
                               {"archive/index.md": "---\nname: Archived\n---\nArchive body.\n"},
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["pages"]) == (0, "uploaded", 0)
    [(_, document)] = store.puts
    assert document["pages"] == []


def test_snapshot_includes_dot_prefixed_pages(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    pages = {
        ".notes.md": "---\nname: Root notes\n---\nRoot.\n",
        "experts/assistant/.notes.md": "---\nname: Assistant notes\n---\nAssistant.\n",
    }
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, pages,
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["pages"]) == (0, "uploaded", 2)
    [(_, document)] = store.puts
    assert [page["path"] for page in document["pages"]] == [
        ".notes.md", "experts/assistant/.notes.md"]


def test_snapshot_front_matter_keeps_indented_delimiters_and_boolean_words(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    pages = {
        "index.md": "---\nname: On\ndescription: |\n  First\n  ---\n  Second\n---\nBody.\n",
        "experts/assistant/flag.md": "---\nname: No\ndescription: Off\nupdated: yes\n---\nFlag.\n",
    }
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, pages,
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["pages"]) == (0, "uploaded", 2)
    [(_, document)] = store.puts
    flag, index = document["pages"]
    assert index["name"] == "On"
    assert index["description"] == "First\n---\nSecond\n"
    assert index["body"] == "Body.\n"
    assert (flag["name"], flag["description"], flag["updated"], flag["body"]) == (
        "No", "Off", "yes", "Flag.\n")


def test_snapshot_front_matter_keeps_numeric_words_as_written(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    pages = {"index.md": "---\nname: 0012\ndescription: 1:30\n---\nBody.\n"}
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, pages,
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"]) == (0, "uploaded")
    [(_, document)] = store.puts
    assert document["pages"][0]["name"] == "0012"
    assert document["pages"][0]["description"] == "1:30"


@pytest.mark.skipif(__import__("shutil").which("gitleaks") is None, reason="gitleaks not on PATH")
def test_snapshot_scans_exported_metadata(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    pages = {"index.md": '---\nname: "secret-\\x74oken-1234"\n---\nBody.\n'}
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, pages,
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"]) == (1, "refused", "wiki_snapshot_refused")
    assert store.puts == []


@pytest.mark.skipif(__import__("shutil").which("gitleaks") is None, reason="gitleaks not on PATH")
def test_snapshot_scans_page_paths(setup, tmp_path):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    pages = {"secret-token-1234.md": "---\nname: Harmless\n---\nBody.\n"}
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, pages,
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"]) == (1, "refused", "wiki_snapshot_refused")
    assert store.puts == []


def test_snapshot_page_listing_error_fails_instead_of_uploading_empty(setup, tmp_path, monkeypatch):
    _, _, config, mounts = setup
    role = _role(tmp_path)
    store = _snapshot_store()
    command = _snapshot_runner(config, mounts, role, {"index.md": "---\nname: Index\n---\nBody.\n"},
                               commit="a" * 40, committed_at="2026-12-27T08:00:00+00:00")
    monkeypatch.setattr(wiki, "_page_files", lambda root: (_ for _ in ()).throw(PermissionError("denied")))
    status, line = _go_snapshot(setup, tmp_path, command, store)
    assert (status, line["outcome"], line["reason"]) == (1, "error", "wiki_snapshot_page_failed")
    assert store.puts == []


def test_snapshot_unchanged_retries_a_missing_freshness_envelope(setup, tmp_path):
    from krepis.agent_slot.publish_agens_health import load_builder

    _, _, config, mounts = setup
    role = _role(tmp_path)
    old = {"schema": 1, "commit": "c" * 40, "committed_at": "2026-12-27T08:00:00+00:00",
           "generated_at": "2026-12-27T09:00:00Z", "pages": []}
    store = _snapshot_store(old)
    command = _snapshot_runner(config, mounts, role, {"index.md": "---\nname: Index\n---\nBody.\n"},
                               commit="c" * 40, committed_at="2026-12-27T08:00:00+00:00")
    status, line = _go_snapshot(setup, tmp_path, command, store, build=load_builder())
    assert (status, line["outcome"], line["reason"]) == (0, "unchanged", "wiki_snapshot_unchanged")
    [(put, envelope)] = store.puts
    assert put["Key"] == f"checks/{wiki.snapshot_check_id(AGENT)}/latest.json"
    assert envelope["ran_at"] == "2026-12-27T09:00:00+00:00"
    assert envelope["valid_until"] == "2026-12-27T12:00:00+00:00"


def test_snapshot_check_id_avoids_configured_check_ids(setup):
    _, deployment, _, _ = setup
    from krepis.agent_slot.settings import HealthPublishSettings

    base = wiki.snapshot_check_id(AGENT)
    health = HealthPublishSettings(check_id=base, label="Health", cadence_minutes=60, stale_after_s=60,
                                   record_key="r", details_key="d", metrics_outbox="m",
                                   run_id_prefix="x", run_key="k", run_name="n", run_source="s")
    colliding = deployment.model_copy(update={"health_publish": health})
    assert wiki.snapshot_check_id(AGENT, colliding) != base


def test_snapshot_scanner_uses_system_path_when_unit_path_is_narrow(monkeypatch):
    import shutil

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    found = shutil.which("gitleaks", path="/usr/bin:/bin:/usr/local/bin")
    if found is not None:
        assert wiki._gitleaks() == found


def test_snapshot_fails_when_scan_times_out(tmp_path, monkeypatch):
    from pathlib import Path

    rules = _role(tmp_path) / context.WIKI_SCAN_RULES
    folder = tmp_path / "pages"
    folder.mkdir()
    (folder / "index.md").write_text("wiki page\n", encoding="utf-8")

    def timeout(*args, **kwargs):
        assert kwargs.get("timeout") == wiki.SCAN_TIMEOUT_S
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(wiki.subprocess, "run", timeout)
    assert wiki.scan(Path(folder), rules) == 2


def test_the_snapshot_step_runs_before_the_wiki_run_and_cannot_block_it():
    units = dict(render.wiki_units(53, agent=AGENT, python="/usr/bin/python3", config="--config /etc/x.yaml",
                                   path="PATH=/usr/bin", failure_page="/usr/bin/page", registry="/etc/r",
                                   limits=Memory(high="96M", max="128M"), snapshot=True))
    service = units[f"agent-wiki-{AGENT}.service"]
    lines = service.splitlines()
    snapshot_index = next(i for i, line in enumerate(lines) if "--snapshot" in line)
    ordinary_index = next(i for i, line in enumerate(lines)
                          if line == f"ExecStart=/usr/bin/python3 -m krepis.agent_slot.wiki --config /etc/x.yaml "
                                     f"--agent {AGENT}")
    assert lines[snapshot_index].startswith("ExecStart=-")
    assert snapshot_index < ordinary_index
