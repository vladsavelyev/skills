"""Blank out secrets in command lines before they are stored or served.

The dashboard is reachable from the network without a login, and command lines carry tokens often enough
(`--api-key X`, `TOKEN=X`, `https://user:pass@host`, a JSON `--settings` blob with an env block).
"""

import json
import re
import shlex
from typing import Any

SECRET_NAME = re.compile(
    r"(token|secret|passw(or)?d|api[-_]?key|access[-_]?key|private[-_]?key|auth|credential|cookie)", re.IGNORECASE
)
URL_USERINFO = re.compile(r"(?<=://)[^/@\s:]+:[^/@\s]+@")
BEARER = re.compile(r"(?i)(bearer\s+)\S+")
REDACTED = "<redacted>"


def _redact_json(value: Any) -> Any:
    match value:
        case dict():
            return {k: REDACTED if SECRET_NAME.search(k) else _redact_json(v) for k, v in value.items()}
        case list():
            return [_redact_json(v) for v in value]
        case _:
            return value


def _redact_arg(arg: str) -> str:
    if arg[:1] in "{[":
        try:
            return json.dumps(_redact_json(json.loads(arg)), separators=(",", ":"))
        except ValueError:
            pass  # not JSON after all: treat it as any other argument
    name, eq, value = arg.partition("=")
    if eq and value and SECRET_NAME.search(name):
        return f"{name}={REDACTED}"
    return BEARER.sub(rf"\g<1>{REDACTED}", URL_USERINFO.sub(f"{REDACTED}@", arg))


def command_line(argv: tuple[str, ...]) -> str:
    """The command line as a shell would show it, with secret values replaced by <redacted>."""
    out: list[str] = []
    redact_next = False
    for arg in argv:
        if redact_next:
            out.append(REDACTED)
            redact_next = False
            continue
        out.append(_redact_arg(arg))
        # `--api-key X`: a secret-named flag with no `=` takes the next argument as its value.
        redact_next = arg.startswith("-") and "=" not in arg and bool(SECRET_NAME.search(arg))
    return shlex.join(out)
