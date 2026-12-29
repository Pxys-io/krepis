"""Sign the router in to a provider with the AWS role of its host, in place of a stored key.

litellm trades a signed proof of identity for a sign-in, keeps that and renews it before it ends. It has readers for the
proofs of Google, Azure and GitHub, and none for AWS: `proof` is that one. litellm calls it inside each exchange, so a proof
is used at once, and nothing keeps it.

A thread asks litellm for the sign-in each minute, as a call does. That renews it without any call, and it tells how long the
sign-in lasts. The header `krepis-identity` on the model list is `ok` for just that long, also if the thread hangs or ends.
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

        self._wanted, self._tried, self._engine = wanted, Event(), default_token_exchange_engine
        self._worked: bool | None = None
        self._ends = float("-inf")
        # The engine takes a reader, but litellm makes the one that its calls use at its import. Under another name in a later
        # litellm this has no effect: then no sign-in works, and the release does not stay.
        setattr(self._engine, "_assertion_reader", proof)

    def start(self) -> None:
        Thread(target=self._renew, name="router-identity", daemon=True).start()
        _ = self._tried.wait(START_S)

    def header(self) -> tuple[bytes, bytes]:
        return IDENTITY_HEADER.encode(), b"ok" if time.monotonic() < self._ends else b"failed"

    def _renew(self) -> None:
        while True:
            self.sign_in()
            self._tried.set()
            time.sleep(EVERY_S)

    def sign_in(self) -> None:
        try:
            self._ends = self._sign_in()
        except Exception as error:  # noqa: BLE001 - whatever is wrong, the other providers are still served
            if self._worked is not False:
                log("sign_in", self._wanted.address, "failed", reason=failure(error))
            self._worked, self._ends = False, float("-inf")
            return
        if not self._worked:
            log("sign_in", self._wanted.address, "ok")
        self._worked = True

    def _sign_in(self) -> float:
        """When the sign-in that a call would use now ends, on the clock of `time.monotonic`."""
        from litellm.llms.anthropic.wif import build_anthropic_wif_spec, get_anthropic_wif_token, resolve_anthropic_wif_params
        from litellm.llms.base_llm.auth.types import MintedToken

        _ = get_anthropic_wif_token(self._wanted.params, self._wanted.address, "")
        params = resolve_anthropic_wif_params(self._wanted.params)
        kept = self._engine.get_token(build_anthropic_wif_spec(params, self._wanted.address)) if params else None
        if not isinstance(kept, MintedToken) or kept.expires_at is None:
            raise TypeError("litellm does not say how long the sign-in lasts")
        return kept.expires_at
