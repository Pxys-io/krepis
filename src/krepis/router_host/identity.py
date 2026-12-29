"""Sign the router in to a provider with the AWS role of its host, in place of a stored key.

litellm trades a signed proof of identity for a sign-in, keeps that and renews it before it ends. It has readers for the
proofs of Google, Azure and GitHub, and none for AWS: `proof` is that one. litellm calls it inside each exchange, so a proof
is used at once, and nothing keeps it.

A thread asks litellm for the sign-in each minute, as a call does. That renews it without any call, and it is the router's own
answer to whether the next call has one. The header `krepis-identity` on the model list says so.
"""
from __future__ import annotations

import time
from threading import Event, Thread
from typing import Protocol, cast

from krepis.safe_errors import failure

from .serve import log
from .settings import AWS_PROOF, IDENTITY_HEADER, SignIn

#: litellm renews a sign-in from two minutes before its end.
EVERY_S = 60
#: An answer older than this says nothing about now: the thread hangs or is gone.
FRESH_S = 3 * EVERY_S
#: How long the start of the router waits for the first sign-in. The other providers must not wait for long.
START_S = 10


class _Sts(Protocol):
    def get_web_identity_token(self, *, Audience: list[str], SigningAlgorithm: str, DurationSeconds: int) -> dict[str, str]: ...


def _sts() -> _Sts:
    import boto3  # pyright: ignore[reportMissingTypeStubs]
    from botocore.config import Config  # pyright: ignore[reportMissingTypeStubs]

    # A new session each time: one that found no credentials would go on without them.
    return cast(_Sts, boto3.Session().client("sts", config=Config(connect_timeout=5, read_timeout=5)))  # pyright: ignore[reportUnknownMemberType]


def proof(reference: str) -> str:
    """AWS's signed statement of which role this host has, for the provider that *reference* names."""
    try:
        # The most that AWS gives. Anthropic's sign-in lives twice as long.
        return _sts().get_web_identity_token(Audience=[reference.removeprefix(AWS_PROOF)], SigningAlgorithm="RS256",
                                             DurationSeconds=900)["WebIdentityToken"]
    except Exception as error:
        log("prove_identity", "aws", "failed", reason=failure(error))  # litellm says only that it could not read one
        raise


class Identity:
    def __init__(self, wanted: SignIn) -> None:
        from litellm.llms.base_llm.auth.token_exchange import default_token_exchange_engine

        self._wanted, self._tried = wanted, Event()
        self._worked: bool | None = None
        self._worked_at = float("-inf")
        # The engine takes a reader, but litellm makes the one that its calls use at its import. Under another name in a later
        # litellm this has no effect: then no sign-in works, and the release does not stay.
        setattr(default_token_exchange_engine, "_assertion_reader", proof)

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
        from litellm.llms.anthropic.wif import get_anthropic_wif_token

        try:
            _ = get_anthropic_wif_token(self._wanted.params, self._wanted.address, "")
        except Exception as error:  # noqa: BLE001 - whatever is wrong, the other providers are still served
            if self._worked is not False:
                log("sign_in", self._wanted.address, "failed", reason=failure(error))
            self._worked = False
            return
        if not self._worked:
            log("sign_in", self._wanted.address, "ok")
        self._worked, self._worked_at = True, time.monotonic()
