"""088 R1: a stand-in for the platform's scripts/crew/crew.py, imported by
the protocol bridge. It has only the contract names the bridge uses, with
their real parameter names, and simplified rules (the real ones stay in
crew). The scenario is `.fake_crew.json` at the checkout root (two levels up,
as crew's own ROOT): {"mode", "issues", "unread", "user_id", "missing",
"reshape", "lint_refuse", "issue_state"}. 088 R2: the rule names keep
Linear's comments and the posted lines in `.fake_linear.json` and
`.fake_posted.json` beside it, so a rerun sees what the first run wrote.
`needs_items` calls `need_asks` through the module global, as crew's does,
so the bridge's ask-id wrapper is exercised."""

import hashlib  # 088 R2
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

    class Unreachable(Exception):  # 088 T17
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
    q = " ".join((question or "").split()).encode()
    return f"ask:{issue}:{hashlib.sha256(q).hexdigest()}"  # 088 R2: as crew's


def parse_issue_rulings(comments):
    """The scenario's comments are already entries; 088 R2: a written comment
    (one with a body) reads its `ruled <subject>: <answer> (<actor>, <how>)`
    line."""
    out = []
    for c in comments:
        if "kind" in c:
            out.append(c)
            continue
        for line in (c.get("body") or "").splitlines():
            if line.startswith("ruled ") and line.endswith(")") and ": " in line:
                subject, rest = line[len("ruled ") :].split(": ", 1)
                answer, paren = rest.rsplit(" (", 1)
                actor = paren[:-1].split(", ", 1)[0]
                out.append({
                    "kind": "ruled", "subject": subject, "answer": answer,
                    "actor": actor, "commentId": c.get("id"), "line": line,
                })  # fmt: skip
    return out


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
                "byDate": a.get("byDate"), "ageHours": 2.0, "pr": a.get("pr"),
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
    for issue in _issues():  # 088 T11: what was written is read back
        entries = parse_issue_rulings(issue["comments"])
        items += need_asks(issue["identifier"], entries, now)
    if os.path.isdir(os.path.join(state, "posted")):  # alarms: crew's own claims
        items.append({
            "person": SCENARIO.get("alarm_person", NEEDS_SEAT),  # 088 T11
            "issue": None, "kind": "alarm",
            "question": "alarm · credential: gh", "default": None,
            "byDate": None, "ageHours": 1.0, "pr": None, "subject": None,
        })  # fmt: skip
    return items, since, list(SCENARIO.get("unread", []))


# 088 R2: the names `rule` calls
APPLY_ISSUE = "query apply issue"
APPLY_DEFAULT_MAX = 160
BACKUPS = {"Michael": ("Dhaval", "Oscar"), "Mustafa": ("Dhaval", "Michael", "Oscar")}
_LINEAR = os.path.join(ROOT, ".fake_linear.json")
_POSTED = os.path.join(ROOT, ".fake_posted.json")


def _load(path, default):
    return json.load(open(path)) if os.path.exists(path) else default


def _save(path, doc):
    # 088 T18: written whole, then moved in: the E2E harness reads these files
    # while a rule runs, and a half-written file read as empty JSON (a flake)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f)
    os.replace(tmp, path)


def _issues():
    return _load(_LINEAR, SCENARIO.get("issues", []))


def linear(query, variables, key, opener=None):
    if MODE == "linear_error":
        raise LinearError("Linear HTTP 401")
    if "comment(id" in query:
        for issue in _issues():
            if any(c.get("commentId", c.get("id")) == variables["id"]
                   for c in issue["comments"]):  # fmt: skip
                ident = issue["identifier"]
                issue = {"id": f"i-{ident}", "identifier": ident}
                return {"comment": {"id": variables["id"], "issue": issue}}
        return {"comment": None}
    if query == APPLY_ISSUE:
        state = SCENARIO.get("issue_state", "started")
        return {"issue": {"id": variables["id"], "state": {"type": state}}}
    raise AssertionError(query)


def issue_comments(key, issue, opener=None):
    found = next(i for i in _issues() if i["identifier"] == issue)
    return f"i-{issue}", found["comments"]


def claimed_comment(issue, body, key, *, api_key, state=STATE, opener=None, at=None):
    if MODE == "linear_unsure":
        return "unsure", f"Linear unreachable (timeout); {key} on {issue} kept"
    issues = _issues()
    found = next(i for i in issues if i["identifier"] == issue)
    if any(f"Key {key}" in (c.get("body") or "") for c in found["comments"]):
        return "exists", f"already on {issue}"
    n = sum(len(i["comments"]) for i in issues)
    found["comments"].append({"id": f"w-{n}", "body": body, "author": "Mustafa"})
    _save(_LINEAR, issues)
    return "filed", f"filed on {issue}"


