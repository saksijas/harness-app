"""The `claude` crew's hosted tick runs (088 R3). Stdlib only.

Switchboard runs crew's own `agent --tick --apply` (`jobs/crew_platform_jobs`)
with `<state>/crew/bin` first on its PATH. The `claude` there is this module:
it answers exactly the calls the tick makes (crew contract §3.3-3.4) from
`switchboard crew-loop`, in the shapes crew's code reads from real `claude`:

- `agents --json` -> `crew-loop list --json`, as `{name, sessionId, id, kind:
  background, status, state}`. `name` is the policy's loop key (`b1`: the
  fleet name less `<person>-`), `id` the loop id's hex. Idle and waiting
  loops are closable (`claude stop`); an exited one has no status and
  `state: blocked` (`claude rm`). Stopped loops and loops that never started
  are not listed. It also refreshes the claude-view (`refresh_view`).
- `--bg -n LOOP [--permission-mode M] --disallowedTools=AskUserQuestion
  PROMPT` and `--bg --resume SID -n LOOP ... continue` -> `crew-loop launch
  <person>-LOOP [--resume SID]`; prints `backgrounded · <id> · LOOP`. No room
  (`crew-loop` exit 3) or any failure exits 1 with the reason, which crew
  records as a clean launch failure. The permission mode is not passed on: a
  crew loop always runs in the crew lane.
- `stop ID` / `rm ID` -> `crew-loop stop cl_ID`.
- `daemon status` -> `not running` (there is no Claude daemon), so crew asks
  `auth status --json` -> `crew-loop auth --json` (`loggedIn` when an
  account is usable).

Anything else exits 2 `switchboard claude shim: unsupported: <argv>`, which
the tick's own line shows.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

Cli = Callable[[list[str]], tuple[int, str, str]]
NO_ASK = "--disallowedTools=AskUserQuestion"
UNSUPPORTED = "switchboard claude shim: unsupported: "
LIVE = {"requested": "busy", "starting": "busy", "busy": "busy"}
LIVE.update(idle="idle", waiting="waiting")
_SID = re.compile(r"[A-Za-z0-9_-]+")
CLI_TIMEOUT_S = 110  # under crew's own 120 s per `claude` call


def _unsupported(argv: Sequence[str]) -> tuple[int, str, str]:
    return 2, "", f"{UNSUPPORTED}{' '.join(argv)}\n"


def _local(name: str, prefix: str) -> str:
    head = f"{prefix}-"
    return name[len(head) :] if name.startswith(head) else name


def _short(loop_id: str) -> str:
    return loop_id.split("_", 1)[-1]


def sessions(rows: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in rows:
        status = r.get("status")
        sid = r.get("session_id")
        if status in LIVE:
            shown, state = LIVE[status], "running"
        elif status == "exited" and sid:
            shown, state = None, "blocked"
        else:  # stopped, or never started
            continue
        out.append(
            {
                "name": _local(str(r["name"]), prefix),
                "sessionId": sid,
                "id": _short(str(r["id"])),
                "kind": "background",
                "status": shown,
                "state": state,
            }
        )
    return out


def refresh_view(view: Path, rows: list[dict[str, Any]]) -> None:
    """`<view>/projects/x/<sessionId>.jsonl` -> each listed loop's transcript,
    so crew reads context tokens and first answers itself. Links no longer
    wanted are removed; nothing else in the directory is touched."""
    proj = Path(view) / "projects" / "x"
    proj.mkdir(parents=True, exist_ok=True)
    want: dict[str, str] = {}
    for r in rows:
        sid, path = r.get("session_id"), r.get("transcript")
        if r.get("status") == "stopped" or not sid or not path:
            continue
        if _SID.fullmatch(str(sid)):
            want[f"{sid}.jsonl"] = str(path)
    for entry in proj.iterdir():
        if entry.is_symlink() and os.readlink(entry) != want.get(entry.name):
            entry.unlink()
    for name, target in want.items():
        link = proj / name
        if link.is_symlink():
            continue
        tmp = proj / f".{name}.tmp"
        if tmp.is_symlink():
            tmp.unlink()
        os.symlink(target, tmp)
        os.replace(tmp, link)


def _parse_bg(argv: list[str]) -> tuple[str, str | None, str] | None:
    """(loop, resume session or None, prompt) from a `--bg` call crew makes,
    else None."""
    rest = argv[1:]
    loop = resume = None
    i = 0
    while i < len(rest) - 1:  # the last argument is the prompt
        tok = rest[i]
        if tok == "-n" and i + 1 < len(rest) - 1:
            loop, i = rest[i + 1], i + 2
        elif tok == "--resume" and i + 1 < len(rest) - 1:
            resume, i = rest[i + 1], i + 2
        elif tok == "--permission-mode" and i + 1 < len(rest) - 1:
            i += 2
        elif tok == NO_ASK:
            i += 1
        else:
            return None
    if not loop or not rest or rest[-1].startswith("-") or i != len(rest) - 1:
        return None
    return loop, resume, rest[-1]


def _launch(
    cli: Cli, prefix: str, loop: str, resume: str | None, prompt: str
) -> tuple[int, str, str]:
    fd, path = tempfile.mkstemp(prefix="crew-prompt-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(prompt)
        args = ["launch", f"{prefix}-{_local(loop, prefix)}", "--prompt-file", path]
        if resume:
            args += ["--resume", resume]
        code, out, err = cli(args)
    finally:
        os.unlink(path)
    if code != 0:
        return 1, "", err or f"switchboard crew-loop launch exited {code}\n"
    loop_id = out.strip().splitlines()[-1] if out.strip() else ""
    return 0, f"backgrounded · {_short(loop_id)} · {loop}\n", ""


def answer(
    argv: Sequence[str], cli: Cli, prefix: str, view: Path | None = None
) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) for one `claude ARGV` crew's tick ran."""
    a = list(argv)
    if a == ["agents", "--json"]:
        code, out, err = cli(["list", "--json"])
        if code != 0:
            return 1, "", err or f"switchboard crew-loop list exited {code}\n"
        try:
            rows = json.loads(out)
        except ValueError:
            return 1, "", "switchboard crew-loop list --json is not JSON\n"
        if view is not None:
            refresh_view(view, rows)
        return 0, json.dumps(sessions(rows, prefix)) + "\n", ""
    if a == ["daemon", "status"]:
        return 0, "not running\n", ""
    if a == ["auth", "status", "--json"]:
        code, out, err = cli(["auth", "--json"])
        return (0, out, "") if code == 0 else (1, "", err)
    if len(a) == 2 and a[0] in ("stop", "rm"):
        loop_id = a[1] if a[1].startswith("cl_") else f"cl_{a[1]}"
        code, out, err = cli(["stop", loop_id, "--code", f"crew tick: claude {a[0]}"])
        if code != 0:
            return 1, "", err or f"No job matching {a[1]}\n"
        return 0, out, ""
    if a[:1] == ["--bg"]:
        parsed = _parse_bg(a)
        if parsed is None:
            return _unsupported(a)
        return _launch(cli, prefix, *parsed)
    return _unsupported(a)


