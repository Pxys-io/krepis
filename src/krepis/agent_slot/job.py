"""Run one scheduled agent job (agent.yaml `live.jobs`) in the live container and publish its check.

The release's timer (`timer` below) starts the rendered `agent-job-<agent>@<job>.service`, which
runs this. The job runs as `<image entrypoint> job --config <config target> --job <job> --run-id
<job>-<UTC date>` by `podman exec` in the running live container, so it uses the live release's
pinned prompt, config and credentials. Agens claims the run id before it posts, so a second start
on one UTC day never posts twice; release staging refuses a calendar with two starts on one date.

A job with `rows` runs only when there is something new to say, and may start many times a day. `rows` names a JSON
file in the agent's inputs folder (`krepis.agent_slot.fetch_inputs`), `{"rows": [{"kind": ..., "item": ...}]}`. Each
start compares its rows with those the job was already given today, in the calendar's time zone. None new: no model is
called and nothing is posted. Otherwise the job finds `<job>.new.json` beside it, `{"new": [rows], "known": [rows],
"later": count}`, which its prompt tells it to read. A start is given NEW_ROWS at most, in the file's order; the next
start brings those that wait. Each such start has a run id of its own, and its rows are new again until a run with
them ended well.

Success publishes an `ok` envelope that stays fresh until the calendar's next start. A failure
prints one structured line with a fixed reason code and exits non-zero; the unit's `failure_page`
stop hook publishes the error envelope and pages."""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from krepis.safe_arguments import ArgumentParser

from . import agent_folder
from .context import CHECK_ID, JOB, LiveJob

if TYPE_CHECKING:
    from . import slot
    from .image import Runner
    from .publish_agens_health import BuildEnvelope
    from .settings import LiveSettings, Settings

#: Agens bounds a job's work by its own deadline; this also covers the container exec's start.
EXEC_TIMEOUT_S = 5 * 60
#: New rows for one run. A run with the whole first list, 41 rows, did not end before its deadline, and every start
#: after it would have been given the same 41 again.
NEW_ROWS = 8
#: The cadence a failure envelope claims: the job's next start is unknown to the stop hook.
FAILED_CADENCE_MINUTES = 24 * 60
#: One start in `systemd-analyze calendar` output under TZ=UTC: "Next elapse:", then "Iteration #N:"
#: from systemd 253 on, or "Iter. #N:" before it (252 is Amazon Linux 2023's). The output has no JSON form.
START_LINE = re.compile(r"\s*(?:Next elapse|Iteration #\d+|Iter\. #\d+): \w{3} (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC")
#: Starts checked for two on one UTC date, which share a run id: the run id makes a job at most daily.
CHECKED_STARTS = 8
#: A check id in a job's `run_when`: one safe argument in the rendered unit.
CHECK = CHECK_ID


def agens_line(stdout: str) -> dict[str, object] | None:
    """Agens's last structured line (fixed fields, no message text), so a failure is traced without a rerun."""
    lines = stdout.strip().splitlines()
    try:
        row = cast(object, json.loads(lines[-1])) if lines else None
    except ValueError:
        return None
    return cast(dict[str, object], row) if isinstance(row, dict) else None


#: Agens's (pino) level numbers for a warning and worse, and the fixed fields kept from such a line: codes and ids only,
#: never message text, so a failure's cause reaches the journal without a rerun and without anything private.
WARN_LEVEL = 40
#: `code`, `name` and `exit` say why a step failed: a system error code, an error class and an exit status. Each is
#: kept only in that shape (CAUSE), so no free text enters the record; Agens's free-text lines (such as `unmatched`)
#: stay in its own log.
WARNING_FIELDS = ("event", "error", "reason", "track", "fire", "step", "proposal", "code", "name", "exit")
#: A system error code or error class (`EACCES`, `TypeError`).
TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
CAUSE: dict[str, Callable[[object], bool]] = {
    "code": lambda v: isinstance(v, str) and TOKEN.fullmatch(v) is not None,
    "name": lambda v: isinstance(v, str) and TOKEN.fullmatch(v) is not None,
    "exit": lambda v: v is None or type(v) is int,
}
#: The last warnings kept: enough for every fire a check names, bounded so one bad run cannot flood the journal.
MAX_WARNINGS = 8


