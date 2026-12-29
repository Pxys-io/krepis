"""Start and finish an agent's API lead runs: the host half of `agens lead run`.

An API lead (a track whose `runner` is `api` in the agent's Agens config) works one item with the agent's own model,
inside the live container's sandbox, which holds no GitHub write credential. Its start leaves `start-<fire>.json`
in the agent's state folder under RUNS; after each successful `lead check`, `dispatch` claims every start file once
(an atomic rename) and starts `agent-lead-<agent>@run-<fire>`. That unit (`finish`) proves the live container
isolated first, then runs `agens lead run` in it and takes back the run's `<fire>.json` result and its plan of issue
changes. It checks the plan against the agent's own listed tracks, so a run can name no other repository and no
unknown action, then records each action or sends it through the operator's bot as one request, in order."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

from . import agent_folder, network, swap
from .job import agens_line, agens_warnings

if TYPE_CHECKING:
    from .image import Runner
    from .settings import LeadBot

#: The run folder under the agent's state directory; the agent's `leads.run.out_path` must name it.
RUNS = "lead-runs"
#: The folder under the agent's state directory in which each run's sandbox gets its own folder.
WORK = "lead-work"
#: A fire id, as Agens writes it.
FIRE = re.compile(r"[0-9a-f]{16}")
#: The most issue actions one lead run may plan.
MAX_ACTIONS = 20
MAX_RESULT = 128 << 10
#: Agens ends a run by `leads.run.timeout_s`, at most an hour; this is the backstop past it.
RUN_LIMIT_S = 3600 + 5 * 60
#: Each `podman exec` of the isolation probes before a run. The health unit's 30 s bound fits its start timeout; a run
#: has an hour ahead of it, and on 12-27 two runs that started together on a busy two-core server both hit 30 s
#: (network_probe_timeout) while the same probe passed in the health unit minutes before and after. The bound only
#: ends a hung exec, so it is wide.
EXEC_TIMEOUT_S = 180
#: Before the run: the container inspect, the network probe and the AWS probe, each under its own timeout.
SETUP_S = 60 + network.PROBE_BUDGET_S - network.EXEC_TIMEOUT_S + 2 * EXEC_TIMEOUT_S
#: One bot call: the bot client's answer timeout, plus its two STS calls, each under boto's default 60 s
#: connect and read timeouts and its legacy retry mode's five attempts.
BOT_CALL_S = 330 + 2 * 5 * (60 + 60)
#: The longest a run unit can take, so its unit timeout never stops it between two action calls.
UNIT_LIMIT_S = SETUP_S + RUN_LIMIT_S + MAX_ACTIONS * BOT_CALL_S
#: Run by `node` in the live container: the AWS variables and files it can see. Each must be absent.
AWS_PROBE = (
    "const fs=require('fs'),os=require('os');"
    "const env=Object.keys(process.env).filter(k=>k.startsWith('AWS_'));"
    "const files=[os.homedir()+'/.aws','/root/.aws','/etc/aws'].filter(p=>{try{fs.statSync(p);return true}"
    "catch{return false}});console.log(JSON.stringify({env,files}))"
)

Ask = Callable[[dict[str, object]], dict[str, object]]
#: Each action of a lead's plan, as Agens writes it (`kind` or `action`: agens src/lead-run.ts), and the agent-pr
#: bot's command that applies it (nousergon_lib.agent_pr_lambda Issue*). Agens owns the plan's shape; this maps it.
ACTIONS = {"create_issue": "issue-create", "edit_issue": "issue-edit", "comment": "issue-comment",
           "blocked_by": "issue-blocked-by"}
#: The fields each bot command takes besides `action` and `repo`.
FIELDS = {"issue-create": ("title", "body", "labels"), "issue-edit": ("number", "body", "labels_add", "labels_remove"),
          "issue-comment": ("number", "body"), "issue-blocked-by": ("number", "by")}
_ITEM = re.compile(r"#(\d+)\b")


class Refused(Exception):
    """A run step that failed, with its fixed reason code."""

    def __init__(self, code: str, **detail: object) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def unit(agent: str, fire: str) -> str:
    return f"agent-lead-{agent}@run-{fire}.service"


def opened(folder: Path) -> int | None:
    """The run folder as a directory descriptor, never through a link the container left in its place: every later
    read, rename and removal is relative to it. None when there is no folder yet."""
    try:
        return agent_folder.open_folder(folder)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refused("runs_folder_refused") from None


def dispatch(folder: Path, agent: str, command: Runner, *, swap_root: Path) -> tuple[list[str], list[str]]:
    """Claim each start file once and start its run unit: the fires started, and why any was not. Nothing is claimed
    while a swap of the agent's live container holds `swap.leads_lock` under `swap_root`, or its transaction is pending:
    its start files wait for the next check, so no run starts in a container about to restart."""
    with swap.leads_lock(swap_root, shared=True) as held:
        if not held:
            return [], []
        # A swap killed during its health watch leaves its transaction pending until `recover` rolls it back, which
        # restarts the container: no run starts before that. An unreadable pointer is the same unknown.
        try:
            pending = swap.read_pointer(swap_root).get("pending")
        except swap.Refused:
            pending = True
        if pending:
            return [], []
        return _dispatch(folder, agent, command)


def _dispatch(folder: Path, agent: str, command: Runner) -> tuple[list[str], list[str]]:
    started: list[str] = []
    failed: list[str] = []
    try:
        fd = opened(folder)
    except Refused as refused:
        return started, [refused.code]
    if fd is None:
        return started, failed
    try:
        names = sorted(name for name in os.listdir(fd) if name.startswith("start-") and name.endswith(".json"))
        for name in names:
            fire = name.removeprefix("start-").removesuffix(".json")
            if FIRE.fullmatch(fire) is None:
                failed.append("start_name_refused")
                continue
            try:
                # A second dispatcher finds the file gone: the rename is the claim.
                os.rename(name, f"claimed-{fire}.json", src_dir_fd=fd, dst_dir_fd=fd)
            except FileNotFoundError:
                continue
            except OSError:
                # Anything else (a directory planted at the claim's name, a read-only folder) would skip the
                # start on every check without a word: it fails the check instead.
                failed.append(f"start_claim_failed: {fire}")
                continue
            _start(command, agent, fire, started, failed)
    finally:
        os.close(fd)
    return started, failed


def _start(command: Runner, agent: str, fire: str, started: list[str], failed: list[str]) -> None:
    try:
        done = command(["systemctl", "start", "--no-block", unit(agent, fire)], timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        done = False
    (started if done else failed).append(fire if done else f"run_unit_unstarted: {fire}")


#: How long an ended run stays in the agent's leads record.
LEDGER_KEEP_S = 7 * 24 * 3600
#: Start, claimed and done files are one short JSON line.
LEDGER_FILE = 4 << 10
#: Outcomes also hold the plan. Allow for JSON escaping of UTF-8, action statuses and bounded bot reasons.
MAX_REASON = 256
MAX_OUTCOME = 4 * MAX_RESULT + MAX_ACTIONS * (12 * MAX_REASON + 128)
STEP = re.compile(r"(start|claimed|done|outcome)-([0-9a-f]{16})\.json")


def _stamp(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def ledger(folder: Path, agent: str, now: float) -> list[dict[str, object]]:
    """One row per lead run, from the run folder's own files, in the shape of the issue ledger's rows: waiting (a start
    file not yet claimed), working (claimed, no outcome), review (the run ended well: a pull request opened, or its
    plan recorded or applied) or stopped (a host step refused, or a claim older than the run unit's limit, which
    systemd stops). The run picks its item only at its end, so `item` is null until then. Ended runs stay
    LEDGER_KEEP_S. Raises Refused when the folder cannot be read."""
    fd = opened(folder)
    if fd is None:
        return []
    files: dict[str, dict[str, tuple[os.stat_result, dict[str, object]]]] = {}
    try:
        for name in os.listdir(fd):
            match = STEP.fullmatch(name)
            if match is None:
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                limit = MAX_OUTCOME if match.group(1) == "outcome" else LEDGER_FILE
                body: object = json.loads(_read(fd, name, limit))
            except (Refused, OSError, ValueError):
                body, info = None, None
            if info is None or not isinstance(body, dict):
                raise Refused("lead_ledger_unreadable", file=name)
            fields = cast(dict[str, object], body)
            if match.group(1) == "outcome" and "proposal" in fields:
                continue
            fields.pop("actions", None)
            files.setdefault(match.group(2), {})[match.group(1)] = (info, fields)
    except OSError:
        raise Refused("lead_ledger_unreadable") from None
    finally:
        os.close(fd)
    rows: list[dict[str, object]] = []
    for fire, steps in sorted(files.items()):
        first = steps.get("start") or steps.get("claimed") or steps.get("done")
        outcome = steps.get("outcome")
        taken = first[0].st_mtime if first else None
        track = first[1].get("track") if first else (outcome[1].get("track") if outcome else None)
        row: dict[str, object] = {"table": "lead_run", "fire": fire, "item": None,
                                  "track": track if isinstance(track, str) else None, "who": agent,
                                  "taken": _stamp(taken) if taken is not None else None, "ended": None, "pull": None,
                                  "reason": None, "run": None, "runs": None}
        if first is not None:
            for key in ("run", "runs"):
                value = first[1].get(key)
                row[key] = value if type(value) is int else None
        claim = steps.get("claimed") or steps.get("done")
        if outcome is not None:
            ended = outcome[0].st_mtime
            if now - ended > LEDGER_KEEP_S:
                continue
            body = outcome[1]
            item, url = body.get("item"), body.get("url")
            ended_well = body.get("outcome") in ("opened", "planned", "applied")
            reason = body.get("reason")
            row.update(step="review" if ended_well else "stopped", since=_stamp(ended), ended=_stamp(ended),
                       pull=url if ended_well and isinstance(url, str) else None,
                       reason=None if ended_well else (reason if isinstance(reason, str) else "outcome_unknown"))
            if type(item) is int and isinstance(row["track"], str):
                row["item"] = f"{str(row['track']).partition('#')[0]}#{item}"
        elif claim is not None:
            # A rename keeps the start file's mtime; its ctime is when the host claimed it.
            claimed = claim[0].st_ctime
            if now - claimed > UNIT_LIMIT_S:
                lost = claimed + UNIT_LIMIT_S
                if now - lost > LEDGER_KEEP_S:
                    continue
                row.update(step="stopped", since=_stamp(lost), ended=_stamp(lost), reason="run_unit_lost")
            else:
                row.update(step="working", since=_stamp(claimed))
        elif "start" in steps:
            row.update(step="waiting", since=_stamp(steps["start"][0].st_mtime))
        else:
            continue
        rows.append(row)
    return rows


def _read(folder: int, name: str, limit: int) -> bytes:
    """A regular file in the run folder of at most `limit` bytes, never through a link the run left in its place."""
    try:
        return agent_folder.read(folder, name, limit)
    except OSError:
        raise Refused("lead_result_missing", file=name) from None
    except ValueError:
        raise Refused("lead_result_refused", file=name) from None


def _object(folder: int, name: str, code: str) -> dict[str, object]:
    """A JSON object file in the run folder, or the fixed refusal `code`."""
    try:
        row = cast(object, json.loads(_read(folder, name, MAX_RESULT)))
    except ValueError:
        raise Refused(code, file=name) from None
    if not isinstance(row, dict):
        raise Refused(code, file=name)
    return cast(dict[str, object], row)


def isolated(command: Runner, *, podman: str, container: str, config: str) -> dict[str, object]:
    """Refuse unless the live container reaches no host address and no metadata service, and sees no AWS credential."""
    found = network.probe(command, podman=podman, container=container, config=config,
                          exec_timeout=EXEC_TIMEOUT_S)
    if found.failed or found.degraded:
        raise Refused("isolation_unproven", failed=list(found.failed), degraded=list(found.degraded))
    try:
        seen = command([podman, "exec", container, "node", "-e", AWS_PROBE], timeout=EXEC_TIMEOUT_S)
        row = cast(dict[str, list[str]], json.loads(seen.stdout))
        env, files = list(row["env"]), list(row["files"])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise Refused("isolation_unproven", degraded=["aws_probe_failed"]) from None
    if seen.returncode != 0:
        raise Refused("isolation_unproven", degraded=["aws_probe_failed"])
    if env or files:
        raise Refused("aws_credentials_visible", env=env, files=files)
    return {"probed": found.details.get("probed"), "aws_visible": 0}


def checked(result: dict[str, object], *, fire: str, claimed_track: str, tracks: list[dict[str, object]],
            owner: str) -> tuple[str, int | None, list[dict[str, object]]]:
    """The repository name, item and bot requests a result may record or send, checked against the agent's listed API
    tracks. The item is the one the stop line names (`#N`), else the last action's issue, as Agens reads it."""
    track = result.get("track")
    raw_plan = result.get("actions")
    plan = cast(list[object], raw_plan) if isinstance(raw_plan, list) else None
    stopped = result.get("stopped")
    if result.get("fire") != fire or track != claimed_track or plan is None or len(plan) > MAX_ACTIONS \
            or not isinstance(stopped, str):
        raise Refused("lead_result_refused")
    listed = next((t for t in tracks if t.get("runner") == "api" and f"{t.get('repo')}#{t.get('number')}" == track),
                  None)
    if listed is None:
        raise Refused("track_not_listed")
    full = str(listed["repo"])
    repo_owner, _, repo = full.partition("/")
    if repo_owner != owner or not repo:
        raise Refused("lead_repo_refused")
    if result.get("repo") not in (None, full, repo):
        raise Refused("lead_repo_refused")
    requests: list[dict[str, object]] = []
    for raw in plan:
        if not isinstance(raw, dict):
            raise Refused("lead_result_refused")
        command, fields, action_repo = _write_action(cast(dict[str, object], raw))
        if action_repo not in (None, full, repo):
            raise Refused("lead_repo_refused")
        requests.append({"action": command, "repo": repo, **fields})
    named = _ITEM.search(stopped)
    numbers = [r["number"] for r in requests if type(r.get("number")) is int]
    item = int(named.group(1)) if named else (cast(int, numbers[-1]) if numbers else None)
    return repo, item, requests


