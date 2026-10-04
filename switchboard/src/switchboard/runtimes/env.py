"""The environment a worker CLI child gets, for both runtimes.

One scrub list: every secret the daemon owns, including the GitHub names
(M3c: GH_TOKEN, GITHUB_TOKEN, GH_ENTERPRISE_TOKEN, GITHUB_ENTERPRISE_TOKEN,
GH_CONFIG_DIR, and every other GH_* / GITHUB_* by prefix). It covers Claude
workers and the orchestrator brain (blanked, runtimes/sandbox.py) and Codex
workers (codex_env is an allowlist that also drops scrubbed names).
"""

import os
from collections.abc import Mapping
from pathlib import Path

from switchboard.config import SECRET_ENVS

# M3c Task 8: GitHub credentials belong to Core's own git calls only.
GITHUB_ENVS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_CONFIG_DIR",
)
SCRUB_ENVS: tuple[str, ...] = (*SECRET_ENVS, *GITHUB_ENVS)
SCRUB_PREFIXES: tuple[str, ...] = ("GH_", "GITHUB_")
CODEX_PASS_THROUGH = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "TZ",
)


def is_scrubbed(name: str) -> bool:
    return name in SCRUB_ENVS or name.startswith(SCRUB_PREFIXES)


def scrubbed_overrides(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """{name: ""} for each scrubbed name. The Claude SDK merges
    {**os.environ, **options.env}, so blanking is how a name is removed."""
    source = os.environ if environ is None else environ
    names = [*SCRUB_ENVS, *(n for n in source if n.startswith(SCRUB_PREFIXES))]
    return {name: "" for name in dict.fromkeys(names)}


def codex_env(
    config_dir: Path, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """An allowlist, not a blocklist: pass-through names plus CODEX_HOME."""
    source = os.environ if environ is None else environ
    env = {
        name: source[name]
        for name in CODEX_PASS_THROUGH
        if name in source and not is_scrubbed(name)
    }
    env["CODEX_HOME"] = str(config_dir)
    return env