def backups_of(owners):
    names = [HANDLES.get(o, o) for o in owners or ()]
    backups = tuple(dict.fromkeys(
        b for n in names for b in BACKUPS.get(n, ()) if b not in names
    ))  # fmt: skip
    return names, backups, [n for n in names if not BACKUPS.get(n)]


def _people(owners):
    return list(dict.fromkeys(HANDLES.get(o, o) for o in owners or ())) or [NEEDS_SEAT]


def _about(entry):
    subject, issue = entry["subject"], entry["issue"]
    return subject if subject and subject.startswith(issue) else f"{issue} · {subject}"


def _mention(name):
    return next((f"<@{u}>" for u, who in HANDLES.items() if who == name), name)


def event_head(text):
    return text.split(" ", 1)[0] if text else None


def sent_problem(text, head):
    return None


def _posted(thread, line, extra, state=STATE, channel=None):
    return [line, extra] in _load(_POSTED, [])


def post(thread, line, *, channel=None, environ=None, state=STATE, opener=None,
         extra=None, at=None, host=None, run=None):  # fmt: skip
    if MODE == "slack_down":
        return 1, "slack unreachable (timeout); the line may be in the thread"
    done = _load(_POSTED, [])
    if [line, extra] in done:
        return 1, "refused: an equal line was posted at 1.1"
    _save(_POSTED, [*done, [line, extra]])
    return 0, f"posted 1.{len(done) + 1} in {thread}"


# end 088 R2


# 088 T17: the fleet and loop readers. The scenario's `roster` is crew's
# own reading already: {"loops": roster_loops' rows, "named": fleet_named's
# entries}; `records` are crew's record files, as read_records returns them.
import re  # noqa: E402

STOPPED_KEPT = timedelta(hours=24)
PARKED_EVENT = re.compile(r"^stopped · .*\(parked: (?P<condition>[a-z-]+)\)$")
PARKED_STATE = re.compile(r"^stopped \(parked: ([a-z-]+)\)$")
HOST = "MAC"


def host_name():
    return HOST


def thread_ts(thread, state=STATE):
    if SCENARIO.get("no_roster"):
        return None, "'roster' is not a thread ts"
    return "1793123206.742409", None


def thread_messages(token, opener, thread, channel=None, pages=50):
    if MODE == "slack_error":
        raise SlackError("missing_scope")
    if MODE == "slack_down":
        raise daily.Unreachable("timeout")
    return [{"ts": "1.0", "text": "roster"}]


def roster_loops(records, messages, at):
    roster = SCENARIO.get("roster") or {}
    return list(roster.get("loops", [])), dict(roster.get("left_out", {}))


def fleet_named(messages):
    return list((SCENARIO.get("roster") or {}).get("named", []))


def fleet(messages, at):
    return ["fleet (roster thread):"] + [
        f"  {row['person']}@{row['machine']} {row['loop']}"
        for row in roster_loops([], messages, at)[0]
    ]


def split_loop(loop, person=None):
    loop = loop or ""
    if person:
        head, local = loop[: len(person) + 1], loop[len(person) + 1 :]
        if local and head.casefold() == f"{person}-".casefold():
            return person.casefold(), local
        return None, loop
    m = re.fullmatch(r"([A-Za-z]+)-(b\d+|[a-z]+(?:-?\d+)?)", loop)
    return (m[1].casefold(), m[2]) if m else (None, loop)


def local_loop(loop, person=None):
    return split_loop(loop, person)[1]


def fleet_loop(loop, person):
    return f"{person.lower()}-{local_loop(loop, person)}"


def role_of(loop):
    loop = local_loop(loop)
    if re.fullmatch(r"b\d+", loop):
        return "builder"
    return re.sub(r"-?\d+$", "", loop)


def loop_role(loop, skill):
    named = re.search(r"crew-([a-z-]+)/SKILL\.md$", skill or "")
    return named.group(1) if named else re.sub(r"\d+$", "", role_of(loop))


def rotate_at(loop, skill):
    return 300_000 if loop_role(loop, skill) in ("builder", "briefer") else 200_000


def read_records(state=STATE):
    return list(SCENARIO.get("records", []))


def launch_prompt(loop, person, host, skill, note=None):
    prompt = (
        f"You are crew loop {fleet_loop(loop, person)} on {host}, started by "
        f"{person}. Follow the role skill at {skill}."
    )
    return prompt + (f" Resume from the note at {note}." if note else "")


# end 088 T17


for _name in SCENARIO.get("missing", []):
    del globals()[_name]
if SCENARIO.get("reshape"):

    def need_asks(issue_key, entries, now):
        return []


if MODE == "exit_on_import":
    sys.exit(3)
