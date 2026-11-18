"""088 R1: the protocol bridge. It runs crew's own code and prints JSON.

    python3 -I bridge.py --repo <platform checkout> <verb>

It puts `<repo>/scripts/crew` on `sys.path`, imports `crew`, and calls crew's
functions: Switchboard never copies a regex, a kind rule or a grammar. It is
its own process, launched by `CrewPlatform` (core/crew_platform.py); the
daemon never imports it or crew. Stdlib only, Python 3.10+ (it runs under the
platform's interpreter, not Switchboard's).

Verbs (each runs `check` first, so a renamed crew fails loudly and reads or
writes nothing):

- `check`: every crew name the bridge calls exists with the parameters it
  passes;
- `needs [--person P]`: crew's `needs` pipeline (`needs_items`: the Linear
  scan, `parse_issue_rulings`, `open_asks`, `need_asks`, the verdict asks,
  the alarms under CREW_STATE_DIR, the PRs' `decided:` lines) as a NeedsDoc,
  each ask's `askId` its Linear comment id;
- `whoami`: Slack `auth.test` for SLACK_USER_TOKEN, through crew's `HANDLES`;
- `lint LINE`: crew's `lint_line`.
- `rule ASK-ID --answer TEXT [--default] [--subject S]` (088 R2): a ruling
  written through crew. See `rule` below.
- (088 T17) `status-fleet`: crew's `status --fleet` read (the roster thread
  through `thread_messages`, then `roster_loops` and `fleet_named`, as
  crew's `fleet` reads them) as `{asOf, people, lines}`, `lines` being
  crew's own `fleet` text;
- (088 T17) `loops --person P [--loop KEY=SKILL ...]`: per policy loop its
  fleet name, role (`loop_role`), context ceiling (`rotate_at`) and crew's
  record of it on this host (`read_records`);
- (088 T17) `launch-prompt KEY --person P --skill S`: crew's own
  `launch_prompt` for this host (`host_name`).

The answer is one JSON object on stdout. Exit codes: 0 done; 1 partial
(`needs` with `unread`, a `rule` half done) or refused (`lint`, `whoami`,
`rule`); 2 nothing done, with `reason`; 4 protocol changed, with `missing`
and `reason`."""

import argparse
import contextlib
import inspect
import json
import os
import re  # 088 T17
import sys
import traceback
import urllib.request
from datetime import timedelta  # 088 T17

# The crew names the bridge calls, each with the leading parameters it passes
# (by name, in order). A name that is gone, or a function whose parameters no
# longer start this way, is a protocol change.
CALLS = {
    "needs_items": ("now", "key"),
    "need_asks": ("issue", "entries", "now"),
    "open_asks": ("issue", "entries"),
    "next_sitting": ("t",),
    "stamp": ("t",),
    "now_utc": (),
    "linear_key": (),
    "user_token": ("environ",),
    "slack": ("opener", "method", "token"),
    "lint_line": ("text",),
    # 088 R2: rule
    "linear": ("query", "variables", "key"),
    "issue_comments": ("key", "issue"),
    "parse_issue_rulings": ("comments",),
    "ask_key": ("issue", "question"),
    "backups_of": ("owners",),
    "_people": ("owners",),
    "_about": ("entry",),
    "_mention": ("name",),
    "event_head": ("text",),
    "sent_problem": ("text", "head"),
    "claimed_comment": ("issue", "body", "key"),
    "post": ("thread", "line"),
    "_posted": ("thread", "line", "extra"),
    # end 088 R2
    # 088 T17: status-fleet, loops, launch-prompt
    "thread_ts": ("thread", "state"),
    "thread_messages": ("token", "opener", "thread"),
    "roster_loops": ("records", "messages", "at"),
    "fleet_named": ("messages",),
    "fleet": ("messages", "at"),
    "role_of": ("loop",),
    "split_loop": ("loop", "person"),
    "local_loop": ("loop", "person"),
    "fleet_loop": ("loop", "person"),
    "loop_role": ("loop", "skill"),
    "rotate_at": ("loop", "skill"),
    "read_records": ("state",),
    "host_name": (),
    "launch_prompt": ("loop", "person", "host", "skill", "note"),
    # end 088 T17
}
# Names the bridge reads or catches, with what they must be.
VALUES = {
    "HANDLES": dict,
    "LinearError": type,
    "SlackError": type,
    "daily.NoRedirect": type,
    "APPLY_ISSUE": str,  # 088 R2: the issue's state, as apply-default reads it
    "APPLY_DEFAULT_MAX": int,  # 088 R2: an answer's characters on the line
    # 088 T17
    "STATE": str,
    "STOPPED_KEPT": timedelta,
    "PARKED_EVENT": re.Pattern,
    "PARKED_STATE": re.Pattern,
    "daily.Unreachable": type,
    # end 088 T17
}
# The NeedsDoc item fields the bridge takes from each crew item.
ITEM_KEYS = (
    "person", "issue", "kind", "question", "default", "byDate", "ageHours",
    "pr", "subject",
)  # fmt: skip
SCRIPT = "scripts/crew/crew.py"


