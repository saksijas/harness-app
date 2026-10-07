"""The environment a worker CLI child gets, for both runtimes.

One scrub list: every secret the daemon owns, including the GitHub names
(M3c: GH_TOKEN, GITHUB_TOKEN, GH_ENTERPRISE_TOKEN, GITHUB_ENTERPRISE_TOKEN,
GH_CONFIG_DIR, and every other GH_* / GITHUB_* by prefix). It covers Claude
workers and the orchestrator brain (blanked, runtimes/sandbox.py) and Codex
workers (codex_env is an allowlist that also drops scrubbed names).
"""

import os
from collections.abc import Mapping, Sequence  # M4S Task 19: Sequence
from pathlib import Path
from typing import TYPE_CHECKING  # M4S Task 19

from switchboard.config import (  # M4S Task 19 (re-exported)
    MODEL_CREDENTIAL_ENVS as MODEL_CREDENTIAL_ENVS,
)
from switchboard.config import SECRET_ENVS

if TYPE_CHECKING:  # M4S Task 19
    from switchboard.config import Config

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
# M4S Task 19: model credentials come from the account dir only
# (config.MODEL_CREDENTIAL_ENVS); an account's own `model_key_env` is the one
# exception, kept by the caller (isolation_options keep_env, codex_env keep).
SCRUB_ENVS = (*SCRUB_ENVS, *MODEL_CREDENTIAL_ENVS)


def model_key_envs(config: "Config") -> dict[Path, tuple[str, ...]]:
    """{account config_dir: (its model_key_env,)} for the accounts that ask
    for an env key (doctor WARNs about each)."""
    return {
        a.config_dir: (a.model_key_env,) for a in config.accounts if a.model_key_env
    }


# end M4S Task 19
# Fix accounts-live: the Claude CLI keys its macOS Keychain item on this
# variable when it is set (`Claude Code-credentials-<sha256[:8] of it>`), else
# on CLAUDE_CONFIG_DIR. One inherited from the daemon's shell (Claude Code
# sets it for the sessions it starts) sends a run's credential lookup to
# another item than the one `account login` wrote and the probe read ("Not
# logged in" while `account list` said ready). Every Claude CLI switchboard
# starts gets it pinned to the account's own config dir: the same item as
# without it, whatever the daemon inherited.
SECURESTORAGE_ENV = "CLAUDE_SECURESTORAGE_CONFIG_DIR"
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
    config_dir: Path,
    environ: Mapping[str, str] | None = None,
    keep: Sequence[str] = (),  # M4S Task 19: the account's model_key_env
) -> dict[str, str]:
    """An allowlist, not a blocklist: pass-through names plus CODEX_HOME.
    M4S Task 19: plus the names in `keep` that are model credentials (the
    account's own opt-in); any other name there is ignored."""
    source = os.environ if environ is None else environ
    env = {
        name: source[name]
        for name in CODEX_PASS_THROUGH
        if name in source and not is_scrubbed(name)
    }
    # M4S Task 19
    for name in keep:
        if name in MODEL_CREDENTIAL_ENVS and name in source:
            env[name] = source[name]
    # end M4S Task 19
    env["CODEX_HOME"] = str(config_dir)
    return env
