"""The secret scan's time and outcome in the daily spend export."""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import pytest

from krepis.model_registry import Registry
from krepis.router_probes import spend_export as se
from krepis.router_probes._common import Account, Route

DAY = date(2026, 12, 20)
REGISTRY = {
    "schema_version": 1,
    "models": [
        {"id": "alpha", "provider": "p1", "model": "m-alpha", "route": "direct", "status": "active",
         "reachable_from": ["ec2"], "cost_per_1m_input": 1.0, "cost_per_1m_output": 2.0},
    ],
    "model_groups": {"low": ["alpha"]},
}
ROUTES = {"low": Route("low", False)}
MODELS = se.ServedModels(Registry(Path("registry.yaml"), REGISTRY))


def _row(**over: object) -> dict[str, object]:
    return {
        "status": "success",
        "model_group_requested": "low",
        "model_served": "openai/m-alpha",
        "attempted_fallbacks": 0,
        "spend_usd": 1.0,
        "tokens_prompt": 0,
        "tokens_completion": 0,
        "provider": "p1",
        "scan_seconds": 0.5,
        "scan_failed": False,
        **over,
    }


def _grade(rows: list[dict[str, object]]) -> tuple[Account, se.Record]:
    day = se.Day(DAY)
    for row in rows:
        day.add(row, ROUTES, MODELS)
    account = Account(logging.getLogger("test"), "run")
    return account, se.grade_day(account, day)


def test_scans_are_owed_from_the_traffic_minimum():
    item = f"scans:{DAY}"
    account, record = _grade([_row()] * se.TRAFFIC_MIN_CALLS)
    assert item in account._ends
    assert account._ends[item].outcome == "ok"
    assert account.status == "ok"
    assert record["scans"] == {
        "calls": se.TRAFFIC_MIN_CALLS, "failed": 0, "p99_seconds": 0.5, "max_seconds": 0.5}

    account, record = _grade([_row()] * (se.TRAFFIC_MIN_CALLS - 1))
    assert item not in account._ends
    assert account.status == "ok"
    assert record["scans"] == {
        "calls": se.TRAFFIC_MIN_CALLS - 1, "failed": 0, "p99_seconds": 0.5, "max_seconds": 0.5}


def test_one_refusal_in_a_hundred_is_ok_and_two_is_a_finding():
    item = f"scans:{DAY}"
    account, record = _grade([_row(scan_failed=True)] + [_row()] * 99)
    assert account._ends[item].outcome == "ok"
    assert account.status == "ok"
    assert record["scans"] == {"calls": 100, "failed": 1, "p99_seconds": 0.5, "max_seconds": 0.5}

    account, record = _grade([_row(scan_failed=True)] * 2 + [_row()] * 98)
    end = account._ends[item]
    assert (end.outcome, end.condition) == ("attention", "scans")
    assert account.status == "attention"
    assert [f["key"] for f in account.findings()] == [item]
    assert record["scans"] == {"calls": 100, "failed": 2, "p99_seconds": 0.5, "max_seconds": 0.5}


def test_percentiles_and_max_use_the_days_scan_times():
    account, record = _grade([_row(scan_seconds=seconds) for seconds in range(1, 201)])
    assert account.status == "ok"
    assert record["scans"] == {"calls": 200, "failed": 0, "p99_seconds": 198.0, "max_seconds": 200.0}


def test_a_day_without_scans_has_no_percentiles():
    account, record = _grade([_row(scan_seconds=None, scan_failed=True)] * se.TRAFFIC_MIN_CALLS)
    assert account.status == "ok"
    assert record["scans"] == {"calls": 0, "failed": 0, "p99_seconds": None, "max_seconds": None}


@pytest.mark.parametrize("bad", [True, False, -0.1, float("nan"), float("inf"), float("-inf"), "0.5"])
def test_an_invalid_scan_time_is_not_counted(bad):
    account, record = _grade([_row(scan_seconds=0.5), _row(scan_seconds=bad, scan_failed=True)])
    assert account.status == "ok"
    assert record["scans"] == {"calls": 1, "failed": 0, "p99_seconds": 0.5, "max_seconds": 0.5}


def test_scan_failed_counts_only_when_it_is_exactly_true():
    values = [True, False, 1, 1.0, "true", "True", [1], {"failed": True}]
    account, record = _grade([_row(scan_failed=value) for value in values])
    assert account.status == "ok"
    assert record["scans"] == {
        "calls": len(values), "failed": 1, "p99_seconds": 0.5, "max_seconds": 0.5}