class Done(Exception):
    def __init__(self, code: int, doc: dict) -> None:
        super().__init__(code)
        self.code, self.doc = code, doc


def fail(code: int, reason: str, **extra) -> Done:
    return Done(code, {**extra, "reason": reason})


def changed(missing: list) -> Done:
    return fail(4, f"protocol changed: {', '.join(missing)}", missing=missing)


def load(repo: str):
    """crew, imported from the checkout. Its stdout is the bridge's stderr."""
    if not os.path.isfile(os.path.join(repo, SCRIPT)):
        raise changed([SCRIPT])
    sys.path.insert(0, os.path.join(repo, "scripts", "crew"))
    try:
        import crew
    except (Exception, SystemExit) as exc:
        traceback.print_exc()
        raise fail(2, f"cannot import crew: {type(exc).__name__}: {exc}") from None
    return crew


def _get(crew, dotted: str):
    obj = crew
    for part in dotted.split("."):
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def missing(crew) -> list:
    out = []
    for name, params in CALLS.items():
        fn = _get(crew, name)
        if not callable(fn):
            out.append(name)
            continue
        try:
            got = tuple(inspect.signature(fn).parameters)[: len(params)]
        except (TypeError, ValueError):
            got = None
        if got != params:
            out.append(f"{name}({', '.join(params)})")
    for name, kind in VALUES.items():
        if not isinstance(_get(crew, name), kind):
            out.append(name)
    return sorted(out)


def check(crew) -> dict:
    gone = missing(crew)
    if gone:
        raise changed(gone)
    return {"ok": True, "names": len(CALLS) + len(VALUES)}


def with_ask_ids(crew):
    """crew's `need_asks`, wrapped so each ask item carries `askId`: the
    comment id of the open ask it lists. crew decides the items; the bridge
    runs `need_asks` again on each open ask alone and takes, for an equal
    item, the first ask that yields it (crew's own first-wins order)."""
    original = crew.need_asks

    def need_asks(issue, entries, now, *args, **kwargs):
        items = original(issue, entries, now, *args, **kwargs)
        ids: dict = {}
        for ask in crew.open_asks(issue, entries):
            for item in original(issue, [ask], now, *args, **kwargs):
                ids.setdefault(_same(item), ask.get("commentId"))
        for item in items:
            item["askId"] = ids.get(_same(item))
        return items

    return need_asks


def _same(item: dict) -> str:
    return json.dumps([item.get(k) for k in ITEM_KEYS], sort_keys=True, default=str)


def needs(crew, person) -> tuple:
    key = crew.linear_key()
    if not key:
        raise fail(2, "host: credential LINEAR_API_KEY")
    now = crew.now_utc()
    crew.need_asks = with_ask_ids(crew)  # needs_items calls it by its global
    try:
        got = crew.needs_items(now, key)
    except crew.LinearError as exc:
        raise fail(2, f"{exc}; nothing listed") from None
    if not (isinstance(got, tuple) and len(got) == 3):
        raise changed(["needs_items -> (items, since, unread)"])
    items, since, unread = got
    gone = sorted({f"item.{k}" for i in items for k in ITEM_KEYS if k not in i})
    if gone:
        raise changed(gone)
    if person:
        items = [i for i in items if i["person"].casefold() == person.casefold()]
    doc = {
        "asOf": crew.stamp(now),
        "since": crew.stamp(since),
        "nextSitting": crew.stamp(crew.next_sitting(now)),
        "items": [
            {
                **{k: i[k] for k in ITEM_KEYS},
                "askId": i.get("askId"),
                "title": i.get("title"),  # crew's scan reads neither today
                "url": i.get("url"),
            }
            for i in items
        ],
        "unread": [str(u) for u in unread],
    }
    return (1 if doc["unread"] else 0), doc


