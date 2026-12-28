"""Publish an agent's saved reports every hour and consolidate its wiki notes once a night (live `wiki`), with the
push key never beside the model.

The rendered `agent-wiki-<agent>.service` runs this on its hourly timer. Consolidation runs only in the hour
`wiki.hour_utc`; the other hours publish reports, and an hour with neither (no `reports` in the Agens config) starts
no container. Agens's `wiki consolidate` calls the model, then
scans, commits and pushes. Two bare repositories stand between it and the wiki's remote:

* the **key repository**, `<wiki.key_repo>/wiki.git` on the host, outside every folder the live container mounts.
  Only the key steps write it, so its hooks and config are the host's. The model step sees it read-only.
* the **mirror**, `<state folder>/wiki.git`, the upstream of Agens's working copy. The model step writes it.
  The key steps never run git in it: they only fetch from it, and git's local fetch runs no hook of the source
  repository and ignores its `uploadpack.packObjectsHook` (protected configuration).

One run makes up to four short-lived containers from the live image, in order:

1. `sync` (git only, deploy key, key repository only): on the first run, or after a clone that never finished, it
   clones the key repository into a temporary folder and renames it into place. Every run fetches the remote's main
   and fast-forwards to it, unless the key repository holds commits the remote lacks (last night's, pushed in step 3).
   A remote that moved apart is merged with; only a conflicting edit is refused (`wiki_mirror_diverged`).
2. `consolidate` (only `wiki.secrets`, the router key; every live mount but the live credentials, plus the key
   repository read-only): brings the mirror up to the key repository the same way, clones the working copy if
   it is missing or broken, then runs `agens wiki consolidate`, which pushes to the mirror.
   `publish` runs before it when the Agens config has `reports`, with no credentials at all: the same mounts and the
   same mirror step, then `agens wiki publish-reports`, which commits only reports/<author>/ and pushes to the mirror.
3. `push` (git only, deploy key; key repository read-write, mirror read-only): fast-forwards the key repository to
   the mirror, then pushes its main to the remote with hooks off. It runs whenever step 1 succeeded, so a commit
   that a failed push left behind goes out the next night.

Key steps run git with `core.hooksPath=/dev/null` and no system config. The credentials sit on a per-step ramfs,
written before and removed after each step whatever the outcome. The unit's stop hook removes them after a killed
run. SSH trusts only the host keys in `wiki.known_hosts`.

A run publishes its record: `ok`, or `attention` when Agens reports notes waiting longer than `wiki.stale_after_s`.
An `attention` run also exits non-zero (`wiki_notes_stale`), so it pages like any failure. A failure prints one
structured line with a fixed reason and exits non-zero, and the unit's `failure_page` stop hook pages.
Standards considered: a GitHub App token over HTTPS (the wiki's main takes direct pushes only from a deploy key)
and Agens holding the key itself (the model step would run beside it)."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, cast

import yaml
from krepis.safe_arguments import ArgumentParser

from . import lead, network, secret_files, slot
from .job import agens_line

if TYPE_CHECKING:
    from .image import Runner
    from .publish_agens_health import BuildEnvelope
    from .settings import LiveSettings, Settings

#: The bare mirror, relative to the agent's state directory.
MIRROR = "wiki.git"
#: The deploy key and known hosts file names on the step's ramfs.
KEY, KNOWN_HOSTS = "WIKI_DEPLOY_KEY", "KNOWN_HOSTS"
STEPS = ("sync", "publish", "consolidate", "push", "snapshot")
#: A git step talks to one remote; consolidation makes one model call per inbox.
GIT_TIMEOUT_S = 5 * 60
SCAN_TIMEOUT_S = 60
CONSOLIDATE_TIMEOUT_S = 30 * 60
UNIT_LIMIT_S = 4 * GIT_TIMEOUT_S + CONSOLIDATE_TIMEOUT_S + SCAN_TIMEOUT_S + 4 * 60

# Each script takes its paths and remote as positional arguments, never spliced into the text. A repository that is
# missing, or not one with a main branch (a clone that never finished), is made anew in a temporary folder renamed
# into place. `follow` moves main to the fetched ref when it is behind and keeps it when it is ahead. When the two moved
# apart (another agent pushed to the same wiki, or a push was lost), `merge` makes a merge commit of main and the ref, as
# `git pull` does: every edit on both sides is kept, a rerun finds main already holding the ref, and only an edit that
# conflicts exits 3. A replay of patches (rebase or cherry-pick) was rejected: patch identity ignores whitespace, so
# it can drop a distinct edit, and a replayed commit's changed context makes the next run's replay fail. The push step tries
# three times, merging whatever the remote took in between, so agents sharing one wiki never need a person.
_LIB = """set -eu
ok() { git --git-dir="$1" rev-parse -q --verify refs/heads/main >/dev/null 2>&1; }
merge() {
  t=$(mktemp -d)
  git --git-dir="$1" worktree prune
  git --git-dir="$1" worktree add --quiet --detach "$t/w" main
  if ! git -C "$t/w" -c user.name=agent-wiki -c user.email=agent-wiki@agens.invalid merge --no-edit --no-ff \
      -m "Merge the wiki's main" "$2" >/dev/null 2>&1; then
    git -C "$t/w" merge --abort >/dev/null 2>&1 || true
    git --git-dir="$1" worktree remove --force "$t/w"
    exit 3
  fi
  head=$(git -C "$t/w" rev-parse HEAD)
  git --git-dir="$1" worktree remove --force "$t/w"
  git --git-dir="$1" update-ref refs/heads/main "$head"
}
follow() {
  if git --git-dir="$1" merge-base --is-ancestor main "$2"; then git --git-dir="$1" update-ref refs/heads/main "$2"
  elif ! git --git-dir="$1" merge-base --is-ancestor "$2" main; then merge "$1" "$2"; fi
}
"""
SYNC = _LIB + """repo=$1/wiki.git remote=$2
if ! ok "$repo"; then
  rm -rf "$repo" "$repo.new"
  git clone --quiet --bare --single-branch --branch main "$remote" "$repo.new"
  mv "$repo.new" "$repo"