# --- the installed script -----------------------------------------------------


def install(
    bin_dir: Path,
    switchboard: str,
    config_dir: Path | None,
    prefix: str,
    view: Path | None = None,
) -> Path:
    """Write `<bin_dir>/claude`, which runs `main` with this interpreter.
    Rewritten in place each tick (the executable or config may move)."""
    bin_dir = Path(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    opts = [switchboard, str(config_dir or ""), prefix, str(view or "")]
    code = (
        "import sys; from switchboard.crew_shim import main; "
        "sys.exit(main(sys.argv[1:]))"
    )
    line = " ".join(shlex.quote(x) for x in (sys.executable, "-I", "-c", code, *opts))
    text = (
        "#!/bin/sh\n"
        "# Switchboard's `claude` for crew's hosted tick (088 R3); written by\n"
        "# Switchboard each tick, do not edit.\n"
        f'exec {line} "$@"\n'
    )
    script = bin_dir / "claude"
    tmp = bin_dir / ".claude.tmp"
    tmp.write_text(text)
    tmp.chmod(0o755)
    os.replace(tmp, script)
    return script


def main(argv: list[str]) -> int:
    switchboard, config_dir, prefix, view = argv[:4]
    rest = argv[4:]

    def cli(args: list[str]) -> tuple[int, str, str]:
        cmd = [switchboard, "crew-loop", *args]
        if config_dir:
            cmd += ["--config", config_dir]
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                timeout=CLI_TIMEOUT_S,
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, "", f"switchboard claude shim: {switchboard}: {exc}\n"
        return r.returncode, r.stdout, r.stderr

    code, out, err = answer(rest, cli, prefix, Path(view) if view else None)
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code