def whoami(crew) -> tuple:
    token, why = crew.user_token(os.environ)
    if not token:
        raise fail(2, why)
    opener = urllib.request.build_opener(crew.daily.NoRedirect)
    try:
        answer = crew.slack(opener, "auth.test", token, body={})
    except Exception as exc:  # crew's SlackError, or daily's Unreachable
        raise fail(1, f"auth.test: {exc}", userId=None, person=None) from None
    user = answer.get("user_id")
    person = crew.HANDLES.get(user)
    if person is None:
        reason = f"{user or 'no user'} is not in crew's HANDLES"
        return 1, {"userId": user, "person": None, "reason": reason}
    return 0, {"userId": user, "person": person, "reason": None}


def lint(crew, line: str) -> tuple:
    refusal = crew.lint_line(line)
    return (1 if refusal else 0), {"ok": refusal is None, "reason": refusal}


# 088 R2: a ruling written through crew.
#
# The ask is an ask comment's id (the NeedsDoc `askId`). The bridge reads the
# comment's issue, then re-reads the issue whole with crew's `issue_comments`
# and `parse_issue_rulings`, and refuses, writing nothing: an ask that is no
# longer open (`open_asks`), a closed issue, a person (`whoami`) who is not an
# owner (`_people`) or a backup (`backups_of`), `--default` on a T2 ask or an
# ask without one, a line `lint_line`/`sent_problem` refuse, and a comment
# crew would not read as closing the ask. Then it writes the comment with
# crew's `claimed_comment` (one per key: a claim under CREW_STATE_DIR and a
# comment id derived from the key, so Linear refuses a second) and posts the
# line with crew's `post` into `rulings`, `--extra` the key (one per key).
#
# The comment, in the form crew's planner skill writes (contract §2.1):
#     ruled <subject>: <answer> (<Name>, in writing)
#     Key rule:<issue>:<sha of the question, as ask_key>
# A person applying the ask's default is still the person deciding: crew's
# `(engine, default)` and `(LOOP, default)` mean "nobody decided" (rulings.md
# §3), so `--default` writes the default as the answer, `(Name, in writing)`.
# The answer is one line in the comment (its whitespace runs, line breaks
# included, become one space: a second line would leave the actor paren off
# the `ruled` line); the Slack line cuts it at crew's APPLY_DEFAULT_MAX, as
# `apply_lines` cuts a default.
#
# A rerun (a crash, a double click) finds the key on the issue: it writes no
# comment and posts the line, built from that comment, unless it is posted.

RULINGS = "rulings"
RULE_COMMENT = "query($id: String!) { comment(id: $id) { id issue { id identifier } } }"
CLOSED = ("completed", "canceled")


def _result(linear=None, slack=None, ruling=None, line=None, reason=None) -> dict:
    return {
        "linear": linear, "slack": slack, "ruling": ruling, "line": line,
        "reason": reason,
    }  # fmt: skip


def refused(reason: str, **kw) -> Done:
    """Nothing written: exit 1 with the reason."""
    return Done(1, _result("skipped", "skipped", reason=reason, **kw))


def nothing(reason: str) -> Done:
    """Nothing written, nothing read to act on: exit 2 with the reason."""
    return Done(2, _result("skipped", "skipped", reason=reason))


def rule_key(crew, issue: str, question: str) -> str:
    return f"rule:{issue}:{crew.ask_key(issue, question).rsplit(':', 1)[-1]}"


def _same_ask(a: dict, b: dict) -> bool:
    keys = ("commentId", "subject", "question", "line")
    return all(a.get(k) == b.get(k) for k in keys)


def ruling_text(subject: str, answer: str, person: str) -> str:
    return f"{subject}: {answer} ({person}, in writing)"


def slack_line(crew, issue: str, ask: dict, answer: str, person: str) -> str:
    """`ruled <@owners> <about>: <answer cut> (<Name>, in writing)`, the form
    of crew's `apply_lines` with a person's actor."""
    owners = " ".join(crew._mention(n) for n in crew.backups_of(ask["owner"])[0])
    about = crew._about({**ask, "issue": issue})
    cut = answer[: crew.APPLY_DEFAULT_MAX]
    return " ".join(p for p in ("ruled", owners, ruling_text(about, cut, person)) if p)