def agens_warnings(stdout: str) -> list[dict[str, object]]:
    """Agens's last warning and error lines, fixed fields only. Its last line alone hides the cause of a failed run
    whenever Agens ends with a summary line (as `lead check` ends with `lead_tracks`)."""
    kept: list[dict[str, object]] = []
    for text in stdout.splitlines():
        try:
            row = cast(object, json.loads(text))
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        entry = cast(dict[str, object], row)
        level = entry.get("level")
        if type(level) is int and level >= WARN_LEVEL:
            kept.append({key: entry[key] for key in WARNING_FIELDS
                         if key in entry and CAUSE.get(key, lambda _: True)(entry[key])})
    return kept[-MAX_WARNINGS:]


def check_id(agent: str, job: str) -> str:
    if not JOB.fullmatch(job):
        raise ValueError("job name refused")
    return f"agent-job-{agent}-{job}"


def label(agent: str, job: str) -> str:
    return f"Agent {agent}: scheduled job {job}"


def timer_name(agent: str, job: str) -> str:
    """The timer of one agent.yaml `live.jobs` entry: an instance of the rendered job service template."""
    return f"agent-job-{agent}@{job}.timer"


def timer(agent: str, job: str, entry: LiveJob) -> str:
    """Starts `agent-job-<agent>@<job>.service` on the job's calendar. Persistent= runs a start missed while the host
    was down; the run id keeps that from posting twice. systemd ignores `X-Rows`, which this module reads back."""
    rows = f"X-Rows={entry.rows}\n" if entry.rows else ""
    return f"""[Unit]
Description={label(agent, job)}
{rows}
[Timer]
OnCalendar={entry.calendar}
Persistent=true

[Install]
WantedBy=timers.target
"""


def service_name(agent: str, job: str) -> str:
    """The per-job service that adds a `run_when` condition to the rendered template."""
    if not JOB.fullmatch(job):
        raise ValueError("job name refused")
    return f"agent-job-{agent}@{job}.service"


def exec_condition(agent: str, job: str, entry: LiveJob, *, python: str, config: str) -> str:
    """The `ExecCondition=` line for a job whose `run_when` names a check, or an empty string."""
    if not JOB.fullmatch(job):
        raise ValueError("job name refused")
    if entry.run_when is None:
        return ""
    if not CHECK.fullmatch(entry.run_when.check):
        raise ValueError("job run_when check id refused")
    return (f"ExecCondition={python} -m krepis.agent_slot job-condition "
            f"--check {entry.run_when.check} {config} --agent {agent} --job {job}\n")


def service(agent: str, job: str | None, entry: LiveJob | None, *, python: str, config: str, path: str,
            failure_page: str, registry: str, unit: str | None = None, memory: str = "") -> str:
    """The job service, with `ExecCondition=` only when `entry` sets `run_when`."""
    job_arg = job if job is not None else "%i"
    if job is not None and not JOB.fullmatch(job):
        raise ValueError("job name refused")
    condition = exec_condition(agent, job_arg, entry, python=python, config=config) if entry is not None else ""
    limits = f"{memory}\n" if memory else ""
    after = unit or f"{agent}.service"
    return f"""[Unit]
Description={label(agent, job_arg)} in the live container
After={after}

[Service]
Type=oneshot
{condition}ExecStart={python} -m krepis.agent_slot.job {config} --agent {agent} --job {job_arg}
Environment=UNIT_FAILURE_ALERT_REGISTRY={registry}
Environment={path}
ExecStopPost=-{failure_page} job {config} --agent {agent} --job {job_arg}
TimeoutStartSec={EXEC_TIMEOUT_S + 2 * 60}
{limits}StandardOutput=journal
StandardError=journal
"""


def analyze(command: Runner, calendar: str, count: int) -> tuple[int, list[datetime]]:
    """systemd-analyze's exit code and the starts read from its output, in UTC: `systemd-analyze
    calendar` is the parser `OnCalendar=` itself uses."""
    shown = command(["env", "TZ=UTC", "LC_ALL=C", "systemd-analyze", "calendar", f"--iterations={count}", calendar],
                    timeout=60)
    found = [datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
             for match in map(START_LINE.fullmatch, shown.stdout.splitlines()) if match]
    return shown.returncode, found


def starts(command: Runner, calendar: str, count: int) -> list[datetime] | None:
    """The calendar's next `count` starts in UTC, or None when systemd refuses the calendar or its
    output shows fewer starts."""
    code, found = analyze(command, calendar, count)
    return found[:count] if code == 0 and len(found) >= count else None