fi
git --git-dir="$repo" fetch --quiet "$remote" +refs/heads/main:refs/remotes/origin/main
follow "$repo" refs/remotes/origin/main"""
MERGE = _LIB + """key=$1/wiki.git mirror=$2 work=$3
shift 3
if ! ok "$mirror"; then
  rm -rf "$mirror" "$mirror.new"
  git clone --quiet --bare --single-branch --branch main "$key" "$mirror.new"
  mv "$mirror.new" "$mirror"
fi
git --git-dir="$mirror" fetch --quiet "$key" +refs/heads/main:refs/remotes/key/main
follow "$mirror" refs/remotes/key/main
if ! git -C "$work" rev-parse -q --verify HEAD >/dev/null 2>&1; then
  rm -rf "$work" "$work.new"
  git clone --quiet --branch main "$mirror" "$work.new"
  mv "$work.new" "$work"
fi
exec "$@"
"""
PUSH = _LIB + """repo=$1/wiki.git mirror=$2 remote=$3
git --git-dir="$repo" fetch --quiet "$mirror" +refs/heads/main:refs/remotes/mirror/main
follow "$repo" refs/remotes/mirror/main
for try in 1 2 3; do
  if git --git-dir="$repo" push --quiet "$remote" main:main; then exit 0; fi
  git --git-dir="$repo" fetch --quiet "$remote" +refs/heads/main:refs/remotes/origin/main
  follow "$repo" refs/remotes/origin/main
