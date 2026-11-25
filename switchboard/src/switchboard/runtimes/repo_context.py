"""No repo-supplied agent context in an agent session (M4S Task 19).

GitInject (2026-06) showed instruction files planted in a branch (CLAUDE.md,
AGENTS.md) steer 7 of 9 models where the same text in a PR body does not.
A builder writes its worktree, and a reviewer runs in a checkout of the
builder's (or a PR author's) commit, so nothing the checkout holds may load
as agent context. The repository's conventions reach agents only as fenced
data, read by Core from a trusted commit (workflow/repo_instructions.py).

Claude (every role, the orchestrator brain included):
- `setting_sources=[]` (the SDK passes `--setting-sources=`): no CLAUDE.md,
  `.claude/rules`, `.claude/skills`, project or user settings (their env,
  permissions and hooks). Operator plugins (`--plugin-dir`) still load
  (verified offline, Claude CLI 2.1.285).
- Auto-memory off twice: `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` in the env
  (an inherited `0` would force it on, so the value is set, not left out)
  and `{"autoMemoryEnabled": false}` in `--settings`, which is argv and so
  survives the server's sudo hop that drops the env switch.

Codex (every role), in the thread `config` of every start and resume:
- `projects.<path>.trust_level = "untrusted"` for the checkout AND the
  repository root (Codex keys trust by a worktree's repository root), each
  path also in its resolved form;
- `project_doc_max_bytes = 0` (AGENTS.md) and
  `skills.include_instructions = false` (an untrusted project still lists
  `.agents/skills` in codex-cli 0.159.3).
`config/read` never shows a thread's own overrides, so the check is the one
Tasks 5 and 12 use: before the thread, refuse when a layer that may beat the
session flags (a managed layer, or a type this code does not know) trusts
the repository; after the thread starts, refuse when Codex wrote new trust
for it (it does so on a workspace-write thread that is not overridden) or
its view cannot be read. Both fail closed, with error_kind "policy".
"""

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from switchboard.runtimes.base import RunRefused

# --- Claude ---------------------------------------------------------------------

CLAUDE_SETTING_SOURCES: tuple[str, ...] = ()
# 088 crew lane fix: a crew loop's only (088 §7: it runs as the operator's own
# session would, its checkout's agent setup loaded); no other run
CREW_LANE_SETTING_SOURCES: tuple[str, ...] = ("project",)
# 091 Task 1: a native task's only (spec 2026-11-25-091 §5.1: the operator's
# own session's setup); no other run
NATIVE_LANE_SETTING_SOURCES: tuple[str, ...] = ("user", "project", "local")
# end 091 Task 1
AUTO_MEMORY_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"
AUTO_MEMORY_SETTING = "autoMemoryEnabled"


def claude_env() -> dict[str, str]:
    """The env every Claude session gets (on top of the scrub)."""
    return {AUTO_MEMORY_ENV: "1"}


def claude_settings(extra: Mapping[str, Any] | None = None) -> str:
    """`ClaudeAgentOptions.settings`: a JSON object the SDK merges with the
    sandbox settings into `--settings`. `extra` (091 Task 2: a native task's
    user hooks and env) never beats the auto-memory key."""
    return json.dumps({**(extra or {}), AUTO_MEMORY_SETTING: False}, sort_keys=True)


# --- Codex ----------------------------------------------------------------------


class ContextRefused(RunRefused):
    """A Codex run would (or did) trust the repository's own config."""

    error_kind = "policy"


UNTRUSTED = "untrusted"
# Layers the thread's session flags beat (codex-cli 0.159.3 ConfigLayerSource
# precedence); every other type, managed ones and unknown ones, may beat them.
BELOW_SESSION_FLAGS = frozenset(
    {"packagedDefaults", "system", "user", "project", "sessionFlags"}
)
FIX = (
    "remove the repository's `projects` trust entry from that Codex "
    "configuration (Switchboard marks every checkout untrusted; its "
    "AGENTS.md reaches agents from the base branch as data), then start the "
    "run again"
)