def finish(*, agent: str, fire: str, command: Runner, podman: str, container: str, entrypoint: list[str],
           config_target: str, config_source: Path, folder: Path, runs_target: str, bot: LeadBot | None,
           ask: Ask, apply: str = "record") -> dict[str, object]:
    """One API lead run, from its claimed start to its recorded or applied plan of issue changes: the outcome's
    fields. Raises Refused. `folder` is the run folder on the host and `runs_target` the same folder in the
    container; `apply` is `record` or `apply`."""
    if bot is None:
        raise Refused("lead_bot_not_configured")
    fd = opened(folder)
    if fd is None:
        raise Refused("run_not_started")
    try:
        if apply not in ("record", "apply"):
            raise Refused("lead_apply_refused")
        try:
            done = _finish(agent=agent, fire=fire, command=command, podman=podman, container=container,
                           entrypoint=entrypoint, config_target=config_target, config_source=config_source, folder=fd,
                           runs_target=runs_target, bot=bot, ask=ask, apply=apply)
        except Refused as refused:
            outcome: dict[str, object] = {"outcome": "failed", "reason": refused.code}
            if "actions" not in refused.detail:
                refused.detail.update(fire=fire, planned=0, applied=0, refused=0, run_id=fire)
            else:
                outcome.update(actions=refused.detail.pop("actions"), item=refused.detail["item"],
                               track=refused.detail["track"])
            _outcome(fd, fire, outcome)
            raise
        # Only the run's file holds the actions: their texts would split the caller's one line in the journal.
        _outcome(fd, fire, {"outcome": "planned" if apply == "record" else "applied",
                            "actions": done.pop("actions"), "item": done["item"], "track": done["track"]})
        return done
    finally:
        os.close(fd)


