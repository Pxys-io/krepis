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
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from krepis.safe_arguments import ArgumentParser
from krepis.strict_config import json_document

from . import agent_folder
from .context import CHECK, JOB, LiveJob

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


def service_name(agent: str, job: str) -> str:
    """The explicit service instance of a job with a `run_when` condition."""
    return f"agent-job-{agent}@{job}.service"


def is_job_service(agent: str, name: str) -> bool:
    """Whether `name` is one of this agent's explicit job service instances (not the template)."""
    prefix = f"agent-job-{agent}@"
    return (name.startswith(prefix) and name.endswith(".service")
            and JOB.fullmatch(name[len(prefix):-len(".service")]) is not None)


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


def _check_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else None


def condition_decision(document: object, *, check: str, now: datetime) -> bool | None:
    """Whether a job's `run_when` check says to skip: True for `ok` with no findings, False to run,
    None when the record is unreadable or stale and must never silently skip."""
    if not isinstance(document, dict):
        return None
    row = cast(dict[str, object], document)
    if "check_id" in row and row["check_id"] != check:
        return None
    if "valid_until" in row:
        until = _check_time(row["valid_until"])
        if until is None or now > until:
            return None
    elif "ran_at" in row or "cadence_minutes" in row:
        # fleet_check_result only supplies valid_until with explicit grace. Otherwise use the
        # advertised cadence (null for event-driven checks); minimal records have neither field.
        ran_at = _check_time(row.get("ran_at"))
        if ran_at is None or ran_at > now or "cadence_minutes" not in row:
            return None
        cadence = row["cadence_minutes"]
        if cadence is not None and (
                type(cadence) is not int or cadence <= 0 or (now - ran_at).total_seconds() / 60 > cadence):
            return None
    status = row.get("status")
    if not isinstance(status, str):
        return None
    if status == "unknown":
        return False
    if status not in ("ok", "attention", "error"):
        return None
    findings = row.get("findings", [])
    if not isinstance(findings, list):
        return None
    if status == "ok":
        return len(cast(list[object], findings)) == 0
    return False


def read_condition(s3: slot.ObjectStore, settings: Settings, check: str, now: datetime) -> bool | None:
    """Read the check's `latest.json`; None for any failure, malformed record or stale/foreign record."""
    try:
        response = s3.get_object(Bucket=settings.bucket, Key=settings.check_path(f"{check}/latest.json"))
        body = cast(BinaryIO, response["Body"])
        try:
            document = json_document(body.read().decode())
        finally:
            body.close()
    except Exception:  # noqa: BLE001 - unreadable never silently skips; the caller logs the fixed reason
        return None
    return condition_decision(document, check=check, now=now)


def condition(*, settings: Settings, agent: str, job: str, deployment: LiveSettings, check: str,
              s3: slot.ObjectStore, build: BuildEnvelope, command: Runner,
              now: datetime) -> tuple[int, dict[str, object]]:
    """One `job-condition` decision: exit 1 when the check has no findings (after refreshing the job's
    freshness envelope with `skipped: true`), else 0 so the job runs. Every internal failure returns 0
    and logs a fixed reason rather than systemd's skip exit status."""
    event: dict[str, object] = {"event": "agent_job", "outcome": "error"}
    decision = read_condition(s3, settings, check, now)
    if decision is None:
        return 0, {**event, "reason": "condition_unreadable"}
    if not decision:
        return 0, {}
    calendar, _ = installed(deployment, agent, job)
    upcoming = starts(command, calendar, 1) if calendar is not None else None
    if calendar is None or not upcoming:
        return 0, {**event, "reason": "job_timer_missing"}
    cadence = max(1, math.ceil((upcoming[0] - now).total_seconds() / 60))
    identity = check_id(agent, job)
    try:
        from .publish_agens_health import publish_envelope

        envelope = build(check_id=identity, label=label(agent, job), status="ok",
                         summary=f"{label(agent, job)}: skipped, {check} had no findings",
                         cadence_minutes=cadence, findings=[], now=now)
        envelope["skipped"] = True
        publish_envelope(s3, settings, identity, envelope)
    except Exception as error:  # noqa: BLE001 - fixed error class only; fall through to run the job
        return 0, {**event, "reason": "skip_publish_failed", "error_type": type(error).__name__}
    return 1, {"event": "agent_job", "outcome": "skipped", "reason": "no_findings"}


def condition_main(argv: list[str] | None = None, *, s3: slot.ObjectStore | None = None,
                   build: BuildEnvelope | None = None, command: Runner | None = None,
                   now: datetime | None = None) -> int:
    """`python -m krepis.agent_slot job-condition --check <id> ...`: the job unit's ExecCondition."""
    from . import slot
    from .publish_agens_health import load_builder
    from .settings import Settings

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--check", required=True)
    args = parser.parse_args(argv)
    if not CHECK.fullmatch(args.check):
        parser.refuse("a job condition check id is required")
    try:
        settings, agents = Settings.load(args.config)
        deployment = agents.get(args.agent)
        if deployment is None or not JOB.fullmatch(args.job):
            raise ValueError("a live agent and a job name are required")
        store = s3 if s3 is not None else slot.s3_client(settings.region)
        builder = build if build is not None else load_builder()
        clock = now if now is not None else datetime.now(timezone.utc)
        status, line = condition(settings=settings, agent=args.agent, job=args.job, deployment=deployment,
                                 check=args.check, s3=store, build=builder,
                                 command=command if command is not None else slot.run_command, now=clock)
    except Exception:  # noqa: BLE001 - never exit 1 (systemd's skip) or print exception text
        print(json.dumps({"event": "agent_job", "outcome": "error", "reason": "condition_unreadable"}, sort_keys=True))
        return 0
    if line:
        print(json.dumps(line, sort_keys=True))
    return status


def main(argv: list[str] | None = None, *, s3: slot.ObjectStore | None = None) -> int:
    from . import failure_page, slot
    from .publish_agens_health import load_builder
    from .settings import Settings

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
