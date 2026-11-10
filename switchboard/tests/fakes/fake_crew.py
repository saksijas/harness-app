"""052: a fake `crew` CLI for tests (never the real crew, never ~/.crew).

Copied into a test's tmp dir with a shebang of the test's Python
(tests/crew_fixtures.py). It keeps its state in `$CREW_HOME/fake_crew.json`
and logs every call to `$CREW_HOME/fake_crew_calls.jsonl`. It speaks crew
v1.1's `--json` API (crew README "Client API v1.1", `v1.1/s1`, crew#6): one
JSON object on stdout, refusals `{ok: false, code, reason}` with exit 2, and
the stop-all file `$CREW_HOME/stop-all` while stop-all is on.

State keys (all optional): `drain`, `stop_all` ({by, at, reason} or null),
`sessions` ([{id, role, account, repo, wip, state, claims}]), `prs`
([{number, repo, session, item}]: PRs linked by `ready`, counted as their
lane's WIP), `cap` (2), `wip_scope` ("lane"), `captain` ([{number, repo,
reason, migration}]), `captain_rules` ({"<number>": [reasons]}: what
`captain check` answers; "*" for any PR), `stops` ([{session, reason, note}]), `refuse`
({command: reason}: exit 2 with code `refused`), `broken` (exit 1 on
everything but --version), `unavailable` (exit 3, store_unavailable),
`hang` (sleep), `garbage` (prints text, not JSON), `version`.

054: `knobs` ({name: {value, min, max, choices, signal, threshold,
direction}}: `knob register` replaces a row, as crew's `insert or replace`),
`lock` ({name: value}: knobs.lock.yaml, what a trial wrote; `knob get`
clamps it into the bounds as crew does) and `metrics` ({day: {name:
value}}: `metric put`). Names are crew's `<client>.<name>`, never `crew.`.

054 v1.2 (crew 0.1.2, crew#7): `pins` ({name: reason}: `knob pin|unpin`; a
pin ends a running trial and reverts its lock value, as crew does),
`trials` ({name: trial}: the latest trial, as `knob get --json`'s `trial`),
`knob list` as `{knobs: [...]}`, `metric put --batch` (JSON lines on stdin,
all checked before any is stored, `bad_metric`), and `rules`
({client: {repo, manifest}}: `rules register|list`). Every call holds an
exclusive lock on `$CREW_HOME/fake_crew.lock`, so two jobs calling at once
never lose each other's writes, and the state is written atomically.
"""

# ruff: noqa: E501 (crew's JSON shapes, kept one object per line)

import fcntl
import json
import os
import re
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("CREW_HOME") or "/nonexistent-crew-home")
STATE = HOME / "fake_crew.json"
CALLS = HOME / "fake_crew_calls.jsonl"
FLAG_FILE = HOME / "stop-all"
NOW = "2026-11-03T20:00:00+00:00"


KNOB_NAME = re.compile(r"^([a-z0-9][a-z0-9_-]*)\.([a-z0-9][a-z0-9_.-]*)$")


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save(s: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1, sort_keys=True))
    tmp.replace(STATE)
    sync_flag_file(s)


def sync_flag_file(s: dict) -> None:
    row = s.get("stop_all")
    if row:
        FLAG_FILE.write_text(json.dumps({"by": row.get("by"), "at": row.get("at"),
                                         "reason": row.get("reason") or None}) + "\n")  # fmt: skip
    elif FLAG_FILE.exists():
        FLAG_FILE.unlink()


def emit(obj: dict) -> int:
    print(json.dumps({"ok": True, **obj}))
    return 0


def refuse(code: str, reason: str, rc: int = 2) -> int:
    print(json.dumps({"ok": False, "code": code, "reason": reason}))
    print(f"crew: {reason}", file=sys.stderr)
    return rc


def opt(argv: list[str], name: str) -> str | None:
    if name in argv:
        i = argv.index(name)
        return argv[i + 1] if i + 1 < len(argv) else None
    return None


def session_of(s: dict) -> dict | None:
    sid = os.environ.get("CREW_SESSION")
    return next((x for x in s.get("sessions", []) if x["id"] == sid), None)


