"""Request findings alert once, without delaying requests or leaking secret text."""
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock

import pytest

from krepis import alerts
from krepis.router_host.scan_alert import Told
from tests.test_alerts import fake_boto3_with_s3  # noqa: F401 - the alert library's own fake of its stores


def test_a_caller_that_repeats_a_secret_is_told_once_not_per_request():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    publish = Mock()
    told = Told(publish, clock=lambda: now)
    try:
        for _ in range(10):
            told.found("caller", "/responses", ["rule-b", "rule-a"])
        told.found("caller", "/chat/completions", ["rule-a", "rule-b"])
        told.found("caller", "/responses", ["rule-c"])
        told.found("another", "/responses", ["rule-a", "rule-b"])
        told._worker.submit(lambda: None).result(timeout=5)
        assert publish.call_count == 3
        now += timedelta(days=1)
        told.found("caller", "/responses", ["rule-b", "rule-a"])
        told._worker.submit(lambda: None).result(timeout=5)
        assert publish.call_count == 4
        assert publish.call_args.kwargs["dedup_key"] == "request-scan:caller:rule-a,rule-b"
        assert publish.call_args.kwargs["dedup_window_min"] == 10080
    finally:
        told._worker.shutdown(wait=True)


def test_an_alert_that_fails_never_reaches_the_request_and_is_tried_again(capsys):
    publish = Mock(side_effect=RuntimeError("secret exception text"))
    told = Told(publish)
    try:
        told.found("caller", "/responses", ["rule"])
        told._worker.submit(lambda: None).result(timeout=5)
        output = capsys.readouterr().err
        assert len(output.splitlines()) == 1
        assert '"step": "alert"' in output and "request-scan:caller:rule" in output
        assert '"outcome": "failed"' in output
        assert "RuntimeError" in output
        assert "secret exception text" not in output
        told.found("caller", "/responses", ["rule"])
        told._worker.submit(lambda: None).result(timeout=5)
        assert publish.call_count == 2
    finally:
        told._worker.shutdown(wait=True)


def test_an_alert_names_the_caller_and_rule_only():
    publish = Mock()
    told = Told(publish)
    try:
        told.found(None, "/responses", ["rule"])
    finally:
        told._worker.shutdown(wait=True)
    message = publish.call_args.args[0]
    fields = publish.call_args.kwargs
    assert "unnamed" in message and "/responses" in message and "rule" in message
    assert fields["dedup_key"] == fields["identity_key"] == "request-scan:unnamed:rule"
    assert fields["severity"] == "warning"
    assert fields["source"] == "router-request-scan"
    assert all(isinstance(value, str) and value for value in
               (message, fields["impact"], fields["action"], fields["auto_fix"]))
    assert "rotate" in fields["action"]


@pytest.mark.chat_cooldown
def test_a_plan_that_stays_idle_is_forgotten_after_one_message_or_a_failed_one(monkeypatch, fake_boto3_with_s3):  # noqa: F811
    """Through the library's own memory of what it sent."""
    class Clock(datetime):
        now_at = datetime(2026, 1, 1, 15, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.now_at.astimezone(tz)

    chat = Mock(side_effect=[alerts.ChannelResult(ok=ok) for ok in (False, True, True)])
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3_with_s3[0])
    monkeypatch.setattr(alerts._dedup, "datetime", Clock)
    monkeypatch.setattr(alerts, "_publish_telegram", chat)
    monkeypatch.setattr(alerts.fleet_events, "emit_alert_event", lambda **_: True)
    told, sent = Told(clock=Clock.now), []
    for hours in (0, 1, 2, 8, 9, 10, 23):  # from 15:00: the first message fails, and the day ends after nine hours
        Clock.now_at = datetime(2026, 1, 1, 15, tzinfo=timezone.utc) + timedelta(hours=hours)
        told.use_unknown("claude-plan")
        told._worker.submit(lambda: None).result(timeout=5)
        sent.append(chat.call_count)
    told._worker.shutdown(wait=True)
    assert sent == [1, 2, 2, 2, 3, 3, 3]
    assert "claude-plan" in chat.call_args.args[0] and "plan_usage" in chat.call_args.args[0]


def test_a_slow_alert_does_not_hold_up_a_request():
    started, release = Event(), Event()

    def publish(*args, **kwargs):
        started.set()
        release.wait()

    told = Told(publish)
    request = ThreadPoolExecutor(max_workers=1)
    try:
        returned = request.submit(told.found, "caller", "/responses", ["rule"])
        assert started.wait(timeout=5)
        returned.result(timeout=5)
        assert not release.is_set()
    finally:
        release.set()
        request.shutdown(wait=True)
        told._worker.shutdown(wait=True)


def test_alerts_import_without_litellm_or_loading_the_publisher():
    result = subprocess.run(
        [sys.executable, "-c", "import sys; sys.modules['litellm'] = None; "
         "from krepis.router_host.scan_alert import Told; Told(); "
         "assert 'krepis.alerts' not in sys.modules"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