def _read(crew, key: str, ask_id: str) -> tuple:
    """(issue key, state type, comments): the ask comment's issue,
    read again whole. Raises Done(2) on a Linear error: nothing written."""
    try:
        found = crew.linear(RULE_COMMENT, {"id": ask_id}, key).get("comment")
        issue = (found or {}).get("issue") or {}
        if not issue.get("identifier"):
            raise nothing(f"Linear: no ask comment {ask_id}; nothing written")
        issue_id, comments = crew.issue_comments(key, issue["identifier"])
        got = crew.linear(crew.APPLY_ISSUE, {"id": issue_id or issue["id"]}, key)
    except crew.LinearError as exc:
        raise nothing(f"{exc}; nothing written") from None
    kind = ((got.get("issue") or {}).get("state") or {}).get("type")
    return issue["identifier"], kind, comments


def _the_ask(entries: list, ask_id: str, subject) -> dict:
    asks = [
        e for e in entries
        if e.get("kind") == "ask" and e.get("commentId") == ask_id
        and (subject is None or e.get("subject") == subject)
    ]  # fmt: skip
    if not asks:
        what = f" with subject {subject}" if subject else ""
        raise refused(f"no ask in comment {ask_id}{what}")
    if len(asks) > 1:
        subjects = ", ".join(str(a.get("subject")) for a in asks)
        raise refused(
            f"comment {ask_id} holds {len(asks)} asks ({subjects}); "
            "name one with --subject"
        )
    return asks[0]


def _post_line(crew, line: str, key: str) -> tuple:
    """(slack outcome, reason) for the line, posted once per key."""
    if crew._posted(RULINGS, line, key):
        return "duplicate", None
    code, said = crew.post(RULINGS, line, extra=key)
    if code == 0:
        return "posted", None
    if crew._posted(RULINGS, line, key):  # another run posted it meanwhile
        return "duplicate", None
    return "error", str(said)


def rule(crew, ask_id: str, answer, use_default: bool, subject) -> tuple:
    key = crew.linear_key()
    if not key:
        raise nothing("host: credential LINEAR_API_KEY")
    try:
        code, me = whoami(crew)  # the name is Slack's, never config's
    except Done as done:
        raise nothing(str(done.doc.get("reason"))) from None
    person = me.get("person")
    if code or not person:
        raise refused(f"who you are is not read: {me.get('reason')}")
    issue, state, comments = _read(crew, key, ask_id)
    entries = crew.parse_issue_rulings(comments)
    ask = _the_ask(entries, ask_id, subject)
    owners, backups = crew._people(ask["owner"]), crew.backups_of(ask["owner"])[1]
    if person not in (*owners, *backups):
        about = crew._about({**ask, "issue": issue})
        raise refused(
            f"{person} is not an owner or a backup of {about}"
            f" (owners: {', '.join(owners)}; backups: {', '.join(backups) or 'none'})"
        )
    rkey = rule_key(crew, issue, ask["question"] or "")
    keyed = next(
        (c for c in comments if f"Key {rkey}" in (c.get("body") or "").splitlines()),
        None,
    )
    if keyed is not None:  # ruled by an earlier run: post its line if owed
        parsed = crew.parse_issue_rulings([keyed])
        done = [e for e in parsed if e.get("kind") == "ruled"]
        if not done or not done[0].get("answer") or not done[0].get("actor"):
            raise refused(f"the comment keyed {rkey} carries no ruling crew reads")
        said = done[0]["answer"]
        line = slack_line(crew, issue, ask, said, done[0]["actor"])
        ruling = ruling_text(ask.get("subject") or issue, said, done[0]["actor"])
        slack, why = _post_line(crew, line, rkey)
        out = _result("skipped", slack, f"ruled {ruling}", line, why)
        return (0 if why is None else 1), out
    if state in CLOSED:
        raise refused(f"{issue} is {state}")
    if not any(_same_ask(a, ask) for a in crew.open_asks(issue, entries)):
        raise refused("already ruled")
    if use_default:
        if ask.get("tier") == "T2":
            raise refused("A T2 ask has no default")
        if not ask.get("default"):
            raise refused("That ask has no default")
        answer = ask["default"]
    answer = " ".join((answer or "").split())
    if not answer:
        raise refused("the answer is empty")
    ruling = f"ruled {ruling_text(ask.get('subject') or issue, answer, person)}"
    comment = f"{ruling}\nKey {rkey}"
    line = slack_line(crew, issue, ask, answer, person)
    problem = crew.lint_line(line) or crew.sent_problem(line, crew.event_head(line))
    if problem:
        raise refused(f"crew refuses the line: {problem}", ruling=ruling, line=line)
    at = crew.stamp(crew.now_utc())
    pending = {"id": "pending", "createdAt": at, "body": comment, "author": person}
    after = crew.parse_issue_rulings([*comments, pending])
    if any(_same_ask(a, ask) for a in crew.open_asks(issue, after)):
        why = "crew would not read this ruling as closing the ask"
        raise refused(why, ruling=ruling, line=line)
    outcome, said = crew.claimed_comment(issue, comment, rkey, api_key=key)
    if outcome not in ("filed", "exists"):  # unsure or failed: no line yet
        return 1, _result("error", "skipped", ruling, line, str(said))
    slack, why = _post_line(crew, line, rkey)
    linear = "ok" if outcome == "filed" else "skipped"
    return (0 if why is None else 1), _result(linear, slack, ruling, line, why)


