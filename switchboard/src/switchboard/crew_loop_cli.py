"""`switchboard crew-loop list|launch|stop|policy` (088 T14, spec §7).

The CLI cannot reach the running daemon. `launch` and `stop` write a
`crew_loop_requests` row (`core/crew_loops.py`) and poll its `done_at`, which
the daemon's 1-second tick (`crew_loops.pump`) sets, for up to WAIT_S. It
opens Core through `grants_cli._core`, so it runs as the state dir's owner.

Exit codes: 0 done; 3 `capacity` (no room: the crew tick holds the loop);
1 any other failure, with the reason on stderr; 2 bad arguments (argparse).
A launch the daemon did not answer in time is withdrawn, so it never starts
after the CLI reported failure.
"""

import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

from switchboard import grants_cli
from switchboard.config import CREW_LOOP_ROLES, Config, add_config_argument
from switchboard.core import crew_loops
from switchboard.core.service import Core
from switchboard.core.store import checkpoint_passive

WAIT_S = 60.0
POLL_S = 0.5
LIVE = ("requested", "starting", "busy", "idle", "waiting")


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("crew-loop", help="crew loops this Switchboard hosts")
    cmds = top.add_subparsers(dest="crew_loop_command", required=True)
    ls = cmds.add_parser("list", help="every crew loop, newest first")
    ls.add_argument("--json", action="store_true")
    add_config_argument(ls)
    la = cmds.add_parser(
        "launch", help="start a crew loop; prints its id (exit 3: no room)"
    )
    la.add_argument("name", metavar="LOOP", help="its fleet name (mustafa-b1)")
    la.add_argument("--prompt-file", required=True, help="the start prompt")
    la.add_argument("--account", default=None, help="an account alias")
    la.add_argument("--resume-note", default=None, help="appended to the prompt")
    add_config_argument(la)
    sp = cmds.add_parser("stop", help="stop a crew loop (its id from list)")
    sp.add_argument("loop_id", metavar="ID")
    sp.add_argument("--code", required=True, help="why, recorded on the loop")
    add_config_argument(sp)
    po = cmds.add_parser(
        "policy", help="write crew's policy.json from crew_platform.loops"
    )
    add_config_argument(po)


def _fail(reason: str, code: int = 1) -> int:
    print(f"error: {' '.join(reason.split())}", file=sys.stderr)
    return code


def run(args: argparse.Namespace, config: Config) -> int:
    if args.crew_loop_command == "policy":
        return _policy(config)
    prompt = ""
    if args.crew_loop_command == "launch":
        try:
            prompt = Path(args.prompt_file).read_text()
        except OSError as exc:
            return _fail(f"cannot read the prompt file {args.prompt_file}: {exc}")
    core = grants_cli._core(config)
    if isinstance(core, str):
        return _fail(core)
    try:
        if args.crew_loop_command == "list":
            return _list(args, config, core)
        if args.crew_loop_command == "launch":
            return _launch(args, core, prompt)
        return _stop(args, core)
    finally:
        core.conn.close()


def _list(args: argparse.Namespace, config: Config, core: Core) -> int:
    rows = crew_loops.list_rows(core, config)
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
        return 0
    if not rows:
        print("no crew loops")
    for r in rows:
        tokens = r["context_tokens"]
        ctx = f"  {tokens} tokens" if tokens is not None else ""
        print(f"{r['id']}  {r['name']}  {r['status']}{ctx}")
    return 0


def _live(core: Core, name: str) -> str | None:
    for r in crew_loops.list_rows(core):
        if r["name"] == name and r["status"] in LIVE:
            return r["id"]
    return None


def _wait(core: Core, req_id: int) -> str | None:
    """The request's result once the daemon set `done_at`, or None."""
    deadline = time.monotonic() + WAIT_S
    while True:
        row = core.conn.execute(
            "SELECT done_at, result FROM crew_loop_requests WHERE id = ?", (req_id,)
        ).fetchone()
        if row is not None and row["done_at"] is not None:
            return str(row["result"] or "")
        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_S)