def lane(role: str | None, account: str | None) -> str:
    return f"{role or '-'}@{account or '-'}"


def lane_wip(s: dict, role: str | None, account: str | None) -> int:
    """Live sessions' claims (`wip`) plus PRs linked to any session of the lane."""
    mine = [
        x
        for x in s.get("sessions", [])
        if x["role"] == role and x.get("account") == account
    ]
    ids = {x["id"] for x in mine}
    n = sum(x.get("wip", 0) for x in mine if x.get("state", "live") == "live")
    return n + sum(
        1 for p in s.get("prs", []) if p.get("session") in ids and p.get("item") is None
    )


def flag(row: dict | None) -> dict | None:
    if not row:
        return None
    return {"by": row["by"], "at": row["at"], "reason": row.get("reason") or None}


def gate(s: dict, role: str | None, account: str | None) -> tuple[str, str] | None:
    if s.get("stop_all"):
        f = s["stop_all"]
        return "stop_all", f"stop-all is on (by {f['by']} at {f['at']})"
    if s.get("drain"):
        return "drain", "drain is on"
    if role:
        n, cap = lane_wip(s, role, account), s.get("cap", 2)
        if n >= cap:
            return "wip_cap", (
                f"{n} PRs waiting in lane {lane(role, account)}: review or restack one (`crew status`)"
            )
    return None


def status(s: dict) -> dict:
    cap = s.get("cap", 2)
    live = [x for x in s.get("sessions", []) if x.get("state", "live") == "live"]
    lanes: dict[str, dict] = {}
    sessions = []
    for x in live:
        name = lane(x["role"], x.get("account"))
        n = lane_wip(s, x["role"], x.get("account"))
        lanes.setdefault(name, {"lane": name, "role": x["role"], "account": x.get("account"),
                                "wip": n, "cap": cap})  # fmt: skip
        sessions.append({"id": x["id"], "role": x["role"], "account": x.get("account"),
                         "repo": x.get("repo"), "state": "live", "wip": n, "cap": cap,
                         "claims": x.get("claims", []), "lane": name, "seen_at": NOW})  # fmt: skip
    return {
        "version": 1, "drain": flag(s.get("drain")), "stop_all": flag(s.get("stop_all")),
        "stop_all_file": str(FLAG_FILE), "wip_scope": s.get("wip_scope", "lane"),
        "wip_cap": cap, "sessions": sessions, "lanes": list(lanes.values()),
        "captain": queue(s),
    }  # fmt: skip


def queue(s: dict) -> list[dict]:
    return [
        {"position": i, "number": p["number"], "repo": p["repo"], "reason": p["reason"],
         "migration": bool(p.get("migration")), "head": p.get("head"), "base": p.get("base")}
        for i, p in enumerate(s.get("captain", []), 1)
    ]  # fmt: skip


def parse_value(text: str):
    for cast in (int, float):
        try:
            return cast(text)
        except (TypeError, ValueError):
            pass
    return text


def num(x):
    return int(x) if x is not None and float(x).is_integer() else x


def knob_valid(k: dict, v) -> bool:
    if k.get("choices"):
        return v in k["choices"]
    if isinstance(v, bool) or not isinstance(v, int | float):
        return False
    return k["min"] <= v <= k["max"]


def knob_value(s: dict, name: str):
    """crew's effective value: the lock's, clamped into the bounds."""
    k = s["knobs"][name]
    v = s.get("lock", {}).get(name, k["value"])
    if knob_valid(k, v):
        return v
    if k.get("choices") or isinstance(v, bool) or not isinstance(v, int | float):
        return k["value"]
    return k["min"] if v < k["min"] else k["max"]


def knob_state(s: dict, name: str) -> dict:
    """crew v1.2's `knob get --json` object."""
    k = s["knobs"][name]
    pins = s.get("pins", {})
    return {"name": name, "value": knob_value(s, name), "default": k["value"],
            "min": num(k["min"]), "max": num(k["max"]), "choices": k["choices"],
            "source": "client", "pinned": name in pins,
            "pinned_at": NOW if name in pins else None,
            "pin_reason": pins.get(name) or None,
            "trial": s.get("trials", {}).get(name)}  # fmt: skip


