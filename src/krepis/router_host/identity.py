"""Sign the router in to a provider with the AWS role of its host, in place of a stored key.

litellm trades a signed proof of identity for a sign-in and renews that before it ends, but it can't ask AWS for the proof:
it reads one from a file, and the provider takes each proof once. So this thread of the router writes a new proof each
minute, and then asks litellm for the sign-in, as a call does. That keeps the sign-in renewed without any call, and it is the
router's own answer to whether the next call has one. The header `krepis-identity` on the model list says so.
"""
from __future__ import annotations

import os
import time
from functools import cache
from pathlib import Path
from threading import Event, Thread
from typing import Protocol, cast

from krepis.safe_errors import failure

from .serve import log
from .settings import IDENTITY_HEADER, PROOF, SignIn

#: litellm renews a sign-in from two minutes before its end, so each time with a proof that is not used yet.
EVERY_S = 60
#: An answer older than this says nothing about now: the thread hangs or is gone.
FRESH_S = 3 * EVERY_S
#: How long the start of the router waits for the first sign-in. The other providers must not wait for long.
START_S = 10


class _Sts(Protocol):
    def get_web_identity_token(self, *, Audience: list[str], SigningAlgorithm: str, DurationSeconds: int) -> dict[str, str]: ...


@cache
def _sts() -> _Sts:
    import boto3  # pyright: ignore[reportMissingTypeStubs]
    from botocore.config import Config  # pyright: ignore[reportMissingTypeStubs]

    return cast(_Sts, boto3.client("sts", config=Config(connect_timeout=5, read_timeout=5)))  # pyright: ignore[reportUnknownMemberType]


class Identity:
    def __init__(self, wanted: SignIn) -> None:
        self._wanted, self._tried = wanted, Event()
        self._worked: bool | None = None
        self._worked_at = float("-inf")

    def start(self) -> None:
        Thread(target=self._renew, name="router-identity", daemon=True).start()
        _ = self._tried.wait(START_S)

    def header(self) -> tuple[bytes, bytes]:
        fresh = time.monotonic() - self._worked_at < FRESH_S
        return IDENTITY_HEADER.encode(), b"ok" if self._worked and fresh else b"failed"

    def _renew(self) -> None:
        while True:
            self.sign_in()
            self._tried.set()
            time.sleep(EVERY_S)

    def sign_in(self) -> None:
        try:
            self._sign_in()
        except Exception as error:  # noqa: BLE001 - whatever is wrong, the other providers are still served
            if self._worked is not False:
                log("sign_in", self._wanted.address, "failed", reason=failure(error))
            self._worked = False
            return
        if not self._worked:
            log("sign_in", self._wanted.address, "ok")
        self._worked, self._worked_at = True, time.monotonic()

    def _sign_in(self) -> None:
        from litellm.llms.anthropic.wif import get_anthropic_wif_token

        proof = _sts().get_web_identity_token(Audience=[self._wanted.address], SigningAlgorithm="RS256",
                                              DurationSeconds=900)["WebIdentityToken"].strip()
        if not proof:  # litellm would notice only when it needs the next sign-in
            raise ValueError("AWS gave an empty proof")
        new = Path(f"{PROOF}.new")
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
            _ = file.write(proof)
        _ = new.replace(PROOF)  # litellm can read it at any moment
        _ = get_anthropic_wif_token(self._wanted.params, self._wanted.address, "")
