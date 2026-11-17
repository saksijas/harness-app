"""Keys the platform's crew.py needs (088 T4): the daemon environment first,
then `crew_platform.env_file`, read per call. Values reach only the crew.py
subprocess and crew_loop runs; doctor shows the source, never the value."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

KEYS = (
    "LINEAR_API_KEY",
    "SLACK_USER_TOKEN",
    "CIRCLE_TOKEN",
    "E2E_EMAIL",
    "E2E_PASSWORD",
)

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
    return keys
