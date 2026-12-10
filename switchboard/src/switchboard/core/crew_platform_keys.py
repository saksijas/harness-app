"""Keys the platform's crew.py needs (088 T4): the daemon environment first,
then `crew_platform.env_file`, read per call. Values reach only the crew.py
subprocess and crew_loop runs; doctor shows the source, never the value.
Keep them in the env file: the daemon's own env is whatever shell started it,
so a key only in ~/.zshrc vanishes on a cold start."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

KEYS = (
    "LINEAR_API_KEY",
    "SLACK_USER_TOKEN",
    "CIRCLE_TOKEN",
    "E2E_EMAIL",
    "E2E_PASSWORD",
    # crew door keys: what the operator's zshrc gave crew's own tick. The
    # session's crew door bearer, CircleCI under crew's other name, and the
    # door's address and org (crew has defaults for those two).
    "JO_CREW_TOKEN",
    "CIRCLECI_TOKEN",
    "JO_API_URL",
    "JO_ORG_ID",
)
# crew door keys: each loop's own jobs bearer, `JO_CREW_TOKEN_<LOOP>` (crew's
# loop_token_env). Found by prefix in the env and the env file; the tick gets
# them all, a loop's own session none (crew's job_session_env).
LOOP_BEARER_PREFIX = "JO_CREW_TOKEN_"


def loop_bearer(loop: str) -> str:
    """crew's loop_token_env: `reviewer-1` -> `JO_CREW_TOKEN_REVIEWER_1`."""
    return LOOP_BEARER_PREFIX + re.sub(r"[^A-Z0-9]", "_", loop.upper())


# end crew door keys

Source = Literal["env", "env_file", "missing"]


@dataclass
class Keys:
    values: dict[str, str] = field(default_factory=dict)
    sources: dict[str, Source] = field(default_factory=dict)


def _read_env_file(path: Any) -> dict[str, str]:
    if path is None:
        return {}
    try:
        text = path.read_text()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[name.strip()] = value
    return out


def resolve(settings: Any, environ: Mapping[str, str] = os.environ) -> Keys:
    file_values = _read_env_file(settings.env_file)
    keys = Keys()
    for name in KEYS:
        if environ.get(name):
            keys.values[name] = environ[name]
            keys.sources[name] = "env"
        elif file_values.get(name):
            keys.values[name] = file_values[name]
            keys.sources[name] = "env_file"
        else:
            keys.sources[name] = "missing"
    # crew door keys: every loop bearer, the env first
    for name, value in file_values.items():
        if name.startswith(LOOP_BEARER_PREFIX) and value:
            keys.values[name] = value
            keys.sources[name] = "env_file"
    for name, value in environ.items():
        if name.startswith(LOOP_BEARER_PREFIX) and value:
            keys.values[name] = value
            keys.sources[name] = "env"
    return keys