def _outcome(folder: int, fire: str, outcome: dict[str, object]) -> None:
    """Hands the run's end back to Agens: `outcome-<fire>.json`, which its `lead check` reads to settle the fire (its
    actions recorded or applied, or the host step that refused) and `agens act` posts on the track's card. Written
    whole through a rename, and readable by the container's user; a fire name outside the pattern gets none."""
    if FIRE.fullmatch(fire) is None:
        return
    name = f"outcome-{fire}.json"
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        pass
    except OSError:
        raise Refused("lead_outcome_refused", fire=fire) from None
    else:
        if stat.S_ISREG(info.st_mode):
            try:
                existing = cast(object, json.loads(agent_folder.read(folder, name, MAX_RESULT)))
            except (OSError, ValueError):
                existing = None
            if isinstance(existing, dict) and "proposal" in existing:
                raise Refused("lead_outcome_collision", fire=fire)
    agent_folder.write(folder, name, (json.dumps({"fire": fire, **outcome}) + "\n").encode())


def _finish(*, agent: str, fire: str, command: Runner, podman: str, container: str, entrypoint: list[str],
            config_target: str, config_source: Path, folder: int, runs_target: str, bot: LeadBot,
            ask: Ask, apply: str) -> dict[str, object]:
    try:
        claimed = _object(folder, f"claimed-{fire}.json", "run_not_started")
        agens = cast(dict[str, object], json.loads(config_source.read_text(encoding="utf-8")))
        leads = cast(dict[str, object], agens.get("leads") or {})
        raw_tracks = cast(object, leads.get("tracks") or [])
        out_path = cast(dict[str, object], leads.get("run") or {}).get("out_path")
    except (Refused, OSError, ValueError, AttributeError):
        raise Refused("run_not_started") from None
    if out_path != runs_target:
        raise Refused("lead_out_path_refused")
    tracks = _validated_tracks(raw_tracks)
    track = str(claimed.get("track"))
    proof = isolated(command, podman=podman, container=container, config=config_target)
    try:
        ran = command([podman, "exec", container, *entrypoint, "lead", "run", "--fire", fire,
                       "--config", config_target], timeout=RUN_LIMIT_S)
    except subprocess.TimeoutExpired:
        raise Refused("lead_timeout", **proof) from None
    if ran.returncode != 0:
        # Agens's last line carries its fixed code (a run that stopped without a change is still a failed run).
        raise Refused("lead_failed", exit_code=ran.returncode, agens=agens_line(ran.stdout),
                      agens_warnings=agens_warnings(ran.stdout), **proof)
    result = _object(folder, f"{fire}.json", "lead_result_refused")
    repo, item, actions = checked(result, fire=fire, claimed_track=track, tracks=tracks, owner=bot.owner)
    records = [{**action, "outcome": "planned"} for action in actions]
    applied = refused = 0
    failure: Refused | None = None
    if apply == "apply":
        for action, record in zip(actions, records, strict=True):
            name = str(action["action"]).replace("-", "_")
            status, _answer, reason, error_type = _bot_call(ask, action)
            if status == "ok":
                applied += 1
                record["outcome"] = "applied"
            elif status == "unanswered":
                # The bot may have acted before the connection broke. Leave the rest of the plan unsent.
                record["outcome"] = "unanswered"
                failure = Refused(f"bot_{name}_unanswered", error=error_type)
                break
            else:
                refused += 1
                record["outcome"] = "refused"
                if reason is not None:
                    record["reason"] = reason
                if failure is None:
                    failure = Refused(f"bot_{name}_refused")
    done = {"fire": fire, "track": track, "repo": repo, "item": item, "actions": records,
            "planned": len(actions), "applied": applied, "refused": refused,
            "run_id": fire, **proof}
    if failure is not None:
        failure.detail.update(done)
        raise failure
    with contextlib.suppress(FileNotFoundError):
        os.unlink(f"{fire}.json", dir_fd=folder)
    os.rename(f"claimed-{fire}.json", f"done-{fire}.json", src_dir_fd=folder, dst_dir_fd=folder)
    return done