def knob(s: dict, argv: list[str]) -> int:
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "list":
        return emit({"knobs": [knob_state(s, n) for n in sorted(s.get("knobs", {}))]})
    name = argv[2] if len(argv) > 2 else ""
    if sub == "get":
        if name not in s.get("knobs", {}):
            return refuse("unknown_knob", f"unknown knob {name}")
        return emit(knob_state(s, name))
    if sub in ("pin", "unpin"):
        if name not in s.get("knobs", {}):
            return refuse("unknown_knob", f"unknown knob {name}")
        pins = s.setdefault("pins", {})
        changed = (name not in pins) if sub == "pin" else (name in pins)
        if sub == "pin":
            t = s.get("trials", {}).get(name)
            if t and t["outcome"] == "running":  # crew: the trial ends, reverted
                s.setdefault("lock", {})[name] = t["old_value"]
                t.update(outcome="ended", ended_at=NOW, reason="pinned")
            pins[name] = opt(argv, "--reason") or ""
        else:
            pins.pop(name, None)
        save(s)
        out = {"name": name, "pinned": sub == "pin"}
        return emit(out | {"changed": changed} if sub == "pin" else out)
    if sub != "register":
        return refuse("usage", f"unknown knob command {sub!r}", 64)
    m = KNOB_NAME.match(name)
    if not m or m.group(1) == "crew":
        return refuse(
            "bad_knob",
            f"name must be <client>.<name> with a client other than crew: {name!r}",
        )
    raw, choices = opt(argv, "--value"), opt(argv, "--choices")
    lo, hi = opt(argv, "--min"), opt(argv, "--max")
    if choices:
        k = {
            "value": raw,
            "min": None,
            "max": None,
            "choices": [c.strip() for c in choices.split(",")],
        }
    elif lo is not None and hi is not None:
        lo, hi = num(float(lo)), num(float(hi))
        if lo > hi:
            return refuse("bad_knob", "min is above max")
        k = {"value": parse_value(raw), "min": lo, "max": hi, "choices": None}
    else:
        return refuse("bad_knob", "a knob needs min and max or choices")
    if not knob_valid(k, k["value"]):
        return refuse(
            "bad_knob", f"value {k['value']!r} is outside the bounds of {name}"
        )
    signal, direction = opt(argv, "--signal"), opt(argv, "--direction")
    threshold = opt(argv, "--threshold")
    if signal and (threshold is None or direction not in ("up", "down")):
        return refuse("bad_knob", "a signal needs --threshold and --direction up|down")
    k.update(
        signal=signal,
        threshold=float(threshold) if threshold else None,
        direction=direction,
    )
    s.setdefault("knobs", {})[name] = k
    save(s)
    return emit({"lines": [f"registered {name} = {k['value']!r}"]})


DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def metric_batch(s: dict, argv: list[str]) -> int:
    """crew v1.2: JSON lines on stdin; every line checked, then all stored."""
    default = opt(argv, "--day") or NOW[:10]
    rows = []
    for i, line in enumerate(sys.stdin.read().splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except ValueError:
            return refuse("bad_metric", f"line {i}: not JSON")
        name, value = (
            d.get("name") if isinstance(d, dict) else None,
            (d or {}).get("value"),
        )
        m = KNOB_NAME.match(name or "")
        if not m or m.group(1) == "crew":
            return refuse(
                "bad_metric",
                f"line {i}: name must be <client>.<name> with a client other than crew: {name!r}",
            )
        if isinstance(value, bool) or not isinstance(value, int | float):
            return refuse("bad_metric", f"line {i}: value must be a number: {value!r}")
        day = d.get("day", default)
        if not DAY.match(str(day)):
            return refuse("bad_metric", f"line {i}: bad day {day!r}")
        rows.append((day, name, float(value)))
    for day, name, value in rows:
        s.setdefault("metrics", {}).setdefault(day, {})[name] = value
    save(s)
    return emit({"put": len(rows)})


def rules_cmd(s: dict, argv: list[str]) -> int:
    sub = argv[1] if len(argv) > 1 else ""
    if sub == "list":
        return emit({"clients": [{"client": c, **r, "registered_at": NOW}
                                 for c, r in sorted(s.get("rules", {}).items())]})  # fmt: skip
    if sub != "register" or len(argv) < 3:
        return refuse("usage", "rules register <client> --repo R --manifest P", 64)
    client, repo, manifest = argv[2], opt(argv, "--repo"), opt(argv, "--manifest")
    if not re.match(r"^[a-z0-9][a-z0-9_-]*$", client) or client == "crew":
        return refuse(
            "bad_rules", f"client must be a lowercase name other than crew: {client!r}"
        )
    if not repo or not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo):
        return refuse("bad_rules", f"--repo must be owner/name: {repo!r}")
    if not manifest or manifest.startswith("/") or ".." in manifest.split("/"):
        return refuse(
            "bad_rules",
            f"--manifest must be a relative path inside the repo: {manifest!r}",
        )
    row = {"repo": repo, "manifest": manifest}
    changed = s.get("rules", {}).get(client) != row
    s.setdefault("rules", {})[client] = row
    save(s)
    return emit(
        {"client": client, "repo": repo, "manifest": manifest, "changed": changed}
    )