# end 088 R2

# 088 T17: the crew view's reads, through crew's own readers.
#
# `status-fleet` is crew's `status --fleet` (`status_fleet`) without its
# text: the same token (`user_token`), thread (`thread_ts('roster')`) and
# read (`thread_messages`), then the rows crew's `fleet` prints, taken from
# the readers it prints them from: `roster_loops` (a loop a machine line
# names) and `fleet_named` (a loop only protocol 9's fleet-wide lines name),
# with `fleet`'s own leave-outs. `lines` is crew's `fleet` text itself, so
# the desk can show crew's words. A Slack refusal (crew's exit 1) and no
# token or thread (exit 2) are exit 2 here: nothing read.


def _person_of(crew, name: str) -> str:
    """The person a fleet-wide name starts with, as written (`Michael-b2`)."""
    prefix, _local = crew.split_loop(name, None)
    return name[: len(prefix)] if prefix else ""


def _stamp_of(crew, ts: float) -> str:
    from datetime import datetime, timezone

    utc = timezone.utc  # noqa: UP017 (Python 3.10: the platform's interpreter)
    return crew.stamp(datetime.fromtimestamp(ts, utc))


def status_fleet(crew) -> tuple:
    token, why = crew.user_token(os.environ)
    if not token:
        raise fail(2, str(why))
    ts, problem = crew.thread_ts("roster", crew.STATE)
    if problem:
        raise fail(2, f"refused: {problem}")
    opener = urllib.request.build_opener(crew.daily.NoRedirect)
    try:
        messages = crew.thread_messages(token, opener, ts)
    except crew.SlackError as exc:
        raise fail(2, f"slack refused the read: {exc}") from None
    except crew.daily.Unreachable as exc:
        raise fail(2, f"slack unreachable ({exc})") from None
    at = crew.now_utc()
    loops, left_out = crew.roster_loops([], messages, at)
    people: dict = {}

    def add(person: str, row: dict) -> None:
        key = person.casefold()
        entry = people.setdefault(key, {"person": person, "loops": []})
        entry["loops"].append(row)

    for lp in loops:
        stopped = lp.get("stoppedAt")
        parked = (
            crew.PARKED_EVENT.search(lp.get("lastEvent") or "") if stopped else None
        )
        state = (
            f"parked ({parked['condition']})" if parked
            else "stopped" if stopped else "live"
        )  # fmt: skip
        add(lp["person"], {
            "name": crew.fleet_loop(lp["loop"], lp["person"]),
            "role": crew.role_of(lp["loop"]),
            "state": state,
            "since": stopped or lp.get("startedAt"),
            "host": lp.get("machine"),
            "work": lp.get("work"),
            "last": lp.get("lastEvent"),
            "lastAt": lp.get("lastEventAt"),
        })  # fmt: skip
    listed = {f"{lp['person']}-{lp['loop']}".casefold() for lp in loops}
    latest, fleet_wide = {}, set()
    for e in crew.fleet_named(messages):  # oldest first: the last line stands
        latest[e["name"].casefold()] = e
        if not e["machine"]:
            fleet_wide.add(e["name"].casefold())
    kept = crew.STOPPED_KEPT.total_seconds()
    for name, e in sorted(latest.items(), key=lambda item: item[1]["name"]):
        ago = at.timestamp() - e["ts"]
        if (
            name not in fleet_wide or name in listed
            or e["ts"] <= left_out.get(name, -1)
            or (e["head"] == "stopped" and ago > kept)
        ):  # fmt: skip
            continue
        parked = crew.PARKED_STATE.match(e["state"])
        person = _person_of(crew, e["name"])
        add(person, {
            "name": crew.fleet_loop(e["name"], person) if person else e["name"],
            "role": crew.role_of(e["name"]),
            "state": f"parked ({parked[1]})" if parked else e["state"],
            "since": None,
            "host": None,
            "work": None,
            "last": e["line"],
            "lastAt": _stamp_of(crew, e["ts"]),
        })  # fmt: skip
    doc = {
        "asOf": crew.stamp(at),
        "people": [people[k] for k in sorted(people)],
        "lines": [str(x) for x in crew.fleet(messages, at)],
    }
    return 0, doc


