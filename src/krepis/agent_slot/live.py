"""Podman and systemd adapter for health-gated promotion of the pinned, signed agent image."""
from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from shlex import join
from typing import cast

from krepis.strict_config import json_document

from . import context, job, lead_run, network, secret_files, slot, swap
from . import image as signed
from .image import Release, present
from .settings import ImagePin, Settings
from .settings import LiveSettings as LiveSettings


def _checked(run: slot.Runner, argv: list[str], timeout: float = 60) -> str:
    proc = run(argv, timeout=timeout)
    if proc.returncode:
        raise swap.Refused(f"{argv[0]} {argv[1]} exited {proc.returncode}")
    return proc.stdout.strip()


def object_file(path: Path) -> dict[str, object]:
    try:
        value: object = json_document(path.read_text())
    except (OSError, ValueError):
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def ensure_image(record: dict[str, object], run: slot.Runner, *, settings: Settings, ref: str) -> None:
    """Verify that the benched image is present locally at the recorded digest (`Pull=never`)."""
    if not present(run, podman=settings.podman, reference=ref):
        raise swap.Refused("slot image is not local")
    digest = _checked(run, [settings.podman, "image", "inspect", "--format", "{{.Digest}}", ref])
    if digest != record["image_digest"]:
        raise swap.Refused("local image does not match the slot digest")


def process_health(path: Path, *, since: float, now: float, failed_before: int, freshness: int) -> str | None:
    row = object_file(path)
    at = row.get("updated")
    # Readings a shared dependency's restart can cause, or a slow start, are judged by how long they last (swap).
    if not isinstance(at, (float, int)) or at < since or now - at > freshness:
        return swap.Transient("no fresh health from candidate")
    if row.get("recovery_fenced"):
        return "candidate recovery is fenced"
    if row.get("connected") is not True:
        return swap.Transient("candidate disconnected")
    if row.get("inference_available") is not True:
        return swap.Transient("candidate inference unavailable")
    jobs = cast(dict[str, object], row.get("jobs") or {})
    failed = jobs.get("failed")
    if not isinstance(failed, int):
        return "candidate job counters missing"
    if failed > failed_before:
        return "candidate failed a live job"
    return None


def hook_command(python: str, module: str, *args: str) -> str:
    return join((python, "-I", "-m", f"krepis.agent_slot.{module}", *args))


#: The image hook's worst case (verify, then pull, by their own timeouts) plus the container's start.
# cosign version, two cosign checks, the pull, two presence checks, then the container start.
START_TIMEOUT_S = 2 * signed.VERIFY_TIMEOUT_S + signed.PULL_TIMEOUT_S + 4 * 60
#: How long the agent has after SIGTERM to end its running requests with a notice before podman kills it, and
#: systemd's own stop bound above that plus the secret cleanup. 12-27: systemd's 5 s fell under podman's default 10 s,
#: so every promotion recorded the old unit as failed ("State 'stop-sigterm' timed out") and could page.
STOP_TIMEOUT_S = 30
UNIT_STOP_TIMEOUT_S = STOP_TIMEOUT_S + 15


def userns_line(container_uid: int, container_gid: int, uid: int, gid: int) -> str:
    return f"UserNS=auto:uidmapping={container_uid}:{uid}:1,gidmapping={container_gid}:{gid}:1"


_USERNS = re.compile(r"auto:uidmapping=(\d+):(\d+):1,gidmapping=(\d+):(\d+):1")


def _userns_entries(unit: str) -> list[tuple[int, int, int, str]]:
    """The `UserNS` entries in the unit's `[Container]` section: line index, value span and value."""
    entries: list[tuple[int, int, int, str]] = []
    section = ""
    for index, raw in enumerate(unit.splitlines(keepends=True)):
        body = raw.rstrip("\r\n")
        stripped = body.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue
        if section != "Container" or not stripped or stripped.startswith(("#", ";")):
            continue
        match = re.match(r"^([ \t]*UserNS[ \t]*=[ \t]*)(.*?)([ \t]*)$", body)
        if match is None:
            continue
        value = match.group(2)
        start = len(match.group(1))
        entries.append((index, start, start + len(value), value))
    return entries


