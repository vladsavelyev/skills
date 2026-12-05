import json

import pytest

from resmon.sanitize import command_line


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["curl", "--api-key", "s3cr3t", "-v"], "curl --api-key '<redacted>' -v"),
        (["tool", "--token=abc", "--port=1"], "tool '--token=<redacted>' --port=1"),
        (["env", "GITHUB_TOKEN=ghp_x", "AWS_REGION=eu"], "env 'GITHUB_TOKEN=<redacted>' AWS_REGION=eu"),
        (["git", "clone", "https://me:pw@github.com/r.git"], "git clone 'https://<redacted>@github.com/r.git'"),
        (["curl", "-H", "Authorization: Bearer xyz"], "curl -H 'Authorization: Bearer <redacted>'"),
        (["claude", "--model=opus", "--resume=fa4f"], "claude --model=opus --resume=fa4f"),
    ],
)
def test_secrets_are_blanked_and_the_rest_kept(argv: list[str], expected: str) -> None:
    assert command_line(tuple(argv)) == expected


def test_json_arguments_are_redacted_by_key() -> None:
    settings = json.dumps({"fastMode": False, "env": {"AWS_BEARER_TOKEN_BEDROCK": "x", "REGION": "eu"}})
    out = command_line(("claude", "--settings", settings))
    blob = json.loads(out.split(" ", 2)[2].strip("'"))
    assert blob == {"fastMode": False, "env": {"AWS_BEARER_TOKEN_BEDROCK": "<redacted>", "REGION": "eu"}}
