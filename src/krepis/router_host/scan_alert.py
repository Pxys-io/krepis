"""Tell operators what the router finds without making requests wait for delivery."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from threading import Lock
from typing import TypedDict, Unpack

from krepis.safe_errors import failure

from .serve import log


class _Alert(TypedDict):
    source: str
    dedup_window_min: int
    impact: str
    action: str
    auto_fix: str


class Told:
    """Deduplicate queued and delivered findings for each UTC day."""

    def __init__(self, publish: Callable[..., object] | None = None,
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
        self._once(
            f"plan-usage:{plan}", f"The router can't tell how much of the {plan} is used.",
            source="router-plan-usage", dedup_window_min=20 * 60,
            impact="No program starts new work on that plan, so it lies idle.",
            action="Read plan_usage in the router's journal and repair what it names: the limits file, or the plan's meter with its record.",
            auto_fix="The router looks again each time its model list is read.",
        )

    def _once(self, identity: str, message: str, **fields: Unpack[_Alert]) -> None:
        key = (identity, self._clock().astimezone(timezone.utc).date())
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
            publish(message, severity="warning", dedup_key=key[0], identity_key=key[0], **fields)
        except Exception as error:  # noqa: BLE001 - exception text can contain secrets
            self._failed(key, error)

    def _failed(self, key: tuple[str, date], error: Exception) -> None:
        with self._lock:
            self._told.discard(key)
        log("alert", key[0], "failed", reason=failure(error))