def metric(s: dict, argv: list[str]) -> int:
    if argv[1:2] == ["put"] and "--batch" in argv:
        return metric_batch(s, argv)
    if argv[1:2] != ["put"] or len(argv) < 4:
        return refuse("usage", "metric put <name> <value>", 64)
    name = argv[2]
    m = KNOB_NAME.match(name)
    if not m or m.group(1) == "crew":
        return refuse(
            "bad_knob",
            f"name must be <client>.<name> with a client other than crew: {name!r}",
        )
    try:
        value = float(argv[3])
    except ValueError:
        return refuse("usage", f"metric value must be a number: {argv[3]!r}")
    day = opt(argv, "--day") or NOW[:10]
    s.setdefault("metrics", {}).setdefault(day, {})[name] = value
    save(s)
    return emit({"lines": [f"{name} = {value:g} ({day})"]})


def main(argv: list[str]) -> int:
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "fake_crew.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return locked_main(argv)


def locked_main(argv: list[str]) -> int:
    with CALLS.open("a") as f:
        f.write(json.dumps({"argv": argv, "session": os.environ.get("CREW_SESSION"),
                            "env": sorted(os.environ)}) + "\n")  # fmt: skip
    if argv[:1] == ["--version"]:
        print(load().get("version", "crew 0.1.2"))
        return 0
    s = load()
    if s.get("hang"):
        time.sleep(30)
    if s.get("broken"):
        print("Traceback: the store is gone", file=sys.stderr)
        return 1
    if s.get("unavailable"):
        return refuse(
            "store_unavailable",
            "store unavailable (disk I/O error): run `crew doctor`",
            3,
        )
    if "--json" not in argv:
        print("crew: the fake speaks --json only", file=sys.stderr)
        return 64
    argv = [a for a in argv if a != "--json"]
    cmd = argv[0] if argv else ""
    if s.get("garbage"):
        print("this is not crew json output")
        return 0
    if cmd in s.get("refuse", {}):
        return refuse("refused", s["refuse"][cmd])
    if cmd == "status":
        return emit(status(s))
    if cmd == "check":
        me = session_of(s)
        if os.environ.get("CREW_SESSION") and (me is None or me.get("state") != "live"):
            return refuse("not_joined", "this session has not joined: run `crew join`")
        role, account = opt(argv, "--role"), opt(argv, "--account")
        if me is not None and not role:
            role, account = me["role"], me.get("account")
        if (got := gate(s, role, account)) is not None:
            return refuse(*got)
        return emit({"allowed": True, "scope": s.get("wip_scope", "lane"),
                     "lane": lane(role, account) if role else None,
                     "wip": lane_wip(s, role, account) if role else None,
                     "cap": s.get("cap", 2)})  # fmt: skip
    if cmd == "join":
        n = s.get("next", 0) + 1
        s["next"] = n
        role = opt(argv, "--role") or "builder"
        sid = f"{role}-{n:06x}"
        account, repo = opt(argv, "--account"), opt(argv, "--repo")
        s.setdefault("sessions", []).append({
            "id": sid, "role": role, "account": account, "repo": repo,
            "wip": 0, "state": "live", "claims": [],
        })  # fmt: skip
        save(s)
        print(f"joined as {sid}", file=sys.stderr)
        return emit({"session": sid, "role": role, "account": account, "repo": repo,
                     "lane": lane(role, account)})  # fmt: skip
    if cmd == "claim":
        me = session_of(s)
        if me is None or me.get("state") != "live":
            return refuse("not_joined", "this session has not joined: run `crew join`")
        if (got := gate(s, me["role"], me.get("account"))) is not None:
            return refuse(*got)
        item = int(argv[1].lstrip("#"))
        me["wip"] = me.get("wip", 0) + 1
        me.setdefault("claims", []).append(item)
        save(s)
        branch = opt(argv, "--branch") or f"crew/{item}"
        return emit({"repo": opt(argv, "--repo"), "item": item, "branch": branch,
                     "resumed": False})  # fmt: skip
    if cmd == "ready":
        me = session_of(s)
        if me is None or me.get("state") != "live":
            return refuse("not_joined", "this session has not joined: run `crew join`")
        number, repo = int(argv[1]), opt(argv, "--repo")
        item = me["claims"][-1] if me.get("claims") else None
        s.setdefault("ready", []).append(number)
        s.setdefault("prs", []).append({"number": number, "repo": repo,
                                        "session": me["id"], "item": item})  # fmt: skip
        save(s)
        return emit({"repo": repo, "number": number, "item": item,
                     "linked": "claim" if item is not None else "lane",
                     "lane": lane(me["role"], me.get("account"))})  # fmt: skip
    if cmd == "stop":
        me = session_of(s)
        if me is None or me.get("state") != "live":
            return refuse("not_joined", "this session has not joined: run `crew join`")
        reason = opt(argv, "--reason") or ""
        me["state"] = "stopped"
        s.setdefault("stops", []).append(
            {"session": me["id"], "reason": reason, "note": opt(argv, "--note")}
        )
        save(s)
        code = "error" if reason.startswith("error") else reason
        return emit({"session": me["id"], "code": code,
                     "kept": code in ("limit", "rotate:context", "error", "manual")})  # fmt: skip
    if cmd == "drain":
        s["drain"] = {
            "by": "saksijas",
            "at": NOW,
            "reason": opt(argv, "--reason") or "",
        }
        save(s)
        return emit({"lines": ["drain is on: no new claims"]})
    if cmd == "undrain":
        s["drain"] = None
        save(s)
        return emit({"lines": ["drain is off"]})
    if cmd == "stop-all":
        if "--off" in argv:
            s["stop_all"] = None
            line = "stop-all is off"
        else:
            s["stop_all"] = {"by": "saksijas", "at": NOW, "reason": ""}
            line = "stop-all is on: every gated tool call is denied"
        save(s)
        return emit({"lines": [line]})
    if cmd == "captain" and argv[1:2] == ["check"]:
        number, repo = int(argv[2]), opt(argv, "--repo")
        rules = s.get("captain_rules", {})
        reasons = list(rules.get(str(number), rules.get("*", [])))
        queued = any(
            p["number"] == number and p["repo"] == repo for p in s.get("captain", [])
        )
        enqueued = False
        if "--enqueue" in argv and reasons and not queued:
            s.setdefault("captain", []).append({
                "number": number, "repo": repo, "reason": "; ".join(reasons),
                "migration": any(r.startswith("migration") for r in reasons),
            })  # fmt: skip
            save(s)
            enqueued = True
        return emit({"repo": repo, "number": number, "captain": bool(reasons),
                     "migration": any(r.startswith("migration") for r in reasons),
                     "reasons": reasons, "queued": queued, "enqueued": enqueued})  # fmt: skip
    if cmd == "captain":
        return emit({"queue": queue(s)})
    if cmd == "knob":  # 054
        return knob(s, argv)
    if cmd == "metric":  # 054
        return metric(s, argv)
    if cmd == "rules":  # 054 v1.2
        return rules_cmd(s, argv)
    return refuse("usage", f"unknown command {cmd!r}", 64)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
