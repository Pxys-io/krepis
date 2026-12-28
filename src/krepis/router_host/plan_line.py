"""Say of each subscription whether new work may start on it now.

A plan's use for the week may be on a straight line: from nothing when its week began to `percent` after `hours`. New work
starts below that line. At or above it a caller waits until the line has caught up, or takes its next model. Work that has
begun goes on: the router says how things stand and refuses nothing for it.

The gate puts the answer on the model list, which a program reads before it starts, as the header `krepis-plan-usage`:
one JSON object by the plan's mode, `{"open": true}`, `{"open": false, "resets_at": …}`, or `{"open": null}` if the use
or the line can't be told. Then nothing may start either.
"""
from __future__ import annotations

import json
import time
import tomllib
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Protocol, cast

from pydantic import AwareDatetime, BaseModel, Field

from krepis.safe_errors import failure

from .serve import log
from .settings import PlanUsage

HEADER = b"krepis-plan-usage"
#: The table of the limits file that holds the line.
TABLE = "x-usage-line"
#: A record older than this says nothing about now.
FRESH = timedelta(hours=6)
#: How long to keep what was read, and how soon to look again after a failure.
KEEP_S, RETRY_S = 300, 30

Number = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Line(BaseModel):
    percent: Annotated[float, Field(gt=0, le=100)]
    hours: Annotated[float, Field(gt=0, le=168)]


class Week(BaseModel):
    used_percent: Number
    week_start: AwareDatetime
    resets_at: AwareDatetime


class Record(BaseModel):
    """What a plan's meter wrote last."""

    utc: AwareDatetime
    weekly: Week


class _Body(Protocol):
    def read(self) -> bytes: ...


class _Store(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, _Body]: ...


def _store() -> _Store:
    import boto3  # pyright: ignore[reportMissingTypeStubs]
    from botocore.config import Config  # pyright: ignore[reportMissingTypeStubs]

    # A program waits for the model list for five seconds.
    quick = Config(connect_timeout=1, read_timeout=2, retries={"total_max_attempts": 1})
    return cast(_Store, boto3.client("s3", config=quick))  # pyright: ignore[reportUnknownMemberType]


def standing(record: Record, line: Line, now: datetime) -> dict[str, object]:
    """Whether new work may start, and if not, when the line reaches what is used, or the next week begins."""
    week = record.weekly
    if not now - FRESH <= record.utc or not week.week_start <= now < week.resets_at:
        return {"open": None}
    until = week.resets_at
    if week.used_percent < line.percent:
        until = min(until, week.week_start + timedelta(hours=week.used_percent * line.hours / line.percent))
    if now >= until:
        return {"open": True}
    return {"open": False, "resets_at": until.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


class PlanLine:
    def __init__(self, usage: PlanUsage, store: Callable[[], _Store] = _store,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self._usage, self._store, self._clock = usage, store, clock
        self._kept: dict[str, tuple[float, Record | None]] = {}

    def header(self) -> tuple[bytes, bytes]:
        return HEADER, json.dumps({mode: self._plan(mode) for mode in self._usage.records}).encode()

    def _plan(self, mode: str) -> dict[str, object]:
        try:
            limits = tomllib.loads(Path(self._usage.limits).read_text(encoding="utf-8"))
            line = Line.model_validate(limits[TABLE])
        except Exception as error:  # noqa: BLE001 - another product's file: whatever is wrong with it, no work starts
            log("plan_usage", "limits", "failed", reason=failure(error))
            return {"open": None}
        if (record := self._record(mode)) is None:
            return {"open": None}
        said = standing(record, line, self._clock())
        if said["open"] is None:
            log("plan_usage", mode, "stale", recorded=record.utc.isoformat())
        return said

    def _record(self, mode: str) -> Record | None:
        until, record = self._kept.get(mode, (0.0, None))
        if time.monotonic() < until:
            return record
        bucket, _, key = self._usage.records[mode].removeprefix("s3://").partition("/")
        try:
            record = Record.model_validate_json(self._store().get_object(Bucket=bucket, Key=key)["Body"].read())
        except Exception as error:  # noqa: BLE001 - without a record no work starts, and the model list is still served
            record = None
            log("plan_usage", mode, "failed", reason=failure(error))
        self._kept[mode] = time.monotonic() + (KEEP_S if record else RETRY_S), record
        return record
