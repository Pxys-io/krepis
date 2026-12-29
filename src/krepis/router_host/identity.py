"""Write the proof of this host's AWS role with which litellm signs in to Anthropic, in place of a stored key.

litellm trades the proof for a sign-in and renews that by itself, but it can't ask AWS for the proof: it reads one from a
file. The router's unit runs this before each start, and a timer runs it every few minutes. Anthropic takes each proof once,
so this first signs in with one, through litellm's own code, and then writes a new one. If AWS gives no proof or Anthropic
refuses it, for whatever reason, the unit fails within minutes, and the last proof stays.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Protocol, cast

from krepis.safe_arguments import ArgumentParser
from krepis.safe_errors import failure, start_logging

from .serve import log
from .settings import IDENTITY, RUNTIME, Deployment, Federation, Router

PROOF_S = 900  # the most that AWS gives


class _Sts(Protocol):
    def get_web_identity_token(self, *, Audience: list[str], SigningAlgorithm: str, DurationSeconds: int) -> dict[str, str]: ...


def _sign_in(address: str, federation: Federation, proof: Path) -> None:
    """Raises if Anthropic does not take *proof*. The sign-in itself is not kept: the router gets its own."""
    # litellm reads a proof only from a folder named here, and else fetches its price list when it is imported.
    os.environ.update({"LITELLM_OIDC_ALLOWED_CREDENTIAL_DIRS": str(proof.parent), "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
    from litellm.llms.anthropic.wif import get_anthropic_wif_token

    _ = get_anthropic_wif_token({**federation.model_dump(), "anthropic_identity_token_file": str(proof)}, address, "")


def write(router: Router, folder: Path = Path(RUNTIME)) -> None:
    import boto3  # pyright: ignore[reportMissingTypeStubs]

    if not folder.is_dir():
        log("write_identity", IDENTITY, "router_stopped")
        return
    upstream = router.upstreams[cast(str, router.federated)]
    sts = cast(_Sts, boto3.client("sts", region_name=router.region))  # pyright: ignore[reportUnknownMemberType]
    # A folder that nobody but this user can enter. In the router's own, so that the last step is a rename.
    with tempfile.TemporaryDirectory(dir=folder) as private:
        proof = Path(private) / "identity"

        def ask_aws() -> None:
            answer = sts.get_web_identity_token(Audience=[upstream.address], SigningAlgorithm="RS256", DurationSeconds=PROOF_S)
            _ = proof.write_text(answer["WebIdentityToken"], encoding="utf-8")

        ask_aws()
        _sign_in(upstream.address, cast(Federation, upstream.federation), proof)
        ask_aws()
        proof.chmod(0o600)
        _ = proof.replace(folder / Path(IDENTITY).name)  # litellm can read it at any moment
    log("write_identity", IDENTITY, "ok")


def main(argv: list[str] | None = None) -> int:
    parser = ArgumentParser(prog="python -m krepis.router_host.identity", description=__doc__)
    _ = parser.add_argument("--config", type=Path, required=True)
    try:
        write(Deployment.load(cast(Path, parser.parse_args(argv).config)).router)
    except Exception as error:  # noqa: BLE001 - a traceback would put the exception's own text in the journal
        log("write_identity", IDENTITY, "failed", reason=failure(error))
        return 1
    return 0


if __name__ == "__main__":
    start_logging("krepis.router_host.identity")
    raise SystemExit(main())