def _unit_userns(unit: str) -> tuple[int, int, int, int]:
    entries = _userns_entries(unit)
    if not entries:
        raise swap.Refused("release unit has no UserNS mapping")
    if len(entries) != 1:
        raise swap.Refused("release unit has more than one UserNS line")
    match = _USERNS.fullmatch(entries[0][3])
    if match is None:
        raise swap.Refused("release unit has an unsupported UserNS mapping")
    try:
        container_uid, uid, container_gid, gid = (int(part) for part in match.groups())
    except (ValueError, OverflowError):
        raise swap.Refused("release unit has an unsupported UserNS mapping") from None
    if max(container_uid, container_gid, uid, gid) > 4294967295:
        raise swap.Refused("release unit has an unsupported UserNS mapping")
    return container_uid, container_gid, uid, gid


def _replace_userns(unit: str, line: str) -> str:
    entries = _userns_entries(unit)
    if len(entries) != 1:
        raise swap.Refused("release unit has no unique UserNS line")
    index, start, end, _value = entries[0]
    lines = unit.splitlines(keepends=True)
    raw = lines[index]
    body = raw.rstrip("\r\n")
    ending = raw[len(body):]
    value = line.removeprefix("UserNS=")
    lines[index] = body[:start] + value + body[end:] + ending
    return "".join(lines)


def _read_release_json(path: Path) -> dict[str, object] | None:
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise swap.Refused(f"unreadable release file {path.name}") from None
    try:
        value: object = json_document(text)
    except (ValueError, RecursionError):
        raise swap.Refused(f"unreadable release file {path.name}") from None
    if not isinstance(value, dict):
        raise swap.Refused(f"unreadable release file {path.name}")
    return cast(dict[str, object], value)


def _valid_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _validate_secrets(row: dict[str, object]) -> None:
    if not all(_valid_text(row.get(key)) for key in ("dir", "region", "mount")):
        raise swap.Refused("release secrets.json is invalid")
    if not all(_valid_int(row.get(key)) for key in ("uid", "gid")):
        raise swap.Refused("release secrets.json is invalid")
    parameters = row.get("parameters")
    if not isinstance(parameters, dict) or not all(
            isinstance(name, str) and secret_files.TARGET.fullmatch(name) and _valid_text(parameter)
            for name, parameter in cast(dict[object, object], parameters).items()):
        raise swap.Refused("release secrets.json is invalid")


def _validate_image(row: dict[str, object]) -> None:
    if not all(_valid_text(row.get(key)) for key in ("podman", "cosign", "cache")):
        raise swap.Refused("release image.json is invalid")
    try:
        _ = ImagePin.model_validate(row.get("pin"))
    except (ValueError, TypeError):
        raise swap.Refused("release image.json is invalid") from None
    if "account" in row:
        account = row["account"]
        if not isinstance(account, dict):
            raise swap.Refused("release image.json has an invalid account")
        fields = cast(dict[str, object], account)
        if not _valid_text(fields.get("name")) or not all(
                _valid_int(fields.get(key)) for key in ("uid", "gid")):
            raise swap.Refused("release image.json has an invalid account")


def _release_updates(release_dir: Path, unit: str, uid: int, gid: int, account: str
                     ) -> tuple[str, dict[str, object] | None, dict[str, object] | None]:
    """The release files changed to today's account numbers, leaving unchanged or absent ones out."""
    new_unit = unit
    container_uid, container_gid, old_uid, old_gid = _unit_userns(unit)
    if old_uid != uid or old_gid != gid:
        new_unit = _replace_userns(unit, userns_line(container_uid, container_gid, uid, gid))
    secrets = _read_release_json(release_dir / "secrets.json")
    new_secrets = None
    if secrets is not None:
        _validate_secrets(secrets)
        if secrets.get("uid") != uid or secrets.get("gid") != gid:
            new_secrets = {**secrets, "uid": uid, "gid": gid}
    image = _read_release_json(release_dir / "image.json")
    new_image = None
    if image is not None:
        _validate_image(image)
        if "account" in image:
            fields = cast(dict[str, object], image["account"])
            if fields.get("name") != account or fields.get("uid") != uid or fields.get("gid") != gid:
                new_image = {**image, "account": {**fields, "name": account, "uid": uid, "gid": gid}}
    return new_unit, new_secrets, new_image