def calendar_refusal(command: Runner, calendar: str, *, daily: bool) -> str | None:
    """Why a job calendar cannot be installed: systemd refuses it, its output shows fewer starts than
    asked for (a calendar that ends, or output this module cannot read), or two starts of a `daily` job, one without
    `rows`, share a UTC date (the second would reuse the first's run id and post nothing)."""
    code, found = analyze(command, calendar, CHECKED_STARTS)
    if code != 0:
        return f"job calendar refused by systemd (exit {code})"
    if len(found) < CHECKED_STARTS:
        return f"job calendar shows {len(found)} of {CHECKED_STARTS} starts"
    if daily and len({start.date() for start in found[:CHECKED_STARTS]}) != CHECKED_STARTS:
        return "job calendar starts more than once on one UTC date"
    return None


def installed(deployment: LiveSettings, agent: str, job: str) -> tuple[str | None, str | None]:
    """The `OnCalendar=` and `X-Rows=` of the job's installed timer, which activation wrote from the release."""
    try:
        text = (Path(deployment.job_timer_dir) / timer_name(agent, job)).read_text()
    except OSError:
        return None, None
    values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return values.get("OnCalendar"), values.get("X-Rows")


def read_latest(s3: slot.ObjectStore, settings: Settings, check: str) -> dict[str, object] | None:
    """The check's latest.json object, or None when it cannot be read as one."""
    try:
        response = s3.get_object(Bucket=settings.bucket, Key=f"{settings.check_path(check)}/latest.json")
        body = cast(BinaryIO, response["Body"])
        try:
            raw = body.read()
            record = cast(object, json.loads(raw.decode() if isinstance(raw, bytes) else raw))
        finally:
            body.close()
    except Exception:  # noqa: BLE001 - no record, no access or malformed: the job must run, not skip
        return None
    return cast(dict[str, object], record) if isinstance(record, dict) else None


def condition_decision(record: dict[str, object] | None) -> tuple[int, str | None]:
    """The ExecCondition exit code and reason: skip (1) only for an `ok` check with no findings."""
    if record is None or not isinstance(record.get("status"), str):
        return 0, "condition_unreadable"
    findings = record.get("findings", [])
    if not isinstance(findings, list):
        return 0, "condition_unreadable"
    if record["status"] == "ok" and not findings:
        return 1, "no_findings"
    return 0, None


def condition(*, settings: Settings, check: str, s3: slot.ObjectStore, agent: str | None = None,
              job: str | None = None, deployment: LiveSettings | None = None,
              build: BuildEnvelope | None = None, now: datetime | None = None,
              command: Runner | None = None) -> tuple[int, dict[str, object]]:
    """One job-condition check: its exit status and the structured line to print.

    Exit 1 skips the start only when the named check is `ok` with an empty findings list. A missing, unreadable or
    unknown record exits 0 so it never silently skips, and says `condition_unreadable` when it could not be read.
    A skipped start publishes the job's fresh ok envelope with `skipped: true`."""
    status, reason = condition_decision(read_latest(s3, settings, check))
    if reason == "condition_unreadable":
        return 0, {"event": "agent_job", "outcome": "ok", "reason": reason}
    if reason != "no_findings":
        return 0, {}
    line: dict[str, object] = {"event": "agent_job", "outcome": "skipped", "reason": "no_findings"}
    if agent is not None and job is not None:
        when = now or datetime.now(timezone.utc)
        if build is None:
            try:
                from .publish_agens_health import load_builder
                build = load_builder()
            except Exception:  # noqa: BLE001 - a missing builder must not turn a skip into a failed condition
                build = None
        if build is not None:
            cadence = FAILED_CADENCE_MINUTES
            if deployment is not None:
                if command is None:
                    from . import slot
                    command = slot.run_command
                try:
                    calendar, _ = installed(deployment, agent, job)
                    upcoming = starts(command, calendar, 1) if calendar is not None else None
                    if upcoming:
                        cadence = max(1, math.ceil((upcoming[0] - when).total_seconds() / 60))
                except Exception:  # noqa: BLE001 - a timer that cannot be read keeps the safe default cadence
                    pass
            try:
                from .publish_agens_health import publish_envelope
                identity = check_id(agent, job)
                envelope = build(check_id=identity, label=label(agent, job), status="ok",
                                 summary=f"{label(agent, job)}: skipped (no findings)",
                                 cadence_minutes=cadence,
                                 findings=[{"key": "reason", "detail": "no_findings"}], now=when)
                envelope["skipped"] = True
                publish_envelope(s3, settings, identity, envelope)
            except Exception:  # noqa: BLE001 - the condition's exit status decides the start, not the envelope
                pass
    return status, line


