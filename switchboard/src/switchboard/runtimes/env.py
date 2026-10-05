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
# M4L Task 1: the Linear key is the gh token's twin (M4L spec §3.2). Core
# reads it from a file and never sets either name; any inherited one, and
# every other LINEAR_* / SWITCHBOARD_LINEAR_* by prefix, is scrubbed.
LINEAR_ENVS = ("LINEAR_API_KEY", "SWITCHBOARD_LINEAR_API_KEY")
SCRUB_ENVS: tuple[str, ...] = (*SECRET_ENVS, *GITHUB_ENVS, *LINEAR_ENVS)
SCRUB_PREFIXES: tuple[str, ...] = ("GH_", "GITHUB_", "LINEAR_", "SWITCHBOARD_LINEAR_")
# end M4L Task 1
# M4S Task 8: the daemon user's agent sockets and askpass programs. An
# inherited SSH_AUTH_SOCK lets a builder's `git push`/`ssh` sign with the
# operator's agent key; an askpass program answers a password prompt. Blanked
# for Claude (ssh, git and gpg treat an empty value as unset), dropped for
# Codex (never in CODEX_PASS_THROUGH, and is_scrubbed besides). On a server
# sudo's env_reset drops them too. Core's own authed git calls filter the
# daemon env through is_scrubbed as well; they use gh over https, never ssh.
AGENT_SOCKET_ENVS = (
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "SSH_ASKPASS",
    "GIT_ASKPASS",
    "GPG_AGENT_INFO",
)
SCRUB_ENVS = (*SCRUB_ENVS, *AGENT_SOCKET_ENVS)
# end M4S Task 8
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