def quadlet(image: str, *, uid: int, gid: int, memory_max: int,
            tasks_max: int, config: Path, role: Path, deployment: LiveSettings, umount: str,
            image_spec: Path, refs: Path | None = None, targets: list[str] | None = None,
            proc_unmask: tuple[str, ...] = ()) -> str:
    """The live unit: the image by digest only, its config and role mounted read-only.

    It starts at boot (Quadlet's generator honours `[Install]`) and restarts after any exit.
    RestartSec x StartLimitBurst exceeds StartLimitIntervalSec, so automatic restarts alone never
    reach systemd's start-limit-hit, after which Restart= no longer applies. Before each start the
    image hook restores a pruned image, verified, so `Pull=never` never runs an unverified one;
    TimeoutStartSec covers that hook's pull and verify timeouts.

    The container joins Podman's default bridge network, so its loopback is its own. The guard unit's
    host firewall table denies it the host's own addresses and the metadata service; that covers every
    process in the container, the agent and any sandbox it starts. The unit is bound to the guard
    (`BindsTo=`): it does not start without it, and stops or restarts with it."""
    name, _, digest = image.rpartition("@")
    if not re.fullmatch(r"[^\s@]+", name) or not swap.DIGEST.fullmatch(digest) or memory_max <= 0 or tasks_max <= 0:
        raise swap.Refused("invalid image digest or qualified service limits")
    # The manifest's own /proc paths (slot.PROC_UNMASKABLE), the same ones its bench ran with.
    unmask = f"Unmask={':'.join(proc_unmask)}\n" if proc_unmask else ""
    bindings = ""
    stage = f"ExecStartPre={hook_command(deployment.python, 'image', 'ensure', str(image_spec))}\n"
    if refs is not None and targets:
        bindings = f"Volume={deployment.credential_dir}:{secret_files.MOUNT}:ro\n" + "".join(
            f"Environment={k}={v}\n" for k, v in secret_files.file_bindings(targets).items())
        start = hook_command(deployment.python, "secret_files", "write", str(refs))
        stop = hook_command(deployment.python, "secret_files", "remove", deployment.credential_dir, umount)
        stage += f"ExecStartPre={start}\nExecStopPost=-{stop}\n"
    return f"""[Unit]
Description={deployment.description}
After=network-online.target {network.GUARD_UNIT}
Wants=network-online.target
BindsTo={network.GUARD_UNIT}
StartLimitIntervalSec=300
StartLimitBurst=20

[Container]
Image={image}
Pull=never
ContainerName={deployment.container_name}
{userns_line(deployment.image_uid, deployment.image_uid, uid, gid)}
ReadOnly=true
NoNewPrivileges=true
DropCapability=all
{unmask}Network={network.BRIDGE}
# The container's output is the unit's own (systemd's journal), whatever the host's default log driver: a file driver
# would keep it from the journal and from any shipper that reads it. Passthrough needs no podman build tag.
LogDriver=passthrough
StopTimeout={STOP_TIMEOUT_S}
Volume={Path(deployment.state).parent}:{Path(deployment.state).parent}:rw
Volume={config}:{deployment.config_target}:ro
Volume={role}:{slot.ROLE_DIR}:ro
{bindings}
[Service]
{stage}Restart=always
RestartSec=30
TimeoutStartSec={START_TIMEOUT_S}
TimeoutStopSec={UNIT_STOP_TIMEOUT_S}
MemoryMax={memory_max}
TasksMax={tasks_max}
UMask=0077

[Install]
WantedBy=multi-user.target
"""


def atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    except BaseException:
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


