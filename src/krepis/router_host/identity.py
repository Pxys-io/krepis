"""Sign this host in to Anthropic with its AWS role, for the router, in place of a stored key.

litellm trades a signed proof of identity for a sign-in of up to an hour, but it can't ask AWS for the proof: it reads one
from a file. Its workers share what they get for one in a folder, because Anthropic takes each proof once. So this is one
more worker: it gets a proof, trades it through litellm's own code, and only then puts the proof where the router reads it.
The router finds the sign-in already there. If AWS or Anthropic refuses, for whatever reason, the unit fails and what the
router has stays.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Protocol, cast

from krepis.safe_arguments import ArgumentParser
from krepis.safe_errors import failure, start_logging

from .serve import litellm_environment, log
from .settings import IDENTITY, Deployment, Federation, Router

PROOF_S = 900  # the most that AWS gives


class _Sts(Protocol):
    def get_web_identity_token(self, *, Audience: list[str], SigningAlgorithm: str, DurationSeconds: int) -> dict[str, str]: ...


def sign_in(router: Router) -> None:
    import boto3  # pyright: ignore[reportMissingTypeStubs]

    # What the router itself runs with, before litellm reads it at its import. It would fetch its price list too.
    os.environ.update({**litellm_environment(router), "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
    from litellm.llms.anthropic.wif import get_anthropic_wif_token
    from litellm.llms.base_llm.auth.shared_token_store import default_shared_token_store
    from litellm.llms.base_llm.auth.token_exchange import JwtBearerTokenExchangeEngine

    upstream = router.upstreams[cast(str, router.federated)]
    sts = cast(_Sts, boto3.client("sts", region_name=router.region))  # pyright: ignore[reportUnknownMemberType]
    proof = sts.get_web_identity_token(Audience=[upstream.address], SigningAlgorithm="RS256",
                                       DurationSeconds=PROOF_S)["WebIdentityToken"]
    params = cast(Federation, upstream.federation).litellm_params()
    # The second worker does what the router will: it takes the sign-in from the folder. If that is not there, it trades
    # the proof again, which Anthropic refuses.
    for _ in range(2):
        worker = JwtBearerTokenExchangeEngine(assertion_reader=lambda _ref: proof, shared_store=default_shared_token_store())
        _ = get_anthropic_wif_token(params, upstream.address, "", worker)
    file = Path(IDENTITY)
    # litellm can read it at any moment. mkstemp lets nobody but this user in.
    descriptor, name = tempfile.mkstemp(dir=file.parent)
    with os.fdopen(descriptor, "w", encoding="utf-8") as new:
        _ = new.write(proof)
    _ = Path(name).replace(file)
    log("sign_in", cast(str, router.federated), "ok")


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(prog="python -m krepis.router_host.identity", description=__doc__)
    _ = parser.add_argument("--config", type=Path, required=True)
    try:
        sign_in(Deployment.load(cast(Path, parser.parse_args(argv).config)).router)
    except Exception as error:  # noqa: BLE001 - a traceback would put the exception's own text in the journal
        log("sign_in", "the upstream with a federation", "failed", reason=failure(error))
        return 1
    return 0


if __name__ == "__main__":
    start_logging("krepis.router_host.identity")
    raise SystemExit(main())
