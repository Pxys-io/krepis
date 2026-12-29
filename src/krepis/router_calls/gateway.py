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


def row(entry: dict[str, object]) -> dict[str, object] | None:
    """The call of one journal entry in the columns of schema.sql; None for any other line."""
    text = entry["MESSAGE"]
    if not isinstance(text, str) or not text.startswith("{"):  # systemd's own lines, and one that is no text
        return None
    line = cast("dict[str, object]", json.loads(text))
    app, operation = line.get("agentgateway.user"), line.get("gen_ai.operation.name")
    # A line without a user is a caller that the router doesn't know. Counting tokens and reading a list are free.
    if line.get("scope") != "request" or not app or line["http.method"] != "POST" or operation == "count_tokens":
        return None
    ended = datetime.fromisoformat(cast(str, line["time"]))
    provider = line.get("gen_ai.provider.name")
    read, cached, written, out = (cast(int, line.get(f"gen_ai.usage.{name}_tokens", 0))
                                  for name in ("input", "cache_read.input", "cache_creation.input", "output"))
    if provider == "claude-plan":
        read += cached + written  # As Anthropic counts them, input tokens are only those outside the cache. The other lines hold all.
    asked = line.get("agw.ai.original_model")
    return {
        "request_id": entry["__CURSOR"], "started_at": (ended - timedelta(
            milliseconds=float(cast(str, line["duration"]).removesuffix("ms")))).isoformat(), "ended_at": ended.isoformat(),
        "status": "success" if cast(int, line["http.status"]) < 400 else "failure", "call_type": operation or "refused",
        # LiteLLM's name for the plan of Codex, which the readers of this table know.
        "provider": "chatgpt" if provider == "chatgpt-plan" else provider,
        "model": line.get("gen_ai.request.model") or asked or "unknown-model", "group_asked": asked, "app": app, "fallbacks": 0,
        "spend_usd": float(cast(str, line.get("agw.ai.usage.cost.total", "0"))), "input_tokens": read, "output_tokens": out,
        "total_tokens": read + out, "cached_tokens": cached,
    }


def entries(unit: str) -> Iterator[dict[str, object]]:
    with subprocess.Popen(["journalctl", "--unit", unit, "--since", f"-{DAYS}d", "--output", "json", "--output-fields", "MESSAGE",
                           "--quiet"], stdout=subprocess.PIPE) as journal:
        assert journal.stdout
        yield from map(json.loads, journal.stdout)
    if journal.returncode:
        raise RuntimeError(f"journalctl ended with {journal.returncode}")


def copy(cursor: Cursor, table: str, unit: str) -> int:
    """How many calls the journal holds. All of them are in our table afterwards."""
    calls = lines = 0
    journal = entries(unit)
    while batch := [*islice(journal, BATCH)]:
        lines += len(batch)
        rows = [call for entry in batch if (call := row(entry))]
        calls += len(rows)
        cursor.execute(f"INSERT INTO {table} SELECT * FROM json_populate_recordset(NULL::{table}, %s) ON CONFLICT DO NOTHING",
                       (json.dumps(rows),))
    if not lines:  # The deploy's check asks the router all day, so it always has some.
        raise RuntimeError(f"the journal shows no line of {unit}")
    return calls