def project_roots(cwd: Path, git_dir: Path | None) -> tuple[str, ...]:
    """The checkout and its repository root (`git_dir`'s parent), each as
    given and resolved, without repeats."""
    paths = [cwd] + ([git_dir.parent] if git_dir is not None else [])
    out: list[str] = []
    for p in paths:
        for form in (str(p), os.path.realpath(p)):
            if form not in out:
                out.append(form)
    return tuple(out)


def codex_config(cwd: Path, git_dir: Path | None) -> dict[str, Any]:
    """The thread `config` keys that keep the repository's own context out."""
    return {
        "projects": {
            r: {"trust_level": UNTRUSTED} for r in project_roots(cwd, git_dir)
        },
        "project_doc_max_bytes": 0,
        "skills": {"include_instructions": False},
    }


def _covers(key: str, root: str) -> bool:
    """A `projects` key names `root` or a directory above it."""
    if key == root:
        return True
    base = key.rstrip("/") + "/"
    return root.startswith(base)


def _trusts(config: Any, roots: Sequence[str]) -> list[str]:
    """The roots one layer's config trusts (any level but "untrusted"
    counts: fail closed). ValueError on a shape this code does not know."""
    if not isinstance(config, dict):
        raise ValueError("malformed layer")
    projects = config.get("projects")
    if projects is None:
        return []
    if not isinstance(projects, dict):
        raise ValueError("malformed projects table")
    hits: list[str] = []
    for key, entry in projects.items():
        if not isinstance(entry, dict):
            raise ValueError("malformed projects entry")
        level = entry.get("trust_level")
        if level is None or level == UNTRUSTED:
            continue
        hits += [r for r in roots if _covers(str(key), r) and r not in hits]
    return hits


def _layers(view: Any) -> list[tuple[str, Any]]:
    if not isinstance(view, dict) or not isinstance(view.get("layers"), list):
        raise ValueError("config/read returned no layers")
    out: list[tuple[str, Any]] = []
    for layer in view["layers"]:
        if not isinstance(layer, dict) or not isinstance(layer.get("name"), dict):
            raise ValueError("config/read returned a malformed layer")
        kind = str(layer["name"].get("type"))[:40]
        config = layer.get("config")
        out.append((kind, {} if config is None else config))
    return out


def trust_problem(view: Any, roots: Sequence[str]) -> str | None:
    """Before the thread: why a layer that may beat the session flags could
    make Codex trust the repository (None: none can)."""
    try:
        layers = _layers(view)
    except ValueError as exc:
        return str(exc)
    for kind, config in layers:
        if kind in BELOW_SESSION_FLAGS:
            continue
        try:
            hits = _trusts(config, roots)
        except ValueError as exc:
            return f"the Codex {json.dumps(kind)} configuration layer has a {exc}"
        if hits:
            return (
                f"the Codex {json.dumps(kind)} configuration layer trusts this "
                f"repository ({hits[0]}), and that layer may override the thread's "
                "untrusted setting"
            )
    return None


def _all_trust(view: Any, roots: Sequence[str]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for kind, config in _layers(view):
        out |= {(kind, r) for r in _trusts(config, roots)}
    return out


def trust_gained(before: Any, after: Any, roots: Sequence[str]) -> str | None:
    """After the thread started: why it may have trusted the repository
    (Codex wrote new trust for it, or its view cannot be read). None: fine."""
    try:
        now = _all_trust(after, roots)
    except ValueError as exc:
        return (
            f"Codex's configuration could not be read after the thread started ({exc})"
        )
    try:
        was = _all_trust(before, roots)
    except ValueError:
        was = set()
    gained = sorted(now - was)
    if gained:
        kind, root = gained[0]
        return (
            f"Codex trusted this repository while the thread started ({kind} "
            f"layer: {root}), so it may have loaded the checkout's AGENTS.md and "
            ".codex/ configuration"
        )
    return None


AFTER_FIX = (
    "the installed Codex ignores Switchboard's untrusted thread setting: pin a "
    "codex-cli that honours it (0.159.3 does), remove the new trust entry "
    "from the account's config.toml, then start the run again"
)