done
exit 1"""
SNAPSHOT = """set -eu
target=$1 remote=$2
git init --quiet "$target"
git -C "$target" fetch --quiet "$remote" +refs/heads/main:refs/remotes/origin/main
git -C "$target" checkout --quiet --detach refs/remotes/origin/main
commit=$(git -C "$target" rev-parse HEAD)
committed=$(git -C "$target" show -s --format=%cI HEAD)
printf '%s\n%s\n' "$commit" "$committed"
"""
#: Where the key repository's folder appears in a step container.
KEY_REPO_MOUNT = "/srv/wiki-key"
#: Where the read-only snapshot checkout appears in its step container.
SNAPSHOT_MOUNT = "/snapshot"
DIVERGED = 3


def check_id(agent: str) -> str:
    return f"agent-wiki-{agent}"


def unit(agent: str) -> str:
    return f"agent-wiki-{agent}"


def label(agent: str) -> str:
    return f"Agent {agent}: wiki consolidation"


def snapshot_check_id(agent: str, deployment: LiveSettings | None = None) -> str:
    base = f"agent-wiki-snapshot-{agent}"
    if deployment is None:
        return base
    configured = {
        check for section in (deployment.health_publish, deployment.inputs, deployment.state_backup)
        if section is not None and (check := getattr(section, "check_id", None))
    }
    while base in configured:
        base += "-snapshot"
    return base


def snapshot_label(agent: str) -> str:
    return f"Agent {agent}: wiki snapshot"


def publish_reports(config: dict[str, object]) -> bool:
    """Whether the Agens config saves reports, which the job then publishes every hour."""
    return isinstance(config.get("reports"), dict)


def credential_dir(agent: str, step: str) -> Path:
    if step not in STEPS:
        raise ValueError("wiki step refused")
    return Path(secret_files.LEAD_ROOT) / agent / f"wiki-{step}"


def container(agent: str, step: str) -> str:
    if step not in STEPS:
        raise ValueError("wiki step refused")
    return f"agent-wiki-{agent}-{step}"


class Refused(Exception):
    def __init__(self, code: str, **detail: object) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def ssh_command(mount: str) -> str:
    """Only the deploy key, only the pinned host keys: an unknown host key fails the step, it is never learned."""
    return " ".join(["ssh", "-i", f"{mount}/{KEY}", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                     "-o", f"UserKnownHostsFile={mount}/{KNOWN_HOSTS}", "-o", "BatchMode=yes"])


def wiki_paths(config: dict[str, object], state_dir: str) -> tuple[str, str]:
    """The working copy and inbox folder from the agent's Agens config, each inside the state directory, which is
    the only folder the step containers mount."""
    wiki = config.get("wiki")
    if not isinstance(wiki, dict):
        raise Refused("wiki_not_configured")
    entry = cast(dict[str, object], wiki)
    state = PurePosixPath(state_dir)
    paths: list[str] = []
    for key in ("repo_path", "inbox_path"):
        value = entry.get(key)
        path = PurePosixPath(value) if isinstance(value, str) else None
        if path is None or not path.is_absolute() or ".." in path.parts or state not in path.parents \
                or path == state / MIRROR or state / MIRROR in path.parents:
            raise Refused("wiki_paths_refused", key=key)
        paths.append(str(path))
    return paths[0], paths[1]


class _FrontMatterLoader(yaml.SafeLoader):
    """YAML front matter with timestamps, booleans and numbers kept as the strings the page wrote."""


_FrontMatterLoader.yaml_implicit_resolvers = {
    key: [(tag, regexp) for tag, regexp in value
          if tag not in ("tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:bool",
                         "tag:yaml.org,2002:int", "tag:yaml.org,2002:float")]
    for key, value in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _delimiter(line: str) -> bool:
    return line.rstrip("\r\n").rstrip(" \t") == "---"


def _front_matter(text: str) -> tuple[dict[str, object], str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or not _delimiter(lines[0]):
        return {}, text
    for index in range(1, len(lines)):
        if _delimiter(lines[index]):
            try:
                loaded = cast(object, yaml.load("".join(lines[1:index]), Loader=_FrontMatterLoader))
            except yaml.YAMLError:
                loaded = {}
            meta = cast(dict[str, object], loaded) if isinstance(loaded, dict) else {}
            return meta, "".join(lines[index + 1:])
    return {}, text


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime,)):
        return value.isoformat()
    return str(value)


def _page_files(root: Path) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    root_entries = list(os.scandir(root))
    for entry in root_entries:
        if not entry.name.endswith(".md"):
            continue
        if entry.is_file(follow_symlinks=False):
            files.append((entry.name, Path(entry.path)))
    experts = root / "experts"
    try:
        experts_info = experts.lstat()
    except FileNotFoundError:
        experts_info = None
    if experts_info is not None and stat.S_ISDIR(experts_info.st_mode):
        agents = list(os.scandir(experts))
        for agent_entry in agents:
            if not agent_entry.is_dir(follow_symlinks=False):
                continue
            stack = [Path(agent_entry.path)]
            while stack:
                folder = stack.pop()
                for child in os.scandir(folder):
                    if child.name == ".git":
                        continue
                    if child.is_dir(follow_symlinks=False):
                        stack.append(Path(child.path))
                    elif child.name.endswith(".md") and child.is_file(follow_symlinks=False):
                        path = Path(child.path)
                        files.append((path.relative_to(root).as_posix(), path))
    return sorted(files)


def _wiki_files(folder: Path) -> tuple[Path, list[tuple[str, Path]]]:
    return folder, _page_files(folder)


def _read_page(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def _page(relative: str, text: str) -> dict[str, object]:
    meta, body = _front_matter(text)
    return {
        "path": relative,
        "name": _text(meta.get("name")),
        "description": _text(meta.get("description")),
        "updated": _text(meta.get("updated")),
        "body": body,
    }


def pages(root: Path) -> list[dict[str, object]]:
    """Every wiki Markdown page, with its front matter lifted out and its body kept as Markdown."""
    _, files = _wiki_files(root)
    return [_page(relative, _read_page(path).decode("utf-8")) for relative, path in files]


_SCANNED_RE = re.compile(r"scanned ~(\d+) bytes")


def _gitleaks() -> str:
    search = os.pathsep.join(part for part in (os.environ.get("PATH", ""), "/usr/local/bin", "/usr/bin", "/bin") if part)
    return shutil.which("gitleaks", path=search) or "gitleaks"


def scan(folder: Path, rules: Path | None) -> int:
    """Scan every page with the wiki's gitleaks rules; gitleaks exits 1 when it finds something."""
    if rules is None:
        return 2
    try:
        if not stat.S_ISREG(rules.lstat().st_mode):
            return 2
    except OSError:
        return 2
    total = 0
    for base, dirs, names in os.walk(folder, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(base) / name).is_symlink()]
        for name in names:
            try:
                info = (Path(base) / name).lstat()
            except OSError:
                return 2
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    argv = [_gitleaks(), "detect", "--no-git", "--source", str(folder), "--redact", "--no-banner",
            "--exit-code", "1", "--config", str(rules)]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, check=False, cwd=str(rules.parent),
                                timeout=SCAN_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return 2
    if result.returncode == 1:
        return 1
    if result.returncode != 0:
        return 2
    read = _SCANNED_RE.search((result.stderr or "") + "\n" + (result.stdout or ""))
    if read is None or int(read[1]) != total:
        return 2
    return 0


