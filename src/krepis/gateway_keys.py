"""Brings the model gateway's keys from AWS into files in memory. A timer runs it; agentgateway reads a file again when it changes.

Each key that fails keeps its old file and stops no other one, and the run ends with 1. For Claude no key is stored: Anthropic trades
AWS's signed proof of this host's role for a token (OAuth's grant for signed tokens, RFC 7523).
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Protocol, cast

import requests
from pydantic import Field

from krepis.agent_slot.secret_files import ssm_secret
from krepis.agent_slot.settings import StrictModel
from krepis.edge_keys import key_of
from krepis.safe_errors import failure
from krepis.strict_config import yaml_document


class SignIn(StrictModel):
    address: str = Field(description="Where the proof is traded; https://<host>/v1/oauth/token.")
    audience: str
    ids: dict[str, str] = Field(description="What Anthropic's console shows for the rule that trusts this host's role. No secrets.")


class Settings(StrictModel):
    region: str
    keys: dict[str, str] = Field(description="File name to SSM parameter.")
    callers: dict[str, str] = Field(description="Variable to the SSM parameter of a caller's token. The file `callers` gets the hash of its key.")
    sign_ins: dict[str, SignIn] = Field(description="File name to the sign-in whose token it gets.")


class _Sts(Protocol):
    def get_web_identity_token(self, *, Audience: list[str], SigningAlgorithm: str, DurationSeconds: int) -> dict[str, str]: ...


def proof(audience: str, region: str) -> str:
    """For five minutes: it can't outlive the role's credentials, and a host gets new ones only five minutes before the old ones end."""
    import boto3  # pyright: ignore[reportMissingTypeStubs]

    sts = cast(_Sts, boto3.client("sts", region_name=region))  # pyright: ignore[reportUnknownMemberType]
    return sts.get_web_identity_token(Audience=[audience], SigningAlgorithm="RS256", DurationSeconds=300)["WebIdentityToken"]


def token(sign_in: SignIn, region: str) -> str:
    """Anthropic lets it live twice as long as the proof."""
    grant = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": proof(sign_in.audience, region), **sign_in.ids}
    answer = requests.post(sign_in.address, json=grant, timeout=20)
    answer.raise_for_status()
    return cast("dict[str, str]", answer.json())["access_token"]


def callers(settings: Settings) -> str:
    tokens = {name: ssm_secret(parameter, region=settings.region).strip() for name, parameter in settings.callers.items()}
    if not all(tokens.values()):
        raise ValueError("an empty token")
    # The key that the edge sends for it.
    return "".join(f"{name}=sha256:{hashlib.sha256(key_of(token).encode()).hexdigest()}\n" for name, token in tokens.items())


def bring(settings: Settings, folder: Path) -> int:
    files: dict[str, Callable[[], str]] = {
        **{name: partial(ssm_secret, key, region=settings.region) for name, key in settings.keys.items()},
        **{name: partial(token, sign_in, settings.region) for name, sign_in in settings.sign_ins.items()},
        "callers": partial(callers, settings),
    }
    failed = 0
    for name, read in files.items():
        try:
            if not (text := read().strip()):
                raise ValueError("an empty key")
            new = folder / f"{name}.new"
            with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
                _ = file.write(text)
            _ = new.replace(folder / name)
        except Exception as error:  # noqa: BLE001  # its words can hold a key
            failed = 1
            print(json.dumps({"step": "gateway_key", "name": name, "outcome": "failed", "why": failure(error)}), flush=True)
    return failed


if __name__ == "__main__":
    sys.exit(bring(Settings.model_validate(yaml_document(Path(sys.argv[1]).read_text())), Path(os.environ["RUNTIME_DIRECTORY"])))