#: Marks a release's staged job timers as installed and enabled; a repair interrupted before this
#: file is written is completed by the next ensure_running.
LIVE_TIMERS_STATE = "live-timers.json"


def _write_text(path: Path, text: str) -> None:
    try:
        atomic_text(path, text)
    except (OSError, ValueError) as error:
        raise swap.Refused(f"cannot write live file ({type(error).__name__})") from None


def _write_json(path: Path, row: dict[str, object]) -> None:
    try:
        swap.atomic_json(path, row)
    except (OSError, TypeError, ValueError, RecursionError) as error:
        raise swap.Refused(f"cannot write live file ({type(error).__name__})") from None


def _remove_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        raise swap.Refused(f"cannot remove live file ({type(error).__name__})") from None


def _read_timers(release_dir: Path) -> dict[str, str]:
    timers_dir = release_dir / "jobs"
    try:
        return {path.name: path.read_text() for path in sorted(timers_dir.glob("*.timer"))}
    except (OSError, ValueError) as error:
        raise swap.Refused(f"unreadable release job timers ({type(error).__name__})") from None


def never_installed(root: Path, deployment: LiveSettings) -> bool:
    """Whether no release was ever promoted or pending under `root` and no unit of the agent exists: it is set up
    here but was never switched on, so nothing is expected to run."""
    state = swap.read_pointer(root)
    if state.get("current") is not None or state.get("pending"):
        return False
    return not any(path.exists() for path in (Path(deployment.bundle_unit), Path(deployment.quadlet_path),
                                              root / "bundle-unit.service"))


def preserve_bundle(root: Path, unit: Path) -> None:
    """Snapshot the immediately previous bundle on every bundle-owned migration."""
    state = swap.read_pointer(root)
    backup = root / "bundle-unit.service"
    if state.get("current") is None and not state.get("pending"):
        if not unit.is_file():
            raise swap.Refused("original bundle unit is missing")
        atomic_text(backup, unit.read_text())
    elif not backup.is_file():
        raise swap.Refused("retained bundle rollback unit is missing")


def committed_hold(repo: Path, commit: object, *, ref: str, path: str, run: slot.Runner = slot.run_command) -> bool:
    """Both the newest fetched main and the passed candidate can freeze promotion."""
    refs = [ref]
    if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit):
        refs.append(commit)
    for ref in refs:
        found = _checked(run, ["git", "-C", str(repo), "ls-tree", "--name-only",
                               ref, "--", path])
        if found:
            return True
    return False


def backup_state(source: Path, destination: Path, required_tables: tuple[str, ...]) -> None:
    """Validate and copy an existing SQLite database without modifying it."""
    if not source.is_file():
        raise ValueError("existing state database required")
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not set(required_tables).issubset(tables):
            raise ValueError("unrecognized state database schema")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("source integrity failed")
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with closing(sqlite3.connect(destination)) as target:
                db.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("backup integrity failed")
        except Exception:
            destination.unlink(missing_ok=True)
            raise


