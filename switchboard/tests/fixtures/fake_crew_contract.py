"""088 R1: a stand-in for the platform's scripts/crew/crew.py, imported by
the protocol bridge. It has only the contract names the bridge uses, with
their real parameter names, and simplified rules (the real ones stay in
crew). The scenario is `.fake_crew.json` at the checkout root (two levels up,
as crew's own ROOT): {"mode", "issues", "unread", "user_id", "missing",
"reshape", "lint_refuse"}. `needs_items` calls `need_asks` through the module
global, as crew's does, so the bridge's ask-id wrapper is exercised."""

import json
import os
import sys
import urllib.request
from datetime import UTC, datetime, timedelta

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
STATE = os.path.abspath(os.environ.get("CREW_STATE_DIR") or "/nonexistent")
_path = os.path.join(ROOT, ".fake_crew.json")
SCENARIO = json.load(open(_path)) if os.path.exists(_path) else {}  # noqa: SIM115
MODE = SCENARIO.get("mode", "ok")
CALLED = os.path.join(ROOT, ".fake_called")

if MODE == "import_error":
    raise RuntimeError("crew broke at import")
if MODE == "noisy":
    print("crew chatter on stdout")

HANDLES = {"U1": "Mustafa", "U2": "Dhaval"}
NEEDS_SEAT = "Michael"
NOW = datetime(2026, 11, 17, 15, 0, tzinfo=UTC)


class LinearError(Exception):
    pass


class SlackError(Exception):
    pass


class _Daily:
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        pass


daily = _Daily()


def now_utc():
    return NOW


def stamp(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def next_sitting(t):
    return t.replace(hour=22, minute=0, second=0)


def linear_key():
    return os.environ.get("LINEAR_API_KEY")


def user_token(environ):
    token = environ.get("SLACK_USER_TOKEN") or ""
    if not token:
        return None, "host: credential SLACK_USER_TOKEN"
    return token, None


def slack(opener, method, token, body=None, params=None):
    if MODE == "slack_error":
        raise SlackError("invalid_auth")
    assert method == "auth.test"
    return {"ok": True, "user_id": SCENARIO.get("user_id", "U1")}


def lint_line(text):
    return "refused: not a line" if SCENARIO.get("lint_refuse") else None


def ask_key(issue, question):
    return f"ask:{issue}:{' '.join((question or '').split())}"


def parse_issue_rulings(comments):
    return list(comments)  # the scenario's comments are already entries


def open_asks(issue, entries, doubtful=None):
    out = []
    for e in entries:
        if e["kind"] == "ask":
            out.append(e)
        elif e["kind"] == "ruled":
            out = [a for a in out if a.get("subject") != e.get("subject")]
    return out


def need_asks(issue, entries, now):
    out, seen = [], set()
    for a in open_asks(issue, entries):
        kind = "T2" if a.get("tier") == "T2" else "T1-past"
        key = (ask_key(issue, a["question"]), a.get("subject"))
        for person in [HANDLES.get(o, o) for o in a.get("owner") or []] or [NEEDS_SEAT]:
            if (person, key) in seen:
                continue
            seen.add((person, key))
            item = {
                "person": person, "issue": issue, "kind": kind,
                "question": a["question"],
                "default": None if kind == "T2" else a.get("default"),
                "byDate": a.get("byDate"), "ageHours": 2.0, "pr": None,
                "subject": a.get("subject"),
            }  # fmt: skip
            if MODE == "item_reshaped":
                del item["byDate"]
            out.append(item)
    return out


def needs_items(now, key, opener=None, run=None, state=STATE, repo="x/y"):
    open(CALLED, "a").write("needs_items\n")  # noqa: SIM115
    if MODE == "linear_error":
        raise LinearError("Linear HTTP 401")
    if MODE == "boom":
        raise KeyError("nodes")
    since = now - timedelta(days=1)
    items = []
    for issue in SCENARIO.get("issues", []):
        entries = parse_issue_rulings(issue["comments"])
        items += need_asks(issue["identifier"], entries, now)
    if os.path.isdir(os.path.join(state, "posted")):  # alarms: crew's own claims
        items.append({
            "person": NEEDS_SEAT, "issue": None, "kind": "alarm",
            "question": "alarm · credential: gh", "default": None,
            "byDate": None, "ageHours": 1.0, "pr": None, "subject": None,
        })  # fmt: skip
    return items, since, list(SCENARIO.get("unread", []))


for _name in SCENARIO.get("missing", []):
    del globals()[_name]
if SCENARIO.get("reshape"):

    def need_asks(issue_key, entries, now):
        return []


if MODE == "exit_on_import":
    sys.exit(3)
