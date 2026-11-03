"""052: a fake `crew` CLI for tests (never the real crew, never ~/.crew).

Copied into a test's tmp dir with a shebang of the test's Python
(tests/crew_fixtures.py). It keeps its state in `$CREW_HOME/fake_crew.json`
and logs every call to `$CREW_HOME/fake_crew_calls.jsonl`. Its output copies
crew v1's text formats (crew `cli.py`, `cli_work.py` on `v1/s4-learn`).

State keys (all optional): `drain`, `stop_all` ({by, at, reason} or null),
`sessions` ([{id, role, account, repo, wip, state, claims}]), `cap` (2),
`captain` ([{number, repo, reason}]), `stops` ([{session, reason, note}]),
`refuse` ({command: reason}: exit 2 `crew: <reason>`), `broken` (exit 1 on
everything but --version), `hang` (sleep), `garbage` (status prints junk).
"""

import json
import os
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("CREW_HOME") or "/nonexistent-crew-home")
STATE = HOME / "fake_crew.json"
CALLS = HOME / "fake_crew_calls.jsonl"
NOW = "2026-11-03T20:00:00+00:00"


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(s: dict) -> None:
    STATE.write_text(json.dumps(s, indent=1, sort_keys=True))


def refuse(text: str) -> int:
    print(f"crew: {text}", file=sys.stderr)
    return 2


def opt(argv: list[str], name: str) -> str | None:
    if name in argv:
        i = argv.index(name)
        return argv[i + 1] if i + 1 < len(argv) else None
    return None


def session_of(s: dict) -> dict | None:
    sid = os.environ.get("CREW_SESSION")
    return next((x for x in s.get("sessions", []) if x["id"] == sid), None)


def flag_line(name: str, row: dict | None) -> str:
    if not row:
        return f"{name}: off"
    why = f": {row['reason']}" if row.get("reason") else ""
    return f"{name}: ON (by {row['by']} at {row['at']}){why}"


def status(s: dict) -> str:
    if s.get("garbage"):
        return "this is not crew status output\n"
    out = [
        flag_line("drain", s.get("drain")),
        flag_line("stop-all", s.get("stop_all")),
        "",
    ]
    out.append("sessions:")
    live = [x for x in s.get("sessions", []) if x.get("state", "live") == "live"]
    cap = s.get("cap", 2)
    for x in live:
        claims = ", ".join(f"#{c}" for c in x.get("claims", [])) or "-"
        out.append(
            f"  {x['id']:<16} {x['role']:<8} {x.get('account') or '-':<10} "
            f"{x.get('repo') or '-':<24} WIP {x.get('wip', 0)}/{cap}  claims {claims}"
            f"  seen {NOW}"
        )
    if not live:
        out.append("  (none live)")
    out.append("")
    q = s.get("captain", [])
    out.append(f"captain queue ({len(q)}):")
    out += [
        f"  {i}. #{p['number']} {p['repo']}  {p['reason']}" for i, p in enumerate(q, 1)
    ]
    out += ["", "sizing: no tick yet", "", "knob trial: none running", ""]
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    HOME.mkdir(parents=True, exist_ok=True)
    with CALLS.open("a") as f:
        f.write(json.dumps({"argv": argv, "session": os.environ.get("CREW_SESSION"),
                            "env": sorted(os.environ)}) + "\n")  # fmt: skip
    if argv[:1] == ["--version"]:
        print("crew 0.1.0")
        return 0
    s = load()
    if s.get("hang"):
        time.sleep(30)
    if s.get("broken"):
        print("Traceback: the store is gone", file=sys.stderr)
        return 1
    cmd = argv[0] if argv else ""
    if cmd in s.get("refuse", {}):
        return refuse(s["refuse"][cmd])
    if cmd == "status":
        sys.stdout.write(status(s))
        return 0
    if cmd == "join":
        n = s.get("next", 0) + 1
        s["next"] = n
        role = opt(argv, "--role") or "builder"
        sid = f"{role}-{n:06x}"
        s.setdefault("sessions", []).append({
            "id": sid, "role": role, "account": opt(argv, "--account"),
            "repo": opt(argv, "--repo"), "wip": 0, "state": "live", "claims": [],
        })  # fmt: skip
        save(s)
        print(f"joined as {sid}", file=sys.stderr)
        print(f"export CREW_SESSION={sid}")
        return 0
    if cmd == "claim":
        me = session_of(s)
        if me is None or me.get("state") != "live":
            return refuse("this session has not joined: run `crew join`")
        if s.get("drain"):
            return refuse("drain is on")
        if me.get("wip", 0) >= s.get("cap", 2):
            return refuse(
                f"{me['wip']} PRs waiting: review or restack one (`crew status`)"
            )
        me["wip"] = me.get("wip", 0) + 1
        me.setdefault("claims", []).append(int(argv[1].lstrip("#")))
        save(s)
        branch = opt(argv, "--branch") or f"crew/{argv[1]}"
        print(f"claimed #{argv[1]}: work on branch {branch}")
        return 0
    if cmd == "ready":
        if session_of(s) is None:
            return refuse("this session has not joined: run `crew join`")
        s.setdefault("ready", []).append(int(argv[1]))
        save(s)
        print(f"#{argv[1]} is ready for review")
        return 0
    if cmd == "stop":
        me = session_of(s)
        if me is None or me.get("state") != "live":
            return refuse("this session has not joined: run `crew join`")
        reason = opt(argv, "--reason") or ""
        me["state"] = "stopped"
        s.setdefault("stops", []).append(
            {"session": me["id"], "reason": reason, "note": opt(argv, "--note")}
        )
        save(s)
        print(f"stopped {me['id']} ({reason.split(':')[0]}): claims released")
        return 0
    if cmd == "drain":
        s["drain"] = {
            "by": "saksijas",
            "at": NOW,
            "reason": opt(argv, "--reason") or "",
        }
        save(s)
        print("drain is on: no new claims")
        return 0
    if cmd == "undrain":
        s["drain"] = None
        save(s)
        print("drain is off")
        return 0
    if cmd == "stop-all":
        if "--off" in argv:
            s["stop_all"] = None
            print("stop-all is off")
        else:
            s["stop_all"] = {"by": "saksijas", "at": NOW, "reason": ""}
            print("stop-all is on: every gated tool call is denied")
        save(s)
        return 0
    if cmd == "captain":
        q = s.get("captain", [])
        for i, p in enumerate(q, 1):
            print(f"{i}. #{p['number']} {p['repo']}  {p['reason']}")
        if not q:
            print("captain queue is empty")
        return 0
    print(f"crew: unknown command {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
