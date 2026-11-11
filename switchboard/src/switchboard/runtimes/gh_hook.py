"""The Codex PreToolUse hook of a full-access Codex builder with gh.

`python -I -m switchboard.runtimes.gh_hook <ctx.json>`: Codex runs it before
each shell command (runtimes/codex.gh_hook_config) with the hook's JSON on
stdin. It applies, against the run's context (`GhAccess.to_json` plus the
worktree, written by Core into the run's account dir at open):

1. Core's publish deny (git push in any form, gh pr create|ready|merge);
2. the token-read deny (the gh dir, hosts.yml, gh auth token, ...);
3. the gh guard. An allowed write is confirmed with the run's own login
   (core/agent_gh.verify_write) and appended to `<ctx>.audit`, which
   RunManager records as `run.runtime.gh_write` when the session ends.

A deny answers in the hook deny shape (exit 2, the reason on stderr, and
the JSON decision on stdout); an allow exits 0 silently. Anything it cannot
read (no context, malformed input) denies: fail closed.

Only used while core/agent_gh.CODEX_HOOKS_PROVEN is on (C0).
"""

import asyncio
import json
import shlex
import sys
from pathlib import Path
from typing import Any

from switchboard.runtimes.policy import CORE_PUBLISHES, GH_SECRET, publishes


def _command(event: Any) -> str | None:
    """The shell command of a hook event: a string, or an argv (a
    `bash -lc '...'` argv gives its script)."""
    if not isinstance(event, dict):
        return None
    tool_input = event.get("tool_input")
    raw = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list) and raw and all(isinstance(a, str) for a in raw):
        if len(raw) == 1:  # one string holding the whole line
            return raw[0]
        if (
            len(raw) == 3
            and Path(raw[0]).name in ("bash", "sh", "zsh")
            and raw[1] in ("-c", "-lc")
        ):
            return raw[2]
        return shlex.join(raw)
    return None


def _deny(reason: str) -> int:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )
    print(reason, file=sys.stderr)
    return 2


def decide(ctx_path: Path, event: Any) -> tuple[str | None, dict[str, Any] | None]:
    """(deny reason or None, the audit line of an allowed or denied write)."""
    from switchboard.core import agent_gh
    from switchboard.runtimes import gh_guard

    try:
        ctx = json.loads(ctx_path.read_text())
        access = agent_gh.GhAccess.from_json(ctx)
        cwd = Path(str(ctx["cwd"]))
    except (OSError, ValueError, KeyError, TypeError):
        return "gh hook: the run's context cannot be read; denied", None
    command = _command(event)
    if command is None:
        return "gh hook: the command cannot be read; denied", None
    if publishes(command, cwd):
        return CORE_PUBLISHES, None
    if gh_guard.reads_secret(command, access):
        return GH_SECRET, None
    got = gh_guard.check(command, access, cwd, (cwd / ".switchboard",))
    if got.verdict == "deny":
        return got.reason, None
    if got.verdict != "allow" or not got.write:
        return None, None
    reason = None
    if got.check is not None:
        reason = asyncio.run(_verify(access, got.check))
    line = {
        "what": got.what,
        "target": got.target,
        "verdict": "allowed" if reason is None else "denied",
        "command": command[:200],
        **({"reason": reason} if reason else {}),
    }
    return reason, line


async def _verify(access: Any, check: tuple[str, str]) -> str | None:
    """The write's check, asked with the run's own login (its GH_CONFIG_DIR:
    the context's credential)."""
    from types import SimpleNamespace

    from switchboard.core import agent_gh

    # verify_write reads only core/github.github_auth(config)
    settings = SimpleNamespace(gh_config_dir=access.secret_paths[0], gh_cli="gh")
    config: Any = SimpleNamespace(settings=settings)
    return await agent_gh.verify_write(config, access, check)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        return _deny("gh hook: no context given; denied")
    ctx = Path(argv[0])
    try:
        event = json.loads(sys.stdin.read() or "null")
    except ValueError:
        event = None
    reason, line = decide(ctx, event)
    if line is not None:
        try:
            with ctx.with_suffix(".audit").open("a") as f:
                f.write(json.dumps(line) + "\n")
        except OSError:
            reason = reason or "gh hook: the write could not be recorded; denied"
    if reason is not None:
        return _deny(reason)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