#: An approved issue write the agent left in the run folder: `write-<proposal>.json`.
WRITE = re.compile(r"write-([A-Za-z0-9][A-Za-z0-9._:-]{0,127})\.json")
#: Its claim, an atomic rename before the bot is asked, and its in-flight and saved-result markers.
CLAIM = re.compile(r"claimed-write-([A-Za-z0-9][A-Za-z0-9._:-]{0,127})\.json")
SENDING = re.compile(r"sending-write-([A-Za-z0-9][A-Za-z0-9._:-]{0,127})\.json")
RESULT = re.compile(r"result-write-([A-Za-z0-9][A-Za-z0-9._:-]{0,127})\.json")
WRITE_PREFIXES = ("write-", "claimed-write-", "sending-write-", "result-write-")
#: A write whose claim could not be taken, so the check fails instead of silently skipping it.
WRITE_CLAIM_FAILED = "lead_write_claim_failed"
#: A write file or marker whose name is not a safe proposal id, or whose outcome/result is not valid.
WRITE_NAME_REFUSED = "lead_write_name_refused"
WRITE_OUTCOME_REFUSED = "lead_write_outcome_refused"
#: A claim that was already marked in flight when its process stopped: never sent again.
WRITE_SEND_UNKNOWN = "lead_write_send_unknown"
WRITE_CONFLICT = "lead_write_conflict"
#: Safe tokens for ids and fixed bot reason codes; anything else is dropped, never logged or stored.
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
REASON = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
_REPO_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
#: The fields each bot command must carry (besides the optional edit targets) and their names.
REQUIRED = {
    "issue-create": ("title", "body"),
    "issue-edit": ("number",),
    "issue-comment": ("number", "body"),
    "issue-blocked-by": ("number", "by"),
}


