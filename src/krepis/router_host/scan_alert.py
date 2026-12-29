"""Tell operators what the router finds without making requests wait for delivery."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from threading import Lock
from typing import TYPE_CHECKING, TypedDict, Unpack

from krepis.safe_errors import failure

from .serve import log

if TYPE_CHECKING:
    from krepis.alerts import PublishResult


class _Unread(RuntimeError):
    """The chat did not take the alert."""


class _Alert(TypedDict):
    source: str
    dedup_window_min: int
    impact: str
    action: str
    auto_fix: str


class Told:
    """Deduplicate queued and delivered findings for each UTC day."""

    def __init__(self, publish: Callable[..., PublishResult] | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self._publish = publish
        self._clock = clock
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="alert")
        self._lock = Lock()
        self._told: set[tuple[str, date]] = set()

    def found(self, caller: str | None, route: str, rules: Sequence[str]) -> None:
        name, named = caller or "unnamed", sorted(set(rules))
        self._once(
            f"request-scan:{name}:{','.join(named)}",
            f"Caller {name} sent a secret on route {route}; rules: {', '.join(named)}.",
            source="router-request-scan", dedup_window_min=7 * 24 * 60,
            impact="A prompt contained a secret; the router removed it or refused the request.",
            action=f"Find where {name} puts a secret in its prompt, take it out, "
                   "and rotate the secret if it was stored or sent before.",
            auto_fix="The router removes secrets it can redact and refuses the rest; "
                     "it cannot repair the caller or rotate its secrets.",
        )

    def use_unknown(self, plan: str) -> None:
        # The day is part of the name, so a fault that lasts is told again on the next day, however late it was today.
        self._once(
            f"plan-usage:{plan}:{self._today()}", f"The router can't tell how much of the {plan} is used.",
            source="router-plan-usage", dedup_window_min=24 * 60,
            impact="No program starts new work on that plan, so it lies idle.",
            action="Read plan_usage in the router's journal and repair what it names: the limits file, or the plan's meter with its record.",
            auto_fix="The router looks again each time its model list is read.",
        )

    def _today(self) -> date:
        return self._clock().astimezone(timezone.utc).date()

    def _once(self, identity: str, message: str, **fields: Unpack[_Alert]) -> None:
        key = (identity, self._today())
        with self._lock:
            if key in self._told:
                return
            self._told.add(key)
        try:
            self._worker.submit(self._tell, key, message, fields)
        except Exception as error:  # noqa: BLE001 - alert failures must not refuse requests
            self._failed(key, error)

    def _tell(self, key: tuple[str, date], message: str, fields: _Alert) -> None:
        try:
            publish = self._publish
            if publish is None:
                from krepis.alerts import publish
            sent = publish(message, severity="warning", dedup_key=key[0], identity_key=key[0], chat_cooldown="key", **fields)
            # With this key the library calls it a repeat only once the chat has it. The topic and the event log have no reader.
            if not (sent.telegram.ok or sent.dedup_skipped):
                raise _Unread
        except Exception as error:  # noqa: BLE001 - exception text can contain secrets
            self._failed(key, error)

    def _failed(self, key: tuple[str, date], error: Exception) -> None:
        with self._lock:
            self._told.discard(key)
        log("alert", key[0], "failed", reason=failure(error))