def _missing_key(error: Exception) -> bool:
    if isinstance(error, (KeyError, FileNotFoundError)):
        return True
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        payload = cast(dict[str, object], response)
        detail = payload.get("Error")
        code = cast(dict[str, object], detail).get("Code") if isinstance(detail, dict) else None
        if code in {"NoSuchKey", "404", "NotFound"}:
            return True
        metadata = payload.get("ResponseMetadata")
        if isinstance(metadata, dict) and cast(dict[str, object], metadata).get("HTTPStatusCode") == 404:
            return True
    return False


def _snapshot_body(s3: slot.ObjectStore, settings: Settings) -> dict[str, object] | None:
    try:
        response = s3.get_object(Bucket=settings.bucket, Key=settings.check_path("wiki/snapshot.json"))
    except Exception as error:  # noqa: BLE001 - only a missing object is an absent snapshot
        if _missing_key(error):
            return None
        raise
    body = cast(object, response.get("Body"))
    if hasattr(body, "read"):
        body = cast(BinaryIO, body).read()
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    if not isinstance(body, str):
        raise ValueError("snapshot body is not text")
    loaded = cast(object, json.loads(body))
    if not isinstance(loaded, dict):
        raise ValueError("snapshot is not an object")
    return cast(dict[str, object], loaded)


#: A snapshot older than this turns its registry row's freshness check red.
SNAPSHOT_STALE_S = 3 * 60 * 60


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at


def _age_seconds(value: object, now: datetime) -> float | None:
    at = _parse_time(value)
    return None if at is None else (now - at).total_seconds()


def _publish_snapshot_ok(*, s3: slot.ObjectStore, settings: Settings, deployment: LiveSettings, agent: str,
                         commit: str, pages: int, generated_at: datetime, build: BuildEnvelope) -> None:
    from .publish_agens_health import publish_envelope

    check = snapshot_check_id(agent, deployment)
    envelope = build(check_id=check, label=snapshot_label(agent), status="ok",
                     summary=f"Wiki snapshot at {commit[:12]} ({pages} pages)",
                     cadence_minutes=60, grace_minutes=120,
                     findings=[{"key": "commit", "detail": commit},
                               {"key": "pages", "detail": str(pages)}], now=generated_at)
    publish_envelope(s3, settings, check, envelope)


def _snapshot_envelope_current(*, s3: slot.ObjectStore, settings: Settings, deployment: LiveSettings, agent: str,
                               commit: str, generated_at: datetime) -> bool:
    check = snapshot_check_id(agent, deployment)
    try:
        response = s3.get_object(Bucket=settings.bucket,
                                 Key=settings.check_path(f"{check}/latest.json"))
        body = cast(object, response.get("Body"))
        if hasattr(body, "read"):
            body = cast(BinaryIO, body).read()
        if isinstance(body, bytes):
            body = body.decode("utf-8")
        if not isinstance(body, str):
            return False
        loaded = cast(object, json.loads(body))
    except Exception:  # noqa: BLE001 - absent or unreadable is not a current envelope
        return False
    if not isinstance(loaded, dict):
        return False
    envelope = cast(dict[str, object], loaded)
    if envelope.get("check_id") != check or envelope.get("status") != "ok":
        return False
    if _parse_time(envelope.get("ran_at")) != generated_at:
        return False
    findings = envelope.get("findings")
    if not isinstance(findings, list):
        return False
    for item in cast(list[object], findings):
        if isinstance(item, dict) and cast(dict[str, object], item).get("key") == "commit":
            return cast(dict[str, object], item).get("detail") == commit
    return False


def _git_value(folder: Path, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=False)
    except OSError:
        return ""
    return result.stdout.strip().splitlines()[0] if result.returncode == 0 and result.stdout.strip() else ""