def condition_main(argv: list[str] | None = None, *, s3: slot.ObjectStore | None = None,
                   build: BuildEnvelope | None = None) -> int:
    """The `job-condition` command: reads one check and exits 0 to run or 1 to skip."""
    from . import slot
    from .settings import Settings

    parser = ArgumentParser(description="Skip a scheduled job when its check has no findings.")
    parser.add_argument("--check", required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--agent")
    parser.add_argument("--job")
    args = parser.parse_args(argv)
    if not CHECK.fullmatch(args.check):
        parser.refuse("a check id is required")
    if args.config is None:
        parser.refuse("--config is required")
    settings, agents = Settings.load(args.config)
    deployment = None
    if args.agent is not None:
        deployment = agents.get(args.agent)
        if deployment is None:
            parser.refuse("a live agent is required")
    if args.job is not None and not JOB.fullmatch(args.job):
        parser.refuse("a job name is required")
    store = s3 or slot.s3_client(settings.region)
    status, line = condition(settings=settings, check=args.check, s3=store, agent=args.agent,
                             job=args.job, deployment=deployment, build=build,
                             now=datetime.now(timezone.utc), command=slot.run_command)
    if line:
        print(json.dumps(line, sort_keys=True))
    return status


#: Alternative names for callers that treat the command as a run-like operation.
check_condition = condition
condition_run = condition
job_condition = condition
run_condition = condition


def local_date(calendar: str, now: datetime) -> str:
    """Today where the calendar's times are: systemd takes a time zone as its last word, and else this host's, UTC."""
    try:
        zone = ZoneInfo(calendar.split()[-1])
    except (ValueError, OSError, ZoneInfoNotFoundError):
        return now.date().isoformat()
    return now.astimezone(zone).date().isoformat()


def listed(data: bytes, name: str, kind: type) -> tuple[dict[str, object], list[object]]:
    """A JSON object and its list `name`, whose entries are all of `kind`; ValueError for anything else."""
    try:
        document = cast(object, json.loads(data))
    except RecursionError:
        raise ValueError("nested too deep") from None
    entries = cast(dict[str, object], document).get(name) if isinstance(document, dict) else None
    if not isinstance(entries, list) or not all(isinstance(entry, kind) for entry in cast(list[object], entries)):
        raise ValueError(f"needs a list named {name}")
    return cast(dict[str, object], document), cast(list[object], entries)


@dataclass(frozen=True)
class Rows:
    """What the file names now, split by what the job was given before on the same day.

    `<job>.given.json` holds the keys of the rows that runs were given today, and is written once a run ended well. So
    a row reaches the reader at least once a day. When the end of a run is unknown, a second post is the price of never
    dropping a row in silence."""

    deployment: LiveSettings
    job: str
    day: str
    new: list[dict[str, object]]
    known: list[dict[str, object]]
    #: How many more are new, and wait for the next start.
    later: int
    #: Today's record once this run has ended well.
    record: bytes
    #: False when today's record could not be read: the container can change it, and it is begun anew.
    history: bool

    @staticmethod
    def key(row: dict[str, object]) -> str:
        kind, item = row["kind"], row["item"]
        if not isinstance(kind, str) or not isinstance(item, str):
            raise ValueError("a row needs a kind and an item")
        return hashlib.sha256(json.dumps([kind, item]).encode()).hexdigest()[:16]

    @classmethod
    def read(cls, deployment: LiveSettings, name: str, job: str, day: str) -> Rows:
        from .fetch_inputs import MAX_BYTES, opened

        given: list[str] = []
        history = True
        with opened(deployment) as folder:
            rows = cast(list[dict[str, object]], listed(agent_folder.read(folder, name, MAX_BYTES), "rows", dict)[1])
            try:
                last, keys = listed(agent_folder.read(folder, f"{job}.given.json", MAX_BYTES), "keys", str)
                given = cast(list[str], keys) if last.get("day") == day else []
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                history = False
        before = set(given)
        waiting = [row for row in rows if cls.key(row) not in before]
        new = waiting[:NEW_ROWS]
        record = json.dumps({"day": day, "keys": [*given, *map(cls.key, new)]}).encode()
        if len(record) > MAX_BYTES:
            raise ValueError("more rows in one day than the next start can read")
        return cls(deployment, job, day, new, [row for row in rows if cls.key(row) in before],
                   len(waiting) - len(new), record, history)

    def _write(self, name: str, data: bytes) -> None:
        from .fetch_inputs import opened

        with opened(self.deployment) as folder:
            agent_folder.write(folder, name, data)

    def give(self) -> None:
        self._write(f"{self.job}.new.json", json.dumps(
            {"new": self.new, "known": self.known, "later": self.later}).encode())

    def given(self) -> None:
        self._write(f"{self.job}.given.json", self.record)


def run(*, settings: Settings, agent: str, job: str, deployment: LiveSettings, command: Runner,
        s3: slot.ObjectStore, build: BuildEnvelope, now: datetime) -> tuple[int, dict[str, object]]:
    """One job run: its exit status and the structured line `main` prints."""
    from .publish_agens_health import publish_envelope

    identity = check_id(agent, job)
    run_id = f"{job}-{now.date().isoformat()}"
    event: dict[str, object] = {"event": "agent_job", "agent": agent, "job": job, "check_id": identity,
                                "run_id": run_id}

    def failed(reason: str, **detail: object) -> tuple[int, dict[str, object]]:
        return 1, {**event, "outcome": "error", "reason": reason, **detail}

    # The next start bounds this run's freshness; read first, so a job with no timer posts nothing.
    calendar, name = installed(deployment, agent, job)
    upcoming = starts(command, calendar, 1) if calendar is not None else None
    if calendar is None or not upcoming:
        return failed("job_timer_missing")

    def done(summary: str) -> tuple[int, dict[str, object]]:
        cadence = max(1, math.ceil((upcoming[0] - now).total_seconds() / 60))
        try:
            envelope = build(check_id=identity, label=label(agent, job), status="ok",
                             summary=f"{label(agent, job)}: {summary}", cadence_minutes=cadence,
                             findings=[{"key": "run_id", "detail": run_id}], now=now)
            publish_envelope(s3, settings, identity, envelope)
        except Exception as error:  # noqa: BLE001 - reported by reason code, never with its text
            return failed("publish_failed", error_type=type(error).__name__)
        return 0, {**event, "outcome": "ok", "published": True}

    rows: Rows | None = None
    if name is not None:
        try:
            rows = Rows.read(deployment, name, job, local_date(calendar, now))
        except (OSError, ValueError, KeyError, TypeError) as error:
            return failed("rows_failed", error_type=type(error).__name__)
        run_id = event["run_id"] = f"{job}-{now.strftime('%Y-%m-%d-%H%M%S.%f')}"
        event.update(new=len(rows.new), known=len(rows.known), later=rows.later, history=rows.history)
        if not rows.new:
            return done(f"nothing new, {len(rows.known)} known")

    inspected = command([settings.podman, "container", "inspect", "--format", "{{json .Config.Entrypoint}}",
                         deployment.container_name], timeout=60)
    try:
        entrypoint = cast(object, json.loads(inspected.stdout)) if inspected.returncode == 0 else None
    except ValueError:
        entrypoint = None
    argv = cast(list[object], entrypoint) if isinstance(entrypoint, list) else []
    if not argv or not all(isinstance(part, str) for part in argv):
        return failed("container_not_running")

    try:
        if rows is not None:
            rows.give()
    except OSError as error:
        return failed("rows_failed", error_type=type(error).__name__)
    try:
        result = command([settings.podman, "exec", deployment.container_name, *cast(list[str], argv),
                          "job", "--config", deployment.config_target, "--job", job, "--run-id", run_id],
                         timeout=EXEC_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return failed("job_timeout")
    except OSError as error:
        return failed("job_not_started", error_type=type(error).__name__)
    if result.returncode != 0:
        return failed("job_failed", exit_code=result.returncode, agens=agens_line(result.stdout),
                      agens_warnings=agens_warnings(result.stdout))
    try:
        if rows is not None:
            rows.given()
    except OSError as error:
        return failed("rows_not_recorded", error_type=type(error).__name__)
    return done(f"run {run_id} done" + (f", {len(rows.new)} new, {rows.later} later" if rows is not None else ""))


def main(argv: list[str] | None = None, *, s3: slot.ObjectStore | None = None) -> int:
    from . import failure_page, slot
    from .publish_agens_health import load_builder
    from .settings import Settings

    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in ("job-condition", "condition"):
        return condition_main(raw[1:], s3=s3)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--job", required=True)
    args = parser.parse_args(argv)
    settings, agents = Settings.load(args.config)
    deployment = agents.get(args.agent)
    if deployment is None or not JOB.fullmatch(args.job):
        parser.refuse("a live agent and a job name are required")
    store, build = s3 or slot.s3_client(settings.region), load_builder()
    status, line = run(settings=settings, agent=args.agent, job=args.job, deployment=deployment,
                       command=slot.run_command, s3=store, build=build, now=datetime.now(timezone.utc))
    failure_page.publish_run_failure(status, line, settings=settings, agents=agents, agent=args.agent,
                                     unit="job", job_name=args.job, s3=store, build=build)
    print(json.dumps(line, sort_keys=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