def _safe_token(value: object) -> str:
    return value if isinstance(value, str) and TOKEN.fullmatch(value) is not None else ""


def _safe_reason(value: object) -> str:
    return value if isinstance(value, str) and REASON.fullmatch(value) is not None else ""


def _repo_parts(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or name.count("/") != 1:
        return None
    owner, repo = name.split("/", 1)
    if _REPO_PART.fullmatch(owner) is None or _REPO_PART.fullmatch(repo) is None:
        return None
    return owner, repo


def _display_repo(raw: object, bot: LeadBot) -> str:
    """A repository name safe to log: only a syntactically valid owner/name is kept."""
    if not isinstance(raw, str):
        return ""
    name = raw.strip()
    if "/" in name:
        parts = _repo_parts(name)
        return f"{parts[0]}/{parts[1]}" if parts else ""
    return f"{bot.owner}/{name}" if _REPO_PART.fullmatch(name) else ""


def _validated_tracks(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list):
        raise Refused("lead_config_refused")
    tracks: list[dict[str, object]] = []
    for row in cast(list[object], raw):
        if not isinstance(row, dict):
            raise Refused("lead_config_refused")
        track = cast(dict[str, object], row)
        runner = track.get("runner")
        number = track.get("number")
        if not isinstance(runner, str) or not runner.strip() or _repo_parts(track.get("repo")) is None \
                or type(number) is not int or number <= 0:
            raise Refused("lead_config_refused")
        tracks.append(track)
    return tracks


def _write_tracks(config_source: Path | None) -> list[dict[str, object]]:
    """The agent's listed tracks from its Agens config; unreadable or malformed config leaves writes pending."""
    if config_source is None:
        raise Refused("lead_config_refused")
    try:
        raw_loaded = cast(object, json.loads(config_source.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise Refused("lead_config_refused") from None
    if not isinstance(raw_loaded, dict):
        raise Refused("lead_config_refused")
    leads = cast(dict[str, object], raw_loaded).get("leads")
    if not isinstance(leads, dict):
        raise Refused("lead_config_refused")
    return _validated_tracks(cast(dict[str, object], leads).get("tracks"))


def _write_allowed(bot: LeadBot, tracks: list[dict[str, object]]) -> set[str]:
    """The bot's lead repositories: every listed track repository under its owner, matched by owner and name."""
    allowed: set[str] = set()
    for row in tracks:
        parts = _repo_parts(row.get("repo"))
        if parts is not None and parts[0] == bot.owner:
            allowed.add(f"{parts[0]}/{parts[1]}")
    return allowed


def _checked_repo(raw: object, bot: LeadBot, allowed: set[str]) -> tuple[str, str]:
    """The full repository name and the short name the bot takes; refuses anything outside the allowlist."""
    if not isinstance(raw, str) or not raw.strip():
        raise Refused("lead_result_refused")
    name = raw.strip()
    if "/" in name:
        parts = _repo_parts(name)
        if parts is None:
            raise Refused("lead_repo_refused")
        owner, repo = parts
        if owner != bot.owner:
            raise Refused("lead_repo_refused")
        full = name
    else:
        if _REPO_PART.fullmatch(name) is None:
            raise Refused("lead_repo_refused")
        repo = name
        full = f"{bot.owner}/{repo}"
    if full not in allowed:
        raise Refused("lead_repo_refused")
    return full, repo


def _action_name(action: dict[str, object]) -> str:
    names = [action[key] for key in ("kind", "action") if key in action]
    if not names:
        raise Refused("lead_result_refused")
    commands: list[str] = []
    for raw in names:
        if not isinstance(raw, str):
            raise Refused("lead_result_refused")
        command = ACTIONS.get(raw, raw if raw in FIELDS else None)
        if command is None:
            raise Refused("lead_result_refused")
        commands.append(command)
    if len(set(commands)) != 1:
        raise Refused("lead_result_refused")
    return commands[0]


def _validate_field(field: str, value: object) -> None:
    if field in ("number", "by"):
        if type(value) is not int or value <= 0:
            raise Refused("lead_result_refused")
    elif field in ("title", "body"):
        if not isinstance(value, str) or (field == "title" and not value.strip()):
            raise Refused("lead_result_refused")
    elif field in ("labels", "labels_add", "labels_remove"):
        if not isinstance(value, list) or any(not isinstance(item, str) for item in cast(list[object], value)):
            raise Refused("lead_result_refused")


def _write_action(raw: object) -> tuple[str, dict[str, object], object]:
    """The one action of a write, parsed and checked exactly as a lead plan's action."""
    if not isinstance(raw, dict):
        raise Refused("lead_result_refused")
    action = cast(dict[str, object], raw)
    command = _action_name(action)
    allowed = set(FIELDS[command]) | {"kind", "action", "repo"}
    if any(key not in allowed for key in action):
        raise Refused("lead_result_refused")
    fields: dict[str, object] = {}
    for field in FIELDS[command]:
        if field in action:
            _validate_field(field, action[field])
            fields[field] = action[field]
    for field in REQUIRED[command]:
        if field not in fields:
            raise Refused("lead_result_refused")
    if command == "issue-edit" and not any(field in fields for field in ("body", "labels_add", "labels_remove")):
        raise Refused("lead_result_refused")
    return command, fields, action.get("repo")


def _run_id(value: object) -> str:
    if value is None:
        return ""
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str):
        raise Refused("lead_result_refused")
    if not value:
        return ""
    token = _safe_token(value)
    if not token:
        raise Refused("lead_result_refused")
    return token


def _answer_url(answer: dict[str, object], repo: str, request: dict[str, object]) -> str | None:
    for key in ("url", "html_url"):
        raw = answer.get(key)
        if isinstance(raw, str) and raw:
            return raw
    raw_number = answer.get("number")
    number = raw_number if type(raw_number) is int and raw_number > 0 else request.get("number")
    if type(number) is int and number > 0:
        return f"https://github.com/{repo}/issues/{number}"
    return None


def _bot_call(ask: Ask, request: dict[str, object]) -> tuple[str, dict[str, object] | None, str | None, str | None]:
    """One bot call, shared by lead plans and approved writes: ok, refused or unanswered."""
    try:
        raw = cast(object, ask(request))
    except Exception as error:  # noqa: BLE001 - STS, Lambda and transport errors are one failure
        return "unanswered", None, None, type(error).__name__
    if not isinstance(raw, dict):
        return "refused", None, None, None
    answer = cast(dict[str, object], raw)
    if answer.get("outcome") == "ok":
        return "ok", answer, None, None
    return "refused", answer, _safe_reason(answer.get("reason")), None


def _write_outcome(folder: int, proposal: str, result: dict[str, object]) -> None:
    outcome = result["outcome"]
    body: dict[str, object] = {"proposal": proposal, "outcome": outcome}
    if outcome == "done" and isinstance(result.get("url"), str) and result["url"]:
        body["url"] = result["url"]
    elif outcome == "failed":
        body["reason"] = result.get("reason") if isinstance(result.get("reason"), str) else "write_refused"
    agent_folder.write(folder, f"outcome-{proposal}.json", (json.dumps(body) + "\n").encode())


def _reason_from(body: dict[str, object]) -> str | None:
    reason = body.get("reason")
    return reason if isinstance(reason, str) else None


def _existing_outcome(folder: int, proposal: str) -> tuple[str, dict[str, object] | None]:
    """Whether the write's outcome exists and is valid: missing, valid or invalid (never followed through a link)."""
    name = f"outcome-{proposal}.json"
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "invalid", None
    if not stat.S_ISREG(info.st_mode):
        return "invalid", None
    try:
        raw = cast(object, json.loads(agent_folder.read(folder, name, MAX_RESULT)))
    except (OSError, ValueError):
        return "invalid", None
    if not isinstance(raw, dict):
        return "invalid", None
    body = cast(dict[str, object], raw)
    outcome = body.get("outcome")
    if body.get("proposal") != proposal or outcome not in ("done", "failed", "planned"):
        return "invalid", None
    if outcome == "done" and "url" in body and (not isinstance(body["url"], str) or not body["url"]):
        return "invalid", None
    if outcome == "failed" and not _safe_reason(body.get("reason")):
        return "invalid", None
    return "valid", body


def _read_result(folder: int, name: str, proposal: str) -> dict[str, object]:
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise Refused("lead_result_refused")
    try:
        raw = cast(object, json.loads(agent_folder.read(folder, name, MAX_RESULT)))
    except (OSError, ValueError):
        raise Refused("lead_result_refused") from None
    if not isinstance(raw, dict):
        raise Refused("lead_result_refused")
    result = cast(dict[str, object], raw)
    outcome = result.get("outcome")
    if result.get("proposal") != proposal or outcome not in ("done", "failed", "planned"):
        raise Refused("lead_result_refused")
    if outcome == "done" and "url" in result and (not isinstance(result["url"], str) or not result["url"]):
        raise Refused("lead_result_refused")
    if outcome == "failed" and not _safe_reason(result.get("reason")):
        raise Refused("lead_result_refused")
    repo = result.get("repo", "")
    run_id = result.get("run_id", "")
    if not isinstance(repo, str) or (repo and _repo_parts(repo) is None):
        raise Refused("lead_result_refused")
    if not isinstance(run_id, str) or (run_id and _safe_token(run_id) != run_id):
        raise Refused("lead_result_refused")
    return result


def _discard(folder: int, name: str) -> bool:
    try:
        os.unlink(name, dir_fd=folder)
        return True
    except FileNotFoundError:
        return False
    except IsADirectoryError:
        try:
            os.rmdir(name, dir_fd=folder)
            return True
        except OSError:
            return False
    except OSError:
        return False


def _cleanup(folder: int, names: list[str | None]) -> None:
    for name in names:
        if name is not None:
            _discard(folder, name)


def _log_write(agent: str, proposal: str, repo: str, outcome: str, run_id: str,
               reason: str | None = None) -> dict[str, object]:
    record: dict[str, object] = {
        "event": "agent_write", "agent": agent, "proposal": proposal, "repo": repo,
        "outcome": outcome, "run_id": run_id,
    }
    if reason is not None:
        record["reason"] = reason
    print(json.dumps(record, sort_keys=True), flush=True)
    return record


def _write_records(folder: int, agent: str) -> tuple[dict[str, dict[str, str]], list[dict[str, object]]]:
    """Index valid write files and markers by proposal, logging malformed write names instead of ignoring them."""
    entries: dict[str, dict[str, str]] = {}
    records: list[dict[str, object]] = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        raise Refused("runs_folder_refused") from None
    for name in names:
        if not name.endswith(".json") or not name.startswith(WRITE_PREFIXES):
            continue
        matched = False
        for kind, pattern in (("write", WRITE), ("claim", CLAIM), ("sending", SENDING), ("result", RESULT)):
            match = pattern.fullmatch(name)
            if match is not None:
                matched = True
                proposal = match.group(1)
                if TOKEN.fullmatch(proposal) is None:
                    records.append(_log_write(agent, "", "", "failed", "", WRITE_NAME_REFUSED))
                else:
                    entries.setdefault(proposal, {})[kind] = name
                break
        if not matched:
            records.append(_log_write(agent, "", "", "failed", "", WRITE_NAME_REFUSED))
    return entries, records


def apply_writes(folder: Path, agent: str, config_source: Path | None = None, bot: LeadBot | None = None,
                 ask: Ask | None = None, apply: str = "record") -> list[dict[str, object]]:
    """Take each approved issue write file the agent left in the run folder, check its repository against the
    agent's listed tracks, send its one action through the bot when `apply` is `apply`, and write
    `outcome-<proposal>.json` for Agens. Returns one structured record per write."""
    fd = opened(folder)
    if fd is None:
        return []
    records: list[dict[str, object]] = []
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        entries, malformed = _write_records(fd, agent)
        records.extend(malformed)
        if not entries:
            return records
        if apply not in ("record", "apply"):
            raise Refused("lead_apply_refused")
        if bot is None:
            raise Refused("lead_bot_not_configured")
        allowed = _write_allowed(bot, _write_tracks(config_source))
        for proposal in sorted(entries):
            state = entries[proposal]
            pending_name = state.get("write")
            claim_name = state.get("claim")
            sending_name = state.get("sending")
            result_name = state.get("result")
            outcome_state, existing = _existing_outcome(fd, proposal)
            if outcome_state == "invalid":
                records.append(_log_write(agent, proposal, "", "failed", "", WRITE_OUTCOME_REFUSED))
                continue
            if outcome_state == "valid":
                assert existing is not None
                outcome = str(existing["outcome"])
                reason = _reason_from(existing) if outcome == "failed" else None
                records.append(_log_write(agent, proposal, "", outcome, "", reason))
                _cleanup(fd, [pending_name, claim_name, sending_name, result_name])
                continue
            if result_name is not None:
                try:
                    saved = _read_result(fd, result_name, proposal)
                except (Refused, OSError):
                    records.append(_log_write(agent, proposal, "", "failed", "", WRITE_OUTCOME_REFUSED))
                    continue
                try:
                    _write_outcome(fd, proposal, saved)
                except OSError:
                    records.append(_log_write(agent, proposal, "", "failed",
                                              str(saved.get("run_id", "")), "lead_outcome_write_failed"))
                    raise Refused("lead_outcome_write_failed", proposal=proposal) from None
                _cleanup(fd, [pending_name, claim_name, sending_name, result_name])
                outcome = str(saved["outcome"])
                reason = _reason_from(saved) if outcome == "failed" else None
                records.append(_log_write(agent, proposal, str(saved.get("repo", "")), outcome,
                                          str(saved.get("run_id", "")), reason))
                continue
            if sending_name is not None:
                saved: dict[str, object] = {"proposal": proposal, "outcome": "failed",
                                            "reason": WRITE_SEND_UNKNOWN, "repo": "", "run_id": ""}
                try:
                    _write_outcome(fd, proposal, saved)
                except OSError:
                    records.append(_log_write(agent, proposal, "", "failed", "", "lead_outcome_write_failed"))
                    raise Refused("lead_outcome_write_failed", proposal=proposal) from None
                _cleanup(fd, [pending_name, claim_name, sending_name])
                records.append(_log_write(agent, proposal, "", "failed", "", WRITE_SEND_UNKNOWN))
                continue
            if claim_name is not None and pending_name is not None:
                records.append(_log_write(agent, proposal, "", "failed", "", WRITE_CONFLICT))
                continue
            if claim_name is None:
                if pending_name is None:
                    continue
                claim_name = f"claimed-{pending_name}"
                try:
                    os.rename(pending_name, claim_name, src_dir_fd=fd, dst_dir_fd=fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    records.append(_log_write(agent, proposal, "", "failed", "", WRITE_CLAIM_FAILED))
                    continue
            repo_log = ""
            run_id = ""
            result: dict[str, object] = {"proposal": proposal, "outcome": "failed", "reason": "write_refused"}
            try:
                body = _object(fd, claim_name, "lead_result_refused")
                raw_proposal = body.get("proposal")
                if raw_proposal is not None and raw_proposal != proposal:
                    raise Refused("lead_result_refused")
                run_id = _run_id(body.get("run_id"))
                command, fields, payload_repo = _write_action(body.get("action"))
                top_repo = body.get("repo")
                raw_repo = top_repo if top_repo is not None else payload_repo
                repo_log = _display_repo(raw_repo, bot)
                if top_repo is not None and payload_repo is not None:
                    full_a, short_a = _checked_repo(top_repo, bot, allowed)
                    full_b, _ = _checked_repo(payload_repo, bot, allowed)
                    if full_a != full_b:
                        raise Refused("lead_repo_refused")
                    full_repo, repo_short = full_a, short_a
                else:
                    full_repo, repo_short = _checked_repo(raw_repo, bot, allowed)
                repo_log = full_repo
                request: dict[str, object] = {"action": command, "repo": repo_short, **fields}
                if apply == "record":
                    result = {"proposal": proposal, "outcome": "planned", "repo": repo_log, "run_id": run_id}
                elif ask is None:
                    raise Refused("lead_bot_not_configured")
                else:
                    sending_name = f"sending-write-{proposal}.json"
                    try:
                        os.rename(claim_name, sending_name, src_dir_fd=fd, dst_dir_fd=fd)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        records.append(_log_write(agent, proposal, repo_log, "failed", run_id, WRITE_CLAIM_FAILED))
                        continue
                    claim_name = None
                    status, answer, bot_reason, _error_type = _bot_call(ask, request)
                    if status == "ok":
                        assert answer is not None
                        if not run_id:
                            run_id = _safe_token(answer.get("run_id"))
                        url = _answer_url(answer, full_repo, request)
                        result = {"proposal": proposal, "outcome": "done", "repo": repo_log, "run_id": run_id}
                        if url is not None:
                            result["url"] = url
                    elif status == "unanswered":
                        result = {"proposal": proposal, "outcome": "failed", "reason": f"bot_{command}_unanswered",
                                  "repo": repo_log, "run_id": run_id}
                    else:
                        reason = bot_reason or f"bot_{command}_refused"
                        result = {"proposal": proposal, "outcome": "failed", "reason": reason,
                                  "repo": repo_log, "run_id": run_id}
            except Refused as refused:
                result = {"proposal": proposal, "outcome": "failed", "reason": refused.code,
                          "repo": repo_log, "run_id": run_id}
            except (OSError, ValueError):
                result = {"proposal": proposal, "outcome": "failed", "reason": "lead_result_refused",
                          "repo": repo_log, "run_id": run_id}
            if sending_name is not None:
                try:
                    agent_folder.write(fd, f"result-write-{proposal}.json", (json.dumps(result) + "\n").encode())
                except OSError:
                    records.append(_log_write(agent, proposal, repo_log, "failed", run_id,
                                              "lead_outcome_write_failed"))
                    raise Refused("lead_outcome_write_failed", proposal=proposal) from None
                result_name = f"result-write-{proposal}.json"
            try:
                _write_outcome(fd, proposal, result)
            except OSError:
                records.append(_log_write(agent, proposal, repo_log, "failed", run_id, "lead_outcome_write_failed"))
                raise Refused("lead_outcome_write_failed", proposal=proposal) from None
            _cleanup(fd, [claim_name, pending_name, sending_name, result_name])
            outcome = str(result["outcome"])
            reason = _reason_from(result) if outcome == "failed" else None
            records.append(_log_write(agent, proposal, repo_log, outcome, run_id, reason))
    finally:
        os.close(fd)
    return records


def bot_ask(bot: LeadBot, region: str, agent: str) -> Ask:
    """Calls to the operator's bot as its role: one invoke per request, never repeated by itself."""
    def ask(request: dict[str, object]) -> dict[str, object]:
        from nousergon_lib.agent_pr_lambda import ask as invoke

        return invoke(bot.function, region, bot.role, f"agent-lead-{agent}", request)
    return ask