def snapshot(*, settings: Settings, agent: str, deployment: LiveSettings, command: Runner,
             resolve: Callable[[str], str], mount: Callable[[Path], None], release: Callable[[Path], None],
             s3: slot.ObjectStore, now: datetime, mounts: str = "/proc/self/mounts",
             identity: Callable[[str], tuple[int, int]] | None = None,
             build: BuildEnvelope | None = None) -> tuple[int, dict[str, object]]:
    """Read the wiki remote's main branch, scan every page and upload one JSON snapshot; never writes the wiki."""
    from . import context as ctx

    wiki = deployment.wiki
    event: dict[str, object] = {"event": "wiki_snapshot", "agent": agent}

    def failed(reason: str, **detail: object) -> tuple[int, dict[str, object]]:
        return 1, {**event, "outcome": "error", "reason": reason, **detail}

    if wiki is None:
        return failed("wiki_not_configured")
    live = lead.live_container(settings, deployment, command)
    if live is None:
        return failed("container_not_running")
    image, _, mounts_seen = live
    sources = {destination: source for destination, (source, _) in mounts_seen.items()}
    key_repo = Path(wiki.key_repo).resolve()
    if any(key_repo == resolved or resolved in key_repo.parents or key_repo in resolved.parents
           for resolved in (Path(source).resolve() for source, _ in mounts_seen.values())):
        return failed("wiki_key_repo_refused")
    uid, gid = (identity or lead.account)(deployment.account)
    try:
        Path(wiki.key_repo).mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(wiki.key_repo, uid, gid)
    except OSError as error:
        return failed("wiki_key_repo_unwritable", error_type=type(error).__name__)
    rules = None
    role_source = sources.get(slot.ROLE_DIR)
    if role_source is not None:
        candidate = Path(role_source) / ctx.WIKI_SCAN_RULES
        try:
            if stat.S_ISREG(candidate.lstat().st_mode):
                rules = candidate
        except OSError:
            pass

    key = {KEY: wiki.key}
    hosts = {KNOWN_HOSTS: "".join(f"{line}\n" for line in wiki.known_hosts)}
    git_env = {"GIT_SSH_COMMAND": ssh_command(lead.LEAD_MOUNT), "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null"}
    with tempfile.TemporaryDirectory(prefix="wiki-snapshot-") as temporary:
        folder = Path(temporary)
        try:
            if os.geteuid() == 0 or (uid, gid) == (os.getuid(), os.getgid()):
                os.chown(folder, uid, gid)
        except OSError:
            pass
        directory, box = credential_dir(agent, "snapshot"), container(agent, "snapshot")
        if not lead.remove_container(command, settings.podman, box):
            return failed("stale_container", step="snapshot")
        fetched: subprocess.CompletedProcess[str] | None = None
        early: tuple[int, dict[str, object]] | None = None
        cleanup: list[str] = []
        try:
            try:
                secret_files.write(directory, key, resolve, uid=uid, gid=gid, mounts=mounts, mount=mount, files=hosts)
            except secret_files.Refused as error:
                left = secret_files.remove(directory, mounts=mounts, release=release)
                early = failed("credentials_unavailable", step="snapshot",
                               detail="; ".join([str(error), *left])[:200])
            else:
                argv = [settings.podman, "run", "--rm", f"--name={box}", f"--timeout={GIT_TIMEOUT_S}", "--pull=never",
                        f"--network={network.BRIDGE}", "--read-only", "--cap-drop=all",
                        "--security-opt=no-new-privileges",
                        f"--userns=auto:uidmapping={deployment.image_uid}:{uid}:1,gidmapping={deployment.image_uid}:{gid}:1",
                        f"--volume={folder}:{SNAPSHOT_MOUNT}:rw",
                        f"--volume={directory}:{lead.LEAD_MOUNT}:ro",
                        *(f"--env={k}={v}" for k, v in secret_files.file_bindings(list(key), lead.LEAD_MOUNT).items()),
                        *(f"--env={k}={v}" for k, v in sorted(git_env.items())),
                        "--entrypoint=/bin/sh", image, "-c", SNAPSHOT, "snapshot", SNAPSHOT_MOUNT, wiki.remote]
                try:
                    fetched = command(argv, timeout=GIT_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    early = failed("wiki_snapshot_failed", detail="wiki_step_timeout", step="snapshot")
        finally:
            cleanup = [] if lead.remove_container(command, settings.podman, box) else ["the container was not removed"]
            cleanup += secret_files.remove(directory, mounts=mounts, release=release)
        if cleanup:
            return failed("credential_cleanup_failed", step="snapshot", detail="; ".join(cleanup)[:200])
        if early is not None:
            return early
        assert fetched is not None
        if fetched.returncode == 1:
            return failed("wiki_snapshot_refused")
        if fetched.returncode != 0:
            return failed("wiki_snapshot_failed", exit_code=fetched.returncode,
                          git_error=slot.error_lines(fetched)[:400])
        lines = [line.strip() for line in (fetched.stdout or "").splitlines() if line.strip()]
        commit = lines[0] if lines else _git_value(folder, "rev-parse", "HEAD")
        committed_at = lines[1] if len(lines) > 1 else _git_value(folder, "show", "-s", "--format=%cI", "HEAD")
        if " " in commit and "\t" not in commit:
            commit, rest = commit.split(None, 1)
            if not committed_at:
                committed_at = rest
        if not commit:
            return failed("wiki_snapshot_failed", detail="commit unreadable")
        committed_at = committed_at or now.strftime("%Y-%m-%dT%H:%M:%SZ")
        entries: list[dict[str, object]] = []
        try:
            _, files = _wiki_files(folder)
            for relative, path in files:
                entries.append(_page(relative, _read_page(path).decode("utf-8")))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            return failed("wiki_snapshot_page_failed", error_type=type(error).__name__,
                          commit=commit, pages=len(entries))
        key_name = settings.check_path("wiki/snapshot.json")
        try:
            old = _snapshot_body(s3, settings)
        except Exception as error:  # noqa: BLE001 - reported by reason code, never with its text
            return failed("wiki_snapshot_read_failed", error_type=type(error).__name__,
                          commit=commit, pages=len(entries))
        if old is not None and old.get("commit") == commit:
            generated_at = _parse_time(old.get("generated_at")) or now
            if build is not None and not _snapshot_envelope_current(
                    s3=s3, settings=settings, deployment=deployment, agent=agent,
                    commit=commit, generated_at=generated_at):
                try:
                    _publish_snapshot_ok(s3=s3, settings=settings, deployment=deployment, agent=agent,
                                         commit=commit, pages=len(entries), generated_at=generated_at, build=build)
                except Exception as error:  # noqa: BLE001 - reported by reason code, never with its text
                    return failed("publish_failed", error_type=type(error).__name__,
                                  commit=commit, pages=len(entries))
            return 0, {**event, "commit": commit, "pages": len(entries), "outcome": "unchanged",
                       "reason": "wiki_snapshot_unchanged"}
        generated_at = now.replace(microsecond=0)
        document: dict[str, object] = {
            "schema": 1,
            "commit": commit,
            "committed_at": committed_at,
            "generated_at": generated_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pages": entries,
        }
        document_body = json.dumps(document, ensure_ascii=False).encode("utf-8")
        if rules is None:
            return failed("wiki_snapshot_scan_failed", commit=commit, pages=len(entries))
        with tempfile.TemporaryDirectory(prefix="wiki-scan-") as scanning:
            scan_root = Path(scanning)
            (scan_root / "snapshot.json").write_bytes(document_body)
            published_text = [
                str(entry.get(field, ""))
                for entry in entries
                for field in ("path", "name", "description", "updated", "body")
            ]
            (scan_root / "pages.txt").write_bytes(("\n".join(published_text) + "\n").encode("utf-8"))
            scan_code = scan(scan_root, rules)
            if scan_code == 1:
                return 1, {**event, "commit": commit, "pages": len(entries), "outcome": "refused",
                           "reason": "wiki_snapshot_refused"}
            if scan_code != 0:
                return failed("wiki_snapshot_scan_failed", commit=commit, pages=len(entries))
        try:
            s3.put_object(Bucket=settings.bucket, Key=key_name, Body=document_body,
                          ContentType="application/json")
        except Exception as error:  # noqa: BLE001 - reported by reason code, never with its text
            return failed("wiki_snapshot_upload_failed", error_type=type(error).__name__,
                          commit=commit, pages=len(entries))
        if build is not None:
            try:
                _publish_snapshot_ok(s3=s3, settings=settings, deployment=deployment, agent=agent,
                                     commit=commit, pages=len(entries), generated_at=generated_at, build=build)
            except Exception as error:  # noqa: BLE001 - reported by reason code, never with its text
                return failed("publish_failed", error_type=type(error).__name__,
                              commit=commit, pages=len(entries))
        return 0, {**event, "commit": commit, "pages": len(entries), "outcome": "uploaded"}


_snapshot = snapshot
snapshot_run = snapshot


def run(*, settings: Settings, agent: str, deployment: LiveSettings, command: Runner,
        resolve: Callable[[str], str], mount: Callable[[Path], None], release: Callable[[Path], None],
        s3: slot.ObjectStore, build: BuildEnvelope, now: datetime, mounts: str = "/proc/self/mounts",
        identity: Callable[[str], tuple[int, int]] | None = None,
        snapshot: bool = False) -> tuple[int, dict[str, object]]:
    """One hour's run: its exit status and the structured line `main` prints."""
    if snapshot:
        return _snapshot(settings=settings, agent=agent, deployment=deployment, command=command, resolve=resolve,
                         mount=mount, release=release, s3=s3, now=now, mounts=mounts, identity=identity, build=build)
    wiki = deployment.wiki
    event: dict[str, object] = {"event": "agent_wiki", "agent": agent, "check_id": check_id(agent)}

    def failed(reason: str, **detail: object) -> tuple[int, dict[str, object]]:
        return 1, {**event, "outcome": "error", "reason": reason, **detail}

    if wiki is None:
        return failed("wiki_not_configured")
    live = lead.live_container(settings, deployment, command)
    if live is None:
        return failed("container_not_running")
    image, entrypoint, mounts_seen = live
    state_dir = str(Path(deployment.state).parent)
    sources = {destination: source for destination, (source, _) in mounts_seen.items()}
    # The model step gets every mount of the live container (config, role and prompt files, state) but its
    # credentials: Agens reads its pinned prompt and scan rules where the live container does.
    live_volumes = [f"--volume={source}:{destination}:{'rw' if writable else 'ro'}"
                    for destination, (source, writable) in sorted(mounts_seen.items())
                    if destination != secret_files.MOUNT]
    # Compared after resolving `..` and symlinks on the host, so no detour can place the key inside a live mount.
    key_repo = Path(wiki.key_repo).resolve()
    if any(key_repo == resolved or resolved in key_repo.parents or key_repo in resolved.parents
           for resolved in (Path(source).resolve() for source, _ in mounts_seen.values())):
        return failed("wiki_key_repo_refused")
    try:
        loaded = cast(object, json.loads(Path(sources[deployment.config_target]).read_text(encoding="utf-8")))
        config = cast(dict[str, object], loaded) if isinstance(loaded, dict) else {}
        repo_path, _ = wiki_paths(config, state_dir)
    except Refused as refused:
        return failed(refused.code, **refused.detail)
    except (OSError, ValueError):
        return failed("wiki_not_configured")
    consolidating, publishing = now.hour == wiki.hour_utc, publish_reports(config)
    if not consolidating and not publishing:
        return 0, {**event, "outcome": "skipped"}
    uid, gid = (identity or lead.account)(deployment.account)
    mirror = f"{state_dir}/{MIRROR}"
    try:
        Path(wiki.key_repo).mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(wiki.key_repo, uid, gid)
    except OSError as error:
        return failed("wiki_key_repo_unwritable", error_type=type(error).__name__)
    key_rw, key_ro = f"--volume={wiki.key_repo}:{KEY_REPO_MOUNT}:rw", f"--volume={wiki.key_repo}:{KEY_REPO_MOUNT}:ro"
    mirror_ro = f"--volume={sources[state_dir]}/{MIRROR}:{mirror}:ro"
    run_id = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def step(name: str, secrets: dict[str, str], argv_tail: list[str], timeout: int, volumes: list[str],
             env: dict[str, str] | None = None, files: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        directory, box = credential_dir(agent, name), container(agent, name)
        if not lead.remove_container(command, settings.podman, box):
            raise Refused("stale_container", step=name)
        try:
            secret_files.write(directory, secrets, resolve, uid=uid, gid=gid, mounts=mounts, mount=mount,
                               files=files)
        except secret_files.Refused as error:
            left = secret_files.remove(directory, mounts=mounts, release=release)
            raise Refused("credentials_unavailable", step=name, detail="; ".join([str(error), *left])[:200]) from None
        try:
            argv = [settings.podman, "run", "--rm", f"--name={box}", f"--timeout={timeout}", "--pull=never",
                    f"--network={network.BRIDGE}", "--read-only", "--cap-drop=all",
                    "--security-opt=no-new-privileges",
                    f"--userns=auto:uidmapping={deployment.image_uid}:{uid}:1,gidmapping={deployment.image_uid}:{gid}:1",
                    *volumes, f"--volume={directory}:{lead.LEAD_MOUNT}:ro",
                    *(f"--env={k}={v}" for k, v in secret_files.file_bindings(list(secrets), lead.LEAD_MOUNT).items()),
                    *(f"--env={k}={v}" for k, v in sorted((env or {}).items())),
                    *argv_tail[:1], image, *argv_tail[1:]]
            try:
                return command(argv, timeout=timeout)
            except subprocess.TimeoutExpired:
                raise Refused("wiki_step_timeout", step=name) from None
        finally:
            cleanup = [] if lead.remove_container(command, settings.podman, box) else ["the container was not removed"]
            cleanup += secret_files.remove(directory, mounts=mounts, release=release)
            if cleanup:
                raise Refused("credential_cleanup_failed", step=name, detail="; ".join(cleanup)[:200])

    git_env = {"GIT_SSH_COMMAND": ssh_command(lead.LEAD_MOUNT), "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null"}
    key = {KEY: wiki.key}
    hosts = {KNOWN_HOSTS: "".join(f"{line}\n" for line in wiki.known_hosts)}
    shell = ["--entrypoint=/bin/sh", "-c"]
    try:
        synced = step("sync", key, [*shell, SYNC, "sync", KEY_REPO_MOUNT, wiki.remote], GIT_TIMEOUT_S, [key_rw],
                      git_env, hosts)
        if synced.returncode == DIVERGED:
            return failed("wiki_mirror_diverged")
        # git's own words go in the journal line only: the published envelope carries codes, never free text.
        if synced.returncode != 0:
            return failed("wiki_sync_failed", exit_code=synced.returncode, git_error=slot.error_lines(synced)[:400])
        published = step("publish", {}, [*shell, MERGE, "publish", KEY_REPO_MOUNT, mirror, repo_path, *entrypoint,
                                          "wiki", "publish-reports", "--config", deployment.config_target,
                                          "--run-id", run_id],
                         GIT_TIMEOUT_S, [*live_volumes, key_ro], {"HOME": "/tmp"}) if publishing else None
        merged = step("consolidate", wiki.secrets,
                      [*shell, MERGE, "consolidate", KEY_REPO_MOUNT, mirror, repo_path, *entrypoint, "wiki",
                       "consolidate", "--config", deployment.config_target, "--run-id", run_id],
                      CONSOLIDATE_TIMEOUT_S, [*live_volumes, key_ro], {"HOME": "/tmp"}) if consolidating else None
        pushed = step("push", key, [*shell, PUSH, "push", KEY_REPO_MOUNT, mirror, wiki.remote], GIT_TIMEOUT_S,
                      [key_rw, mirror_ro], git_env, hosts)
    except Refused as refused:
        return failed(refused.code, **refused.detail)
    # A failed publish leaves its reports in the outbox for the next hour; consolidation and the push still ran.
    reported = agens_line(published.stdout) if published is not None else None
    if published is not None and published.returncode != 0:
        return failed("wiki_publish_failed", exit_code=published.returncode, agens=reported)
    finished = agens_line(merged.stdout) if merged is not None else None
    if merged is not None and merged.returncode != 0:
        return failed("wiki_consolidate_failed", exit_code=merged.returncode, agens=finished)
    if pushed.returncode == DIVERGED:
        return failed("wiki_mirror_diverged")
    if pushed.returncode != 0:
        return failed("wiki_push_failed", exit_code=pushed.returncode, git_error=slot.error_lines(pushed)[:400])
    published_count = reported.get("published") if reported is not None else None
    if merged is None:
        # The nightly record covers the job; an hourly run that fails pages through the unit's stop hook.
        if type(published_count) is not int:
            return failed("wiki_result_unread")
        return 0, {**event, "outcome": "ok", "mode": "reports", "published": published_count}
    # Agens reports null when no note waits. A missing line or field is unknown, never healthy.
    if finished is None or "oldest_pending_seconds" not in finished:
        return failed("wiki_result_unread")
    pending = finished["oldest_pending_seconds"]
    if pending is not None and type(pending) is not int:
        return failed("wiki_result_unread")
    age = pending or 0
    status = "attention" if age > wiki.stale_after_s else "ok"
    from .publish_agens_health import publish_envelope

    try:
        envelope = build(check_id=check_id(agent), label=label(agent), status=status,
                         summary=f"{label(agent)}: {'notes waiting past the limit' if status != 'ok' else 'done'}",
                         cadence_minutes=24 * 60,
                         findings=[{"key": "oldest_pending_seconds", "detail": str(age)}], now=now)
        publish_envelope(s3, settings, check_id(agent), envelope)
    except Exception as error:  # noqa: BLE001 - reported by reason code, never with its text
        return failed("publish_failed", error_type=type(error).__name__)
    if status != "ok":
        # The record says attention; the exit status makes the stop hook page, since a backlog waits for a person.
        return failed("wiki_notes_stale", oldest_pending_seconds=age, verdict_published=True)
    return 0, {**event, "outcome": "ok", "status": status, "oldest_pending_seconds": age,
               "commits": finished.get("commits"), "published": published_count}


def main(argv: list[str] | None = None, *, s3: slot.ObjectStore | None = None) -> int:
    from . import context as ctx
    from . import failure_page
    from .publish_agens_health import load_builder, publish_failure
    from .settings import Settings

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--snapshot", action="store_true",
                        help="read the wiki remote's main and upload the console snapshot")
    parser.add_argument("--cleanup", action="store_true",
                        help="the unit's stop hook: remove every step's container and credential ramfs")
    args = parser.parse_args(argv)
    settings, agents = Settings.load(args.config)
    if not ctx.AGENT.fullmatch(args.agent):
        parser.refuse("an agent name is required")
    if args.cleanup:
        failed: list[str] = []
        for name in STEPS:
            if not lead.remove_container(slot.run_command, settings.podman, container(args.agent, name)):
                failed.append(f"the {name} container was not removed")
            failed += secret_files.remove(credential_dir(args.agent, name),
                                          release=partial(secret_files.unmount, binary=settings.umount))
        print(json.dumps({"event": "agent_wiki_cleanup", "agent": args.agent,
                          "outcome": "failed" if failed else "ok", "reasons": failed}, sort_keys=True))
        return 1 if failed else 0
    deployment = agents.get(args.agent)
    if deployment is None or deployment.wiki is None:
        parser.refuse("a live agent with a wiki is required")
    store = s3 or slot.s3_client(settings.region)
    resolve = partial(secret_files.ssm_secret, region=settings.region)
    mount = partial(secret_files.mount_ramfs, binary=settings.mount)
    release = partial(secret_files.unmount, binary=settings.umount)
    now = datetime.now(timezone.utc)
    build = load_builder()
    if args.snapshot:
        status, line = snapshot(settings=settings, agent=args.agent, deployment=deployment, command=slot.run_command,
                                resolve=resolve, mount=mount, release=release, s3=store, now=now, build=build)
        if status and line.get("outcome") in {"error", "refused"}:
            line["failure_published"] = publish_failure(
                store, settings, build, check_id=snapshot_check_id(args.agent, deployment),
                label=snapshot_label(args.agent), cadence_minutes=60, line=line, now=now)
    else:
        status, line = run(settings=settings, agent=args.agent, deployment=deployment, command=slot.run_command,
                           resolve=resolve, mount=mount, release=release, s3=store, build=build, now=now)
        failure_page.publish_run_failure(status, line, settings=settings, agents=agents, agent=args.agent,
                                         unit="wiki", s3=store, build=build)
    print(json.dumps(line, sort_keys=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
