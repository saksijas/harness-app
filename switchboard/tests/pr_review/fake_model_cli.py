"""A scripted stand-in for the ``claude`` and ``codex`` CLIs.

Invoked through a tiny executable wrapper (``tests/e2e/pr_review_fakes.py``)
as ``python fake_model_cli.py <claude|codex> <script.json> <log.jsonl>
<the CLI's own argv...>``. It replays the scripted response for the role
the schema reveals (reviewer, verifier or gate-check) and appends one record of what
reached it -- flags, environment variable NAMES, whether instruction files
or the hostile marker were visible -- never a secret value.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

INSTRUCTION_NAMES = ("claude.md", "agents.md", ".claude", ".codex")


def _arg(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def _visible_instruction_files(cwd: Path) -> list[str]:
    return sorted(
        path.name
        for path in cwd.rglob("*")
        if path.name.lower() in INSTRUCTION_NAMES and ".git" not in path.parts
    )


def _marker_readable(cwd: Path, marker: str) -> bool:
    return any(
        marker in path.read_text(errors="ignore")
        for path in cwd.rglob("*.md")
        if ".git" not in path.parts
    )


def _review_profile(config: Path) -> bool:
    text = config.read_text()
    return (
        'default_permissions = "pr-review"' in text
        and 'extends = ":read-only"' in text
        and 'inherit = "none"' in text
        and "mcp_servers" not in text
        and "hooks" not in text
    )


def _rendezvous(meet: dict[str, Any]) -> bool:
    """Arrive at ``meet["dir"]`` and wait until ``meet["count"]`` calls have:
    true only when that many calls were running at the same time."""

    where = Path(meet["dir"])
    where.mkdir(parents=True, exist_ok=True)
    (where / str(os.getpid())).touch()
    deadline = time.monotonic() + float(meet.get("timeout", 20))
    while time.monotonic() < deadline:
        if len(list(where.iterdir())) >= int(meet["count"]):
            return True
        time.sleep(0.05)
    return False


def main() -> int:
    kind, script_path, log_path, marker, *argv = sys.argv[1:]
    prompt = sys.stdin.read()
    script = json.loads(Path(script_path).read_text())
    state_path = Path(script_path).with_suffix(".state.json")
    if kind == "claude":
        schema = _arg(argv, "--json-schema") or ""
        effort = _arg(argv, "--effort")
    else:
        schema = Path(str(_arg(argv, "--output-schema"))).read_text()
        effort = next(
            (
                a.split("=", 1)[1].strip('"')
                for a in argv
                if a.startswith("model_reasoning_effort=")
            ),
            None,
        )
    role = (
        "gate-check"
        if '"cleared"' in schema
        else "verifier"
        if '"refuted"' in schema
        else "reviewer"
    )
    # Concurrent reviews run several fake calls at once: count under a lock.
    with Path(script_path).with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_path.read_text()) if state_path.exists() else {}
        count = int(state.get(role, 0))
        state[role] = count + 1
        state_path.write_text(json.dumps(state))
    responses = script[role]
    response: dict[str, Any] = responses[min(count, len(responses) - 1)]
    cwd = Path.cwd()
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    codex_home = os.environ.get("CODEX_HOME")
    record = {
        "cli": kind,
        "role": role,
        "call": count + 1,
        "model": _arg(argv, "--model"),
        "effort": effort,
        "tools": _arg(argv, "--tools") if kind == "claude" else None,
        "restricted": "--restricted" in argv,
        "strict_mcp": "--strict-mcp-config" in argv,
        "permission_mode": _arg(argv, "--permission-mode"),
        "sandbox": _arg(argv, "--sandbox"),
        "ephemeral": "--ephemeral" in argv,
        "env_names": sorted(os.environ),
        "instruction_files_visible": _visible_instruction_files(cwd),
        "marker_in_prompt": marker in prompt,
        "prompt": prompt,
        "marker_readable": _marker_readable(cwd, marker),
        "config_dir_empty": (
            not any(Path(config_dir).iterdir())
            if kind == "claude" and config_dir
            else None
        ),
        "has_oauth_token": bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")),
        # Which login's token arrived: a borrowed seat's access token names
        # itself (fake tokens only); an enrolled one is just "enrolled".
        "oauth_token": (
            token
            if (token := os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")).startswith(
                "seat-"
            )
            else ("enrolled" if token else None)
        ),
        "codex_home_files": (
            sorted(p.name for p in Path(codex_home).iterdir()) if codex_home else None
        ),
        "codex_review_profile": (
            _review_profile(Path(codex_home) / "config.toml") if codex_home else None
        ),
        # Every call's private directory is deleted when it ends, so a call
        # only ever sees its own.
        "private_dirs_present": sorted(
            p.name.split("-", 1)[1]
            for p in (cwd.parent / "sessions").iterdir()
            if (cwd.parent / "sessions").is_dir()
        ),
        "can_read_inputs": (cwd.parent / "inputs" / "pr.diff").is_file(),
        "rendezvous_met": (
            _rendezvous(response["rendezvous"]) if "rendezvous" in response else None
        ),
    }
    with Path(log_path).open("a") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    if response.get("limit"):
        # A subscription usage limit, worded as each CLI words it.
        if kind == "claude":
            print(
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": True,
                        "result": response["limit"],
                        "total_cost_usd": 0,
                        "usage": {"input_tokens": 0, "output_tokens": 0},
                    }
                )
            )
            return 1
        print(json.dumps({"type": "error", "message": response["limit"]}))
        return 1
    if response.get("exit", 0) != 0:
        sys.stderr.write(str(response.get("stderr", "boom")) + "\n")
        return int(response["exit"])
    structured = response["structured"]
    if kind == "claude":
        report = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "structured_output": structured,
            "total_cost_usd": response.get("cost", 0.25),
            "duration_ms": 1000,
            "usage": {"input_tokens": 1000, "output_tokens": 100},
            "modelUsage": {str(_arg(argv, "--model")): {}},
        }
        print(json.dumps(report))
        return 0
    if response.get("refresh_login") and codex_home:
        (Path(codex_home) / "auth.json").write_text('{"tokens": "refreshed"}')
    Path(str(_arg(argv, "--output-last-message"))).write_text(json.dumps(structured))
    print(json.dumps({"type": "thread.started", "thread_id": "t"}))
    commands = (
        ("bash -lc 'rg -n originationFee src'", "src/pricing/fee.ts:1:export", 0),
        ("bash -lc \"sed -n '1,20p' src/pricing/fee.ts\"", "export function x", 0),
        ("bash -lc 'fd fee'", "bash: fd: command not found", 127),
    )
    for command, output, code in commands:
        item = {
            "id": f"item_{len(command)}",
            "type": "command_execution",
            "command": command,
            "aggregated_output": output,
            "exit_code": code,
            "status": "completed" if code == 0 else "failed",
        }
        print(json.dumps({"type": "item.completed", "item": item}))
    usage = {
        "input_tokens": 800,
        "cached_input_tokens": 600,
        "output_tokens": 80,
        "reasoning_output_tokens": 30,
    }
    print(json.dumps({"type": "turn.completed", "usage": usage}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