class BoxRuntime:
    def __init__(self, root: Path, repo: Path, *, agent: str, settings: Settings,
                 deployment: LiveSettings, run: slot.Runner = slot.run_command) -> None:
        self.root, self.repo, self.run = root, repo, run
        self.agent, self.settings, self.deployment = agent, settings, deployment
        self.health_path = Path(deployment.state + ".health.json")
        self.failed_before = 0
        #: The slot's verification cache: a digest it verified is not verified again.
        self.verified = Path(settings.state_root) / agent / "verified"

    def _identity(self) -> pwd.struct_passwd:
        try:
            return pwd.getpwnam(self.deployment.account)
        except KeyError:
            raise swap.Refused("the agent's account does not exist on this host") from None

    def prepare(self, record: dict[str, object], release: Release) -> None:
        """Stage `<root>/rel-<inputs>/`: the config, the role and the unit, from the slot's commit
        and the release deployed now; refused unless they hash to the benched inputs."""
        if not Path(self.deployment.generator).is_file():
            raise swap.Refused("pinned Quadlet generator is not installed")
        first = self.first_install()
        image = str(record["image"])
        context.require_release(self.repo, str(record["ops_sha"]), self.settings.config_folder, release.id)
        defaults = context.shared_defaults(self.settings.layout, self.settings.config_folder,
                                           directory=release.directory, source=(self.repo, release.id))
        ensure_image(record, self.run, settings=self.settings, ref=image)
        image_dir = swap.release_dir(self.root, f"rel:{record['inputs_sha256']}")
        image_dir.mkdir(exist_ok=True)
        staged = image_dir / "ctx"
        for old in (staged, image_dir / "role"):
            if old.exists():
                shutil.rmtree(old)
        inputs = context.stage(self.repo, str(record["ops_sha"]), self.agent, staged, self.settings.layout,
                               role=release.role, digest=str(record["image_digest"]), defaults=defaults)
        if inputs["agent_inputs_sha256"] != record["inputs_sha256"]:
            raise swap.Refused("slot inputs differ from the candidate source")
        config = context.config_document((staged / "config.json").read_bytes())
        role = image_dir / "role"
        os.replace(staged / "role", role)
        shutil.rmtree(staged)
        manifest = slot.slot_manifest(self.repo, str(record["ops_sha"]), self.agent, self.settings.layout, defaults)
        if not isinstance(config.get("health_path"), str):
            raise swap.Refused("candidate config has no health_path")
        self.health_path = Path(cast(str, config["health_path"]))
        jobs = cast(dict[str, object], object_file(self.health_path).get("jobs") or {})
        self.failed_before = int(cast(int, jobs.get("failed") or 0))
        try:
            config = slot.pin_role(config, role)
        except ValueError as error:
            raise swap.Refused(str(error)) from None
        _write_json(image_dir / "config.json", config)
        self._stage_timers(image_dir, manifest.jobs)
        # The bind-mounted config has no secrets. The mapped user must be able to read it.
        (image_dir / "config.json").chmod(0o644)
        memory_max, tasks_max = self._limits(first)
        identity = self._identity()
        parameter_refs = {**manifest.secrets, **manifest.live_secrets}
        # Names only: the unit's ExecStartPre reads the values from SSM onto a ramfs.
        refs = image_dir / "secrets.json"
        _write_json(refs, {"dir": self.deployment.credential_dir, "uid": identity.pw_uid, "gid": identity.pw_gid,
                           "region": self.settings.region, "mount": self.settings.mount,
                           "parameters": parameter_refs})
        spec = image_dir / "image.json"
        _write_json(spec, signed.ensure_spec(release.pin, podman=self.settings.podman,
                                            cosign=self.settings.cosign, cache=self.verified,
                                            account=self.deployment.account,
                                            uid=identity.pw_uid, gid=identity.pw_gid))
        content = quadlet(image, uid=identity.pw_uid, gid=identity.pw_gid,
                          memory_max=memory_max, tasks_max=tasks_max,
                          config=image_dir / "config.json", role=role,
                          deployment=self.deployment, umount=self.settings.umount, image_spec=spec, refs=refs, targets=list(parameter_refs),
                          proc_unmask=manifest.proc_unmask)
        _write_text(image_dir / Path(self.deployment.quadlet_path).name, content)
        self._back_up(image_dir, first)

    def _stage_timers(self, image_dir: Path, jobs: dict[str, context.LiveJob]) -> None:
        """Recreate the `jobs` folder and write one timer for each job, checking each calendar before it writes."""
        timers = image_dir / "jobs"
        if timers.exists():
            shutil.rmtree(timers)
        timers.mkdir()
        for name, entry in jobs.items():
            # Checked here, before the live unit stops: activation's `enable` would refuse it after.
            if refusal := job.calendar_refusal(self.run, entry.calendar, daily=entry.rows is None):
                raise swap.Refused(refusal)
            _write_text(timers / job.timer_name(self.agent, name), job.timer(self.agent, name, entry))

    def _limits(self, first: bool) -> tuple[int, int]:
        """The declared limits, or those read from the running unit; a first install with neither is refused."""
        if self.deployment.limits is not None:
            return self.deployment.limits.memory_max, self.deployment.limits.tasks_max
        if first:
            raise swap.Refused("a first install needs live.limits: there is no running unit to take them from")
        caps = _checked(self.run, ["systemctl", "show", self.deployment.unit,
                                  "--property=MemoryMax,TasksMax"]).splitlines()
        limits = dict(line.split("=", 1) for line in caps if "=" in line)
        return int(limits["MemoryMax"]), int(limits["TasksMax"])

    def _back_up(self, image_dir: Path, first: bool) -> None:
        """Preserve the previous bundle and copy the state database into the staged directory."""
        bundle, retained = Path(self.deployment.bundle_unit), self.root / "bundle-unit.service"
        # An agent that began with a first install never had a bundle: once it has a current release and neither
        # unit exists, there is nothing to preserve. Without a current release a missing bundle still refuses.
        never_bundled = swap.read_pointer(self.root).get("current") is not None and not bundle.exists() \
            and not retained.exists()
        if not first and not never_bundled:
            preserve_bundle(self.root, bundle)
        if not first:
            backup_state(Path(self.deployment.state), image_dir / "before.db", self.deployment.state_tables)
        elif Path(self.deployment.state).exists():
            # Left by an earlier first install that was taken off again; it may have stopped before its tables.
            # No release was ever kept, so a copy that cannot be made is no reason to refuse the next try.
            try:
                backup_state(Path(self.deployment.state), image_dir / "before.db", self.deployment.state_tables)
            except (ValueError, sqlite3.Error) as error:
                print(json.dumps({"event": "agent_first_install_backup", "outcome": "skipped",
                                  "reason": type(error).__name__}))

    def first_install(self) -> bool:
        """Whether the agent has never run here: no promoted release, and no unit of any kind. Its state folder must
        already exist (the host creates it, owned by the agent's account), because the unit mounts it."""
        if not never_installed(self.root, self.deployment):
            return False
        if not Path(self.deployment.state).parent.is_dir():
            raise swap.Refused("a first install needs the agent's state folder, owned by its account")
        return True

    def activate(self, release: str | None) -> None:
        self._activate(release, None)

    def _activate(self, release: str | None, identity: pwd.struct_passwd | None) -> None:
        source = (self.root / "bundle-unit.service" if release is None else
                  swap.release_dir(self.root, release) / Path(self.deployment.quadlet_path).name)
        if release is None and not source.exists() and not Path(self.deployment.bundle_unit).exists():
            # No retained bundle and no bundle unit: nothing ran before this agent's first release (a first install,
            # see `first_install`), so going back means taking the agent off again, never keeping a failed candidate.
            self._remove()
            return
        # Read the unit before stopping anything: a release without one must leave the running unit alone.
        try:
            unit = source.read_text()
        except FileNotFoundError:
            raise swap.UnitMissing(f"no unit file {source.name} for {release or 'the retained bundle'}") from None
        except (OSError, ValueError):
            raise swap.Refused(f"unreadable unit file {source.name}") from None
        release_dir = None if release is None else swap.release_dir(self.root, release)
        new_unit, new_secrets, new_image = unit, None, None
        if release_dir is not None:
            if identity is None:
                identity = self._identity()
            new_unit, new_secrets, new_image = _release_updates(
                release_dir, unit, identity.pw_uid, identity.pw_gid, self.deployment.account)
        # The retained bundle has no jobs; a release's timers are those it staged.
        timers = {} if release_dir is None else _read_timers(release_dir)
        installed = Path(self.deployment.job_timer_dir)
        try:
            stale = sorted(path for path in installed.glob(job.timer_name(self.agent, "*")) if path.name not in timers)
        except OSError as error:
            raise swap.Refused(f"unreadable installed job timers ({type(error).__name__})") from None
        if stale:
            _checked(self.run, ["systemctl", "disable", "--now", *(path.name for path in stale)])
        for path in stale:
            _remove_file(path)
        self._stop()
        if release is None:
            _write_text(Path(self.deployment.bundle_unit), unit)
            _remove_file(Path(self.deployment.quadlet_path))
        else:
            assert release_dir is not None
            if new_secrets is not None:
                _write_json(release_dir / "secrets.json", new_secrets)
            if new_image is not None:
                _write_json(release_dir / "image.json", new_image)
            if new_unit != unit:
                _write_text(source, new_unit)
            _write_text(Path(self.deployment.quadlet_path), new_unit)
            _remove_file(Path(self.deployment.bundle_unit))
        for name, text in timers.items():
            _write_text(installed / name, text)
        _checked(self.run, ["systemctl", "daemon-reload"])
        self._start()
        if timers:
            _checked(self.run, ["systemctl", "enable", "--now", *sorted(timers)])
        if release is None:
            _remove_file(self.root / LIVE_TIMERS_STATE)
        else:
            _write_json(self.root / LIVE_TIMERS_STATE, {"release": release, "timers": sorted(timers)})

    def _stop(self) -> None:
        # systemctl(1) exits 5 for a unit that is not loaded: a first install has no unit to stop yet.
        # Above the unit's own stop bound, so a slow but normal stop is never cut off here.
        proc = self.run(["systemctl", "stop", self.deployment.unit], timeout=UNIT_STOP_TIMEOUT_S + 15)
        if proc.returncode not in (0, 5):
            raise swap.Refused(f"systemctl stop exited {proc.returncode}")

    def _remove(self) -> None:
        installed = Path(self.deployment.job_timer_dir)
        timers = sorted(installed.glob(job.timer_name(self.agent, "*")))
        if timers:
            _checked(self.run, ["systemctl", "disable", "--now", *(path.name for path in timers)])
        for path in timers:
            _remove_file(path)
        self._stop()
        _remove_file(Path(self.deployment.quadlet_path))
        _checked(self.run, ["systemctl", "daemon-reload"])
        # Best effort: systemd keeps listing a removed unit that failed, which would read as a live failure.
        _ = self.run(["systemctl", "reset-failed", self.deployment.unit], timeout=60)

    def _start(self) -> None:
        # daemon-reload can unload the stopped unit. ResetFailedUnit deliberately
        # does not load units, so resetting an inactive/unloaded one fails before start.
        if self.run(["systemctl", "is-failed", "--quiet", self.deployment.unit], timeout=60).returncode == 0:
            _checked(self.run, ["systemctl", "reset-failed", self.deployment.unit])
        # `systemctl start` waits for ExecStartPre, which may restore a pruned image, so wait
        # past the unit's own TimeoutStartSec: systemd, not this call, decides the start failed.
        _checked(self.run, ["systemctl", "start", self.deployment.unit], timeout=START_TIMEOUT_S + 60)

    def _active(self) -> bool:
        return self.run(["systemctl", "is-active", "--quiet", self.deployment.unit], timeout=60).returncode == 0

    def leads_running(self) -> int:
        """This agent's lead run units that are starting, running or stopping: each runs inside the live container.
        Refused when systemd cannot list them, so an unknown never counts as idle."""
        pattern = lead_run.unit(self.agent, "*")
        try:
            listed = _checked(self.run, ["systemctl", "list-units", "--all", "--plain", "--no-legend",
                                         "--state=activating,active,deactivating", pattern])
            # A run the dispatcher just started with --no-block can still be a queued start job, not yet activating.
            queued = _checked(self.run, ["systemctl", "list-jobs", "--plain", "--no-legend", pattern])
        except subprocess.TimeoutExpired:
            raise swap.Refused("lead_units_unread") from None
        units = {line.split()[0] for line in listed.splitlines() if line.strip()}
        units |= {line.split()[1] for line in queued.splitlines() if len(line.split()) > 1}
        return len(units)

    def _timers_current(self, release: str, timers: dict[str, str]) -> bool:
        installed = Path(self.deployment.job_timer_dir)
        try:
            names = {path.name for path in installed.glob(job.timer_name(self.agent, "*"))}
            if names != set(timers):
                return False
            for name, text in timers.items():
                if (installed / name).read_text() != text:
                    return False
        except (OSError, ValueError):
            return False
        try:
            marker = json_document((self.root / LIVE_TIMERS_STATE).read_text())
        except (OSError, ValueError, RecursionError):
            return False
        return marker == {"release": release, "timers": sorted(timers)}

    def ensure_running(self, pin: ImagePin) -> str | None:
        """The repair made to keep the live release running (a reason code), or None when its image
        is local and its unit active. Refused with a reason code when it cannot be repaired."""
        try:
            restored = signed.ensure(self.run, pin, podman=self.settings.podman, cosign=self.settings.cosign,
                                     cache=self.verified, runner_version=slot.runner_version())
        except signed.ImageRefused as refused:
            raise swap.Refused(refused.code) from None
        release = cast("str | None", swap.read_pointer(self.root).get("current"))
        installed_path = Path(self.deployment.quadlet_path)
        try:
            installed = installed_path.read_text()
        except FileNotFoundError:
            installed = None
        except (OSError, ValueError):
            raise swap.Refused(swap.LIVE_UNIT_NOT_RUNNING) from None
        restore_unit = release is not None and installed is None
        identity = None
        if release is not None and installed is not None:
            identity = self._identity()
            release_dir = swap.release_dir(self.root, release)
            try:
                installed_new, secrets, image = _release_updates(
                    release_dir, installed, identity.pw_uid, identity.pw_gid, self.deployment.account)
                restore_unit = installed_new != installed or secrets is not None or image is not None
                if not restore_unit:
                    try:
                        source = (release_dir / installed_path.name).read_text()
                    except (OSError, ValueError):
                        restore_unit = True
                    else:
                        source_new, source_secrets, source_image = _release_updates(
                            release_dir, source, identity.pw_uid, identity.pw_gid, self.deployment.account)
                        restore_unit = (source_new != source or source_secrets is not None
                                        or source_image is not None)
                if not restore_unit:
                    timers = _read_timers(release_dir)
                    restore_unit = not self._timers_current(release, timers)
            except swap.Refused:
                restore_unit = True
        if self._active() and not restore_unit:
            return swap.LIVE_IMAGE_RESTORED if restored else None
        # `root` can reach a new machine without the unit files, which live in /etc: write them again from the release.
        try:
            with swap.leads_lock(self.root, shared=False):
                if release is not None:
                    waiting = swap.lead_wait(self.root, self, release, time.time(), lead_run.UNIT_LIMIT_S)
                    if waiting is not None:
                        raise swap.Refused(swap.LEAD_RUNNING)
                if restore_unit:
                    self._activate(release, identity)
                else:
                    if installed is not None:
                        _checked(self.run, ["systemctl", "daemon-reload"])
                    self._start()
        except swap.Refused as error:
            if str(error) in ("the agent's account does not exist on this host", swap.LEAD_RUNNING):
                raise
            raise swap.Refused(swap.LIVE_UNIT_NOT_RUNNING) from None
        except subprocess.TimeoutExpired:
            raise swap.Refused(swap.LIVE_UNIT_NOT_RUNNING) from None
        if not self._active():
            raise swap.Refused(swap.LIVE_UNIT_NOT_RUNNING)
        return swap.LIVE_UNIT_RESTORED if restore_unit else swap.LIVE_UNIT_RESTARTED

    def health(self, since: float) -> str | None:
        status = _checked(self.run, ["systemctl", "show", self.deployment.unit,
                                    "--property=ActiveState,SubState,Result,NRestarts"])
        row = dict(line.split("=", 1) for line in status.splitlines() if "=" in line)
        if row.get("ActiveState") != "active" or row.get("SubState") != "running":
            return "candidate unit is not running"
        if row.get("NRestarts") != "0" or row.get("Result") != "success":
            return "candidate unit crashed or restarted"
        return process_health(self.health_path, since=since, now=time.time(),
                              failed_before=self.failed_before, freshness=self.deployment.health_fresh_seconds)
