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
    la.add_argument(
        "--account", default=None,
        help="an account alias (default: crew_platform.loops' for its role)",
    )  # fmt: skip
    la.add_argument("--resume-note", default=None, help="appended to the prompt")
    # 088 R3: `claude --bg --resume SID` from crew's tick (the shim)
    la.add_argument(
        "--resume", default=None, metavar="SESSION",
        help="run the loop with this session again, resuming it",
    )  # fmt: skip
    # end 088 R3
    add_config_argument(la)
    sp = cmds.add_parser("stop", help="stop a crew loop (its id from list)")
    sp.add_argument("loop_id", metavar="ID")
    sp.add_argument("--code", required=True, help="why, recorded on the loop")
    add_config_argument(sp)
    po = cmds.add_parser(
        "policy", help="write crew's policy.json from crew_platform.loops"
    )
    add_config_argument(po)
    # 088 R3: the shim's `claude auth status --json`
    au = cmds.add_parser("auth", help="whether a loop account is usable")
    au.add_argument("--json", action="store_true")
    add_config_argument(au)
    # end 088 R3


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
            return _launch(args, config, core, prompt)
        if args.crew_loop_command == "auth":  # 088 R3
            return _auth(args, config, core)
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


def _launch(args: argparse.Namespace, config: Config, core: Core, prompt: str) -> int:
    live = _live(core, args.name)
    if live is not None:
        return _fail(f"live loop exists: {args.name} is {live}")
    # 088 R3: a resume runs the session's loop again; a launch takes the
    # account the config names for the loop's role
    if args.resume is not None:
        loop = crew_loops.loop_of_session(core, args.resume)
        if loop is None:
            return _fail(f"no crew loop has session {args.resume}")
        if loop["name"] != args.name:
            return _fail(
                f"session {args.resume} is {loop['name']}'s, not {args.name}'s"
            )
        loop_id = loop["id"]
        crew_loops.request_resume(core, loop_id, prompt)
    else:
        account = args.account or crew_loops.account_for(config.settings, args.name)
        loop_id = crew_loops.request_launch(
            core, args.name, prompt, account, args.resume_note
        )
    # end 088 R3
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


# 088 R3
def _auth(args: argparse.Namespace, config: Config, core: Core) -> int:
    """`loggedIn`: some Claude account, or an account `crew_platform.loops`
    names (089: a Codex one too), is usable (not logged out, not disabled).
    The shim answers `claude auth status --json` with it."""
    from switchboard.core import account_state as st

    claude = {a.alias for a in config.accounts if a.provider == "claude"}
    # 089: a loop's named account counts whatever its provider
    named = {s.account for s in config.settings.crew_platform.loops.values()}
    claude |= {a for a in named if a is not None}
    # end 089
    usable = [
        s.alias for s in st.list_states(core)
        if s.alias in claude and s.usable and not s.disabled
    ]  # fmt: skip
    if args.json:
        print(json.dumps({"loggedIn": bool(usable)}))
    else:
        print(f"usable: {', '.join(usable)}" if usable else "no usable loop account")
    return 0


# end 088 R3


# --- policy -------------------------------------------------------------------


# crew door keys
def local_name(role: str, n: int) -> str:
    """crew's local name: `b<n>` for a builder, `<role>-<n>` otherwise
    (`reviewer-1`), the names crew's door bearers are issued for
    (`JO_CREW_TOKEN_REVIEWER_1`)."""
    return f"b{n}" if role == "builder" else f"{role}-{n}"


# end crew door keys


def policy(config: Config, host: str | None = None) -> dict[str, Any]:
    """crew's policy for this host from `crew_platform.loops`, in crew's own
    shape (088 R3): loop keys are crew's local names (`local_name`), no
    `harness` and no `account` (an account stays in Switchboard's config:
    `crew-loop launch` resolves it by name). The host
    is crew's `host_name()`."""
    settings = config.settings.crew_platform
    person = settings.person or ""
    loops: dict[str, dict[str, Any]] = {}
    for role in CREW_LOOP_ROLES:
        spec = settings.loops.get(role)
        if spec is None:
            continue
        for n in range(1, spec.count + 1):
            loops[local_name(role, n)] = {
                "skill": f".claude/skills/crew-{role}/SKILL.md"
            }
    host = host or socket.gethostname().split(".")[0].upper()
    entry: dict[str, Any] = {"person": person, "loops": loops}
    # 088 T15: the operator's email, so the controls' `fleet` line applies
    if settings.email:
        entry["email"] = settings.email
    # end 088 T15
    return {"hosts": {host: entry}}


def write_policy(config: Config) -> Path:
    """Write `<state>/crew/agent/policy.json` (OSError when it cannot)."""
    path = config.settings.db_path.parent / "crew" / "agent" / "policy.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(policy(config), indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return path


def _policy(config: Config) -> int:
    if not config.settings.crew_platform.person:
        return _fail("crew_platform.person is not set")
    try:
        path = write_policy(config)
    except OSError as exc:
        return _fail(f"cannot write policy.json: {exc}")
    print(f"wrote {path}")
    return 0