def _last_request(core: Core, loop_id: str) -> int:
    return int(
        core.conn.execute(
            "SELECT MAX(id) FROM crew_loop_requests WHERE loop_id = ?", (loop_id,)
        ).fetchone()[0]
    )


def _withdraw(core: Core, req_id: int, loop_id: str) -> bool:
    """Close a launch the daemon has not taken. False: it took it meanwhile."""
    with core.tx():
        took = core.conn.execute(
            "UPDATE crew_loop_requests SET done_at = ?, result = 'withdrawn'"
            " WHERE id = ? AND done_at IS NULL",
            (core.now(), req_id),
        ).rowcount
        # `pump` launches only a `requested` loop: this closes the race
        core.conn.execute(
            "UPDATE crew_loops SET status = 'exited', stopped_at = ?"
            " WHERE id = ? AND status = 'requested'",
            (core.now(), loop_id),
        )
    return bool(took)


def _no_answer() -> int:
    return _fail(
        f"the daemon did not answer in {WAIT_S:g} s; is it running with "
        "crew_platform.enabled?"
    )


def _launch(args: argparse.Namespace, core: Core, prompt: str) -> int:
    live = _live(core, args.name)
    if live is not None:
        return _fail(f"live loop exists: {args.name} is {live}")
    loop_id = crew_loops.request_launch(
        core, args.name, prompt, args.account, args.resume_note
    )
    checkpoint_passive(core.conn)
    req_id = _last_request(core, loop_id)
    result = _wait(core, req_id)
    if result is None:
        if _withdraw(core, req_id, loop_id):
            return _no_answer()
        result = _wait(core, req_id)
        if result is None:
            return _no_answer()
    if result == "started":
        print(loop_id)
        return 0
    if result == "capacity":
        return _fail(f"capacity: no room for {args.name} now", code=3)
    return _fail(f"{args.name} did not start: {result}")


def _stop(args: argparse.Namespace, core: Core) -> int:
    known = core.conn.execute(
        "SELECT 1 FROM crew_loops WHERE id = ?", (args.loop_id,)
    ).fetchone()
    if known is None:
        return _fail(f"no crew loop {args.loop_id}")
    crew_loops.request_stop(core, args.loop_id, args.code)
    checkpoint_passive(core.conn)
    result = _wait(core, _last_request(core, args.loop_id))
    if result is None:
        return _no_answer()
    if result == "stopped":
        print(f"stopped {args.loop_id}")
        return 0
    return _fail(f"{args.loop_id} did not stop: {result}")


# --- policy -------------------------------------------------------------------


def policy(config: Config, host: str | None = None) -> dict[str, Any]:
    """crew's policy for this host from `crew_platform.loops`: builder loops
    are `<person>-b<n>`, the others `<person>-<role><n>`."""
    settings = config.settings.crew_platform
    person = settings.person or ""
    prefix = person.lower()
    loops: dict[str, dict[str, Any]] = {}
    for role in CREW_LOOP_ROLES:
        spec = settings.loops.get(role)
        if spec is None:
            continue
        short = "b" if role == "builder" else role
        for n in range(1, spec.count + 1):
            loops[f"{prefix}-{short}{n}"] = {
                "skill": f".claude/skills/crew-{role}/SKILL.md",
                "account": spec.account,
            }
    host = host or socket.gethostname().split(".")[0]
    return {
        "hosts": {host: {"person": person, "harness": "switchboard", "loops": loops}}
    }


def _policy(config: Config) -> int:
    if not config.settings.crew_platform.person:
        return _fail("crew_platform.person is not set")
    path = config.settings.db_path.parent / "crew" / "agent" / "policy.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(policy(config), indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)
    except OSError as exc:
        return _fail(f"cannot write {path}: {exc}")
    print(f"wrote {path}")
    return 0
