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
- (`rule` is 088 R2: it goes in VERBS below.)

The answer is one JSON object on stdout. Exit codes: 0 done; 1 partial
(`needs` with `unread`) or refused (`lint`, `whoami`); 2 nothing done, with
`reason`; 4 protocol changed, with `missing` and `reason`."""

import argparse
import contextlib
import inspect
import json
import os
import sys
import traceback
import urllib.request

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
}
# Names the bridge reads or catches, with what they must be.
VALUES = {
    "HANDLES": dict,
    "LinearError": type,
    "SlackError": type,
    "daily.NoRedirect": type,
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


VERBS = {
    "check": lambda crew, a: (0, check(crew)),
    "needs": lambda crew, a: needs(crew, a.person),
    "whoami": lambda crew, a: whoami(crew),
    "lint": lambda crew, a: lint(crew, a.line),
    # 088 R2: "rule": re-read the ask, write the Linear comment, post it.
}


def parse(argv):
    ap = argparse.ArgumentParser(prog="bridge.py")
    ap.add_argument("--repo", required=True)
    sub = ap.add_subparsers(dest="verb", required=True)
    sub.add_parser("check")
    sub.add_parser("needs").add_argument("--person")
    sub.add_parser("whoami")
    sub.add_parser("lint").add_argument("line")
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
