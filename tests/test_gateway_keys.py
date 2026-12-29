"""krepis.gateway_keys: what the model gateway would do without a right key."""
import hashlib
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from krepis import gateway_keys

SETTINGS = gateway_keys.Settings.model_validate({
    "region": "us-east-1",
    "keys": {"openai": "/x/openai", "deepinfra": "/x/deepinfra"},
    "callers": {"SHIPRU": "/x/shipru"},
    "sign_ins": {"anthropic": {"address": "https://a.example/v1/oauth/token", "audience": "https://a.example",
                               "ids": {"federation_rule_id": "rule"}}},
})


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    client.get_parameter.side_effect = lambda Name, WithDecryption: {"Parameter": {"Value": f"key of {Name}\n"}}
    client.get_web_identity_token.return_value = {"WebIdentityToken": "proof"}
    monkeypatch.setattr("boto3.client", lambda service, region_name: client)
    answer = MagicMock(json=lambda: {"access_token": "token"})
    client.post = MagicMock(return_value=answer)
    monkeypatch.setattr(gateway_keys.requests, "post", client.post)
    return client


def test_a_provider_or_a_caller_gets_a_wrong_key(aws: MagicMock, tmp_path: Path) -> None:
    assert gateway_keys.bring(SETTINGS, tmp_path) == 0
    assert {file.name: file.read_text() for file in tmp_path.iterdir()} == {
        "openai": "key of /x/openai", "deepinfra": "key of /x/deepinfra", "anthropic": "token",
        "callers": f"SHIPRU=sha256:{hashlib.sha256(b'sk-key of /x/shipru').hexdigest()}",
    }
    assert all(file.stat().st_mode & 0o777 == 0o600 for file in tmp_path.iterdir())
    assert aws.post.call_args.kwargs["json"] == {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": "proof", "federation_rule_id": "rule"}


def test_one_failed_key_takes_the_others_or_its_old_file_or_shows_itself(
    aws: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("openai", "callers"):
        (tmp_path / name).write_text("old")

    def read(Name: str, WithDecryption: bool) -> dict[str, dict[str, str]]:
        if Name == "/x/openai":
            raise RuntimeError("sk-the-key")
        return {"Parameter": {"Value": " " if Name == "/x/shipru" else "new"}}

    aws.get_parameter.side_effect = read
    assert gateway_keys.bring(SETTINGS, tmp_path) == 1
    assert {file.name: file.read_text() for file in tmp_path.iterdir()} == {
        "openai": "old", "deepinfra": "new", "anthropic": "token", "callers": "old"}
    said = capsys.readouterr().out
    assert '"name": "openai", "outcome": "failed", "why": "RuntimeError' in said and "sk-the-key" not in said
