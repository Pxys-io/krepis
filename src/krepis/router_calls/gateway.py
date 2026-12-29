"""Copy the calls of the new router, agentgateway, from its lines in this host's journal into our table.

Each run reads the last days again, and a call that our table holds stays as it is. So a missed run needs no repair.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta
from itertools import islice
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from .sync import Cursor

DAYS = 3
BATCH = 1000
#: The deploy's check asks the router every half hour, so a longer silence means that its lines are missing.
SILENCE = timedelta(hours=2)


def request(entry: dict[str, object]) -> dict[str, object] | None:
    """agentgateway's line about a request; None for its other lines and systemd's."""
    text = entry["MESSAGE"]
    line = cast("dict[str, object]", json.loads(text)) if isinstance(text, str) and text.startswith("{") else {}
    return line if line.get("scope") == "request" else None


def row(cursor: object, line: dict[str, object]) -> dict[str, object] | None:
    """The call in the columns of schema.sql; None for a request that is none."""
    app, operation = line.get("agentgateway.user"), line.get("gen_ai.operation.name")
    # A line without a user is a caller that the router doesn't know. Counting tokens and reading a list are free.
    if not app or line["http.method"] != "POST" or operation == "count_tokens":
        return None
    ended = datetime.fromisoformat(cast(str, line["time"]))
    provider = line.get("gen_ai.provider.name")
    read, cached, written, out = (cast(int, line.get(f"gen_ai.usage.{name}_tokens", 0))
                                  for name in ("input", "cache_read.input", "cache_creation.input", "output"))
    if provider == "claude-plan":
        read += cached + written  # As Anthropic counts them, input tokens are only those outside the cache. The other lines hold all.
    if not {"gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"} <= line.keys():  # Half a count is none, which is 0 here.
        read = cached = out = 0
    asked = line.get("agw.ai.original_model")
    return {
        "request_id": cursor, "started_at": (ended - timedelta(
            milliseconds=float(cast(str, line["duration"]).removesuffix("ms")))).isoformat(), "ended_at": ended.isoformat(),
        "status": "success" if cast(int, line["http.status"]) < 400 else "failure", "call_type": operation or "refused",
        # LiteLLM's name for the plan of Codex, which the readers of this table know.
        "provider": "chatgpt" if provider == "chatgpt-plan" else provider,
        "model": line.get("gen_ai.response.model") or line.get("gen_ai.request.model") or asked or "unknown-model", "group_asked": asked, "app": app, "fallbacks": 0,
        "spend_usd": float(cast(str, line.get("agw.ai.usage.cost.total", "0"))), "input_tokens": read, "output_tokens": out,
        "total_tokens": read + out, "cached_tokens": cached,
    }


def entries(unit: str) -> Iterator[dict[str, object]]:
    with subprocess.Popen(["journalctl", "--unit", unit, "--since", f"-{DAYS}d", "--output", "json", "--output-fields", "MESSAGE",
                           "--all", "--quiet"], stdout=subprocess.PIPE) as journal:
        assert journal.stdout
        yield from map(json.loads, journal.stdout)
    if journal.returncode:
        raise RuntimeError(f"journalctl ended with {journal.returncode}")


def copy(cursor: Cursor, table: str, unit: str, now: datetime) -> int:
    """How many calls the journal holds. All of them are in our table afterwards."""
    calls, newest = 0, now - timedelta(days=DAYS)
    journal = entries(unit)
    while batch := [*islice(journal, BATCH)]:
        requests = [(entry["__CURSOR"], line) for entry in batch if (line := request(entry))]
        newest = max([newest, *(datetime.fromisoformat(cast(str, line["time"])) for _, line in requests)])
        rows = [call for at, line in requests if (call := row(at, line))]
        calls += len(rows)
        cursor.execute(f"INSERT INTO {table} SELECT * FROM json_populate_recordset(NULL::{table}, %s) ON CONFLICT DO NOTHING",
                       (json.dumps(rows),))
    if now - newest > SILENCE:
        raise RuntimeError(f"the journal shows no request to {unit} since {newest:%Y-%m-%d %H:%M} UTC")
    return calls
