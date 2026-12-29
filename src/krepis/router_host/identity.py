"""Write the proof of this host's AWS role with which litellm signs in to Anthropic, in place of a stored key.

litellm trades the proof for a sign-in and renews that by itself, but it can't ask AWS for the proof: it reads one from a
file. The router's unit runs this before each start, and a timer runs it every few minutes, because each proof is taken once.
Whether the provider takes them is what the hourly check of every model finds out (`krepis.router_probes`).
"""
from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Protocol, cast

from krepis.safe_arguments import ArgumentParser
from krepis.safe_errors import failure, start_logging

from .serve import log
from .settings import IDENTITY, RUNTIME, Deployment, Router

PROOF_S = 900  # the most that AWS gives
PROOF = re.compile(r"[\w-]+\.[\w-]+\.[\w-]+", re.ASCII)  # a signed JWT


class _Sts(Protocol):
    def get_web_identity_token(self, *, Audience: list[str], SigningAlgorithm: str, DurationSeconds: int) -> dict[str, str]: ...


def write(router: Router, folder: Path = Path(RUNTIME)) -> None:
    import boto3  # pyright: ignore[reportMissingTypeStubs]

    if not folder.is_dir():
        log("write_identity", IDENTITY, "router_stopped")
        return
    sts = cast(_Sts, boto3.client("sts", region_name=router.region))  # pyright: ignore[reportUnknownMemberType]
    proof = sts.get_web_identity_token(Audience=[router.upstreams[cast(str, router.federated)].address],
                                       SigningAlgorithm="RS256", DurationSeconds=PROOF_S)["WebIdentityToken"]
    if not PROOF.fullmatch(proof):
        raise ValueError("AWS answered without a proof")
    # litellm can read it at any moment. mkstemp lets nobody but this user in.
    descriptor, name = tempfile.mkstemp(dir=folder)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        _ = file.write(proof)
    _ = Path(name).replace(folder / Path(IDENTITY).name)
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