def _pairs(loops) -> dict:
    out = {}
    for pair in loops or []:
        key, sep, skill = pair.partition("=")
        if not sep or not key:
            raise fail(2, f"--loop {pair!r} is not KEY=SKILL")
        out[key] = skill
    return out


def loops_info(crew, person: str, loops) -> tuple:
    """Per policy loop: crew's fleet name, role and ceiling, and crew's
    record of it on this host (code, start, stop, reset). `unread`: the
    record files crew could not read."""
    host = crew.host_name()
    records = crew.read_records(crew.STATE)
    unread = [str(r["unreadable"]) for r in records if "unreadable" in r]
    mine: dict = {}
    for r in records:
        if (
            "unreadable" in r
            or str(r.get("person", "")).casefold() != person.casefold()
        ):
            continue
        if str(r.get("host", "")).casefold() != host.casefold():
            continue
        mine[crew.local_loop(r.get("loop") or "", person)] = r
    out = {}
    for key, skill in _pairs(loops).items():
        rec = mine.get(crew.local_loop(key, person))
        out[key] = {
            "name": crew.fleet_loop(key, person),
            "role": crew.loop_role(key, skill),
            "ceiling": crew.rotate_at(key, skill),
            "record": None if rec is None else {
                k: rec.get(k)
                for k in ("code", "started_at", "stopped_at", "reset_at", "by")
            },
        }  # fmt: skip
    return (1 if unread else 0), {"host": host, "loops": out, "unread": unread}


def launch_prompt(crew, key: str, person: str, skill: str) -> tuple:
    host = crew.host_name()
    prompt = crew.launch_prompt(key, person, host, skill, None)
    return 0, {"prompt": prompt, "host": host, "name": crew.fleet_loop(key, person)}


# end 088 T17


VERBS = {
    "check": lambda crew, a: (0, check(crew)),
    "needs": lambda crew, a: needs(crew, a.person),
    "whoami": lambda crew, a: whoami(crew),
    "lint": lambda crew, a: lint(crew, a.line),
    # 088 R2
    "rule": lambda crew, a: rule(crew, a.ask_id, a.answer, a.default, a.subject),
    # 088 T17
    "status-fleet": lambda crew, a: status_fleet(crew),
    "loops": lambda crew, a: loops_info(crew, a.person, a.loop),
    "launch-prompt": lambda crew, a: launch_prompt(crew, a.key, a.person, a.skill),
}


def parse(argv):
    ap = argparse.ArgumentParser(prog="bridge.py")
    ap.add_argument("--repo", required=True)
    sub = ap.add_subparsers(dest="verb", required=True)
    sub.add_parser("check")
    sub.add_parser("needs").add_argument("--person")
    sub.add_parser("whoami")
    sub.add_parser("lint").add_argument("line")
    # 088 R2
    r = sub.add_parser("rule")
    r.add_argument("ask_id")
    r.add_argument("--answer", default="")
    r.add_argument("--default", action="store_true")
    r.add_argument("--subject")
    # 088 T17
    sub.add_parser("status-fleet")
    lo = sub.add_parser("loops")
    lo.add_argument("--person", required=True)
    lo.add_argument("--loop", action="append", default=[], metavar="KEY=SKILL")
    lp = sub.add_parser("launch-prompt")
    lp.add_argument("key")
    lp.add_argument("--person", required=True)
    lp.add_argument("--skill", required=True)
    # end 088 T17
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse(argv)
    out = sys.stdout
    try:
        with contextlib.redirect_stdout(sys.stderr):
            crew = load(os.path.abspath(args.repo))
            check(crew)
            try:
                code, doc = VERBS[args.verb](crew, args)
            except Done:
                raise
            except Exception as exc:
                traceback.print_exc()
                raise fail(
                    2, f"bridge {args.verb}: {type(exc).__name__}: {exc}"[:300]
                ) from None
    except Done as done:
        code, doc = done.code, done.doc
    out.write(json.dumps(doc, default=str) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
