"""088 R2: the bridge's `rule` verb against the real crew.py of
`origin/staging`, offline. crew.py and its sibling modules are read with
`git show` from the platform checkout (nothing there is checked out or
changed) into a temp checkout; skipped when the checkout is absent.
Only crew's two transports are faked: `linear` (Linear GraphQL) and `slack`
(Slack Web API). Everything else (the grammar, open_asks, lint_line, the
post key and its claim, claimed_comment's claim) is crew's own code.

Ways it can fail, written first (Review Focus 1 and 2 of the 088 plan):
1. a long or multi-line answer is refused, or cut in the Linear comment:
   it must be whole (one line) in the comment and cut only on the Slack
   line, at crew's APPLY_DEFAULT_MAX, and the line must pass crew's lint;
2. crew does not read the comment as closing the T2 ask (the actor paren is
   not a person's, or the subject does not pair);
3. a rerun (a crash after the comment, a double click) writes a second
   comment, or posts the line twice; a rerun after a crash between the
   comment and the post must post the line once;
4. `--default` writes `(engine, default)`, `default applied`, or a name
   from config: a person applying a default is `(Name, in writing)`, the
   name from Slack's auth.test through crew's HANDLES;
5. `--default` on a T2 ask writes anything.
"""

import contextlib
import importlib.util
import io
import json
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

from switchboard.core.crew_platform import BRIDGE

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
PLATFORM = Path(
    os.environ.get("SWITCHBOARD_LIVE_PLATFORM")
    or HOME / "Repos/jo-solutions/platform-088"
)
MUSTAFA = "U08B3KPPN4F"  # crew's HANDLES
T2_ASK = (
    "? Mustafa · NEW-1 Q3: Which column holds the rate? · T2 · no default, "
    "by 11-17 17:00 ET (Michael scout)"
)
T1_ASK = (
    "? Mustafa · NEW-1 Q4: Name the table? · default snake_case, "
    "by 11-16 17:00 ET · T1 (Michael scout)"
)


def _git(*args: str) -> bytes | None:
    got = subprocess.run(
        ["git", "-C", str(PLATFORM), *args], capture_output=True, check=False
    )
    return got.stdout if got.returncode == 0 else None


@pytest.fixture(scope="module")
def sources() -> dict[str, bytes]:
    """scripts/crew/*.py of origin/staging (crew loads siblings at import)."""
    if not (PLATFORM / ".git").exists():
        pytest.skip(f"{PLATFORM} is absent")
    names = _git("ls-tree", "--name-only", "origin/staging", "scripts/crew/") or b""
    out = {}
    for path in names.decode().split():
        if path.endswith(".py") and not path.rsplit("/", 1)[-1].startswith("test_"):
            out[path.rsplit("/", 1)[-1]] = _git("show", f"origin/staging:{path}")
    if not out.get("crew.py") or not all(out.values()):
        pytest.skip("origin/staging scripts/crew is unreadable")
    return out


class World:
    """A Linear issue and a Slack thread, as crew's transports see them."""

    def __init__(self, crew, comments):
        self.crew = crew
        self.comments = comments
        self.created: list[dict] = []
        self.posted: list[str] = []
        self.ids: set[str] = set()

    def linear(self, query, variables, key, opener=None):
        c = self.crew
        if "comment(id: $id) { id issue" in query:
            issue = {"id": "i-1", "identifier": "NEW-1"}
            return {"comment": {"id": variables["id"], "issue": issue}}
        if query is c.READDRESS_COMMENTS:
            nodes = [
                {"id": n["id"], "createdAt": n["createdAt"], "body": n["body"],
                 "user": {"name": n["author"]}}
                for n in self.comments
            ]  # fmt: skip
            return {"issue": {"id": "i-1", "identifier": "NEW-1", "comments": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": nodes}}}  # fmt: skip
        if query is c.APPLY_ISSUE:
            return {"issue": {"id": "i-1", "state": {"type": "started"},
                              "attachments": {"pageInfo": {"hasNextPage": False},
                                              "nodes": []}}}  # fmt: skip
        if query is c.COMMENT_ISSUE:
            return {"issue": {"id": "i-1", "identifier": "NEW-1"}}
        if query is c.COMMENT_CREATE:
            data = variables["input"]
            if data["id"] in self.ids:  # Linear refuses a second comment id
                raise c.LinearError("Linear: id already exists", True)
            self.ids.add(data["id"])
            self.created.append(data)
            self.comments.append({
                "id": data["id"], "createdAt": "2026-11-17T16:00:00.000Z",
                "body": data["body"], "author": "Mustafa Mahmutovic",
            })  # fmt: skip
            made = {"id": data["id"], "url": "u"}
            return {"commentCreate": {"success": True, "comment": made}}
        if query is c.COMMENT_READ:
            ok = variables["id"] in self.ids
            return {"comment": {"id": variables["id"], "url": "u"} if ok else None}
        raise AssertionError(f"unexpected Linear query: {query[:60]}")

    def slack(self, opener, method, token, body=None, params=None):
        if method == "auth.test":
            return {"ok": True, "user_id": MUSTAFA}
        assert method == "chat.postMessage"
        self.posted.append(body["text"])
        return {"ok": True, "ts": f"1793.{len(self.posted)}"}


@pytest.fixture
def real(tmp_path, monkeypatch, sources):
    repo = tmp_path / "platform"
    crew_dir = repo / "scripts" / "crew"
    crew_dir.mkdir(parents=True)
    for name, data in sources.items():
        (crew_dir / name).write_bytes(data)
    state = tmp_path / "state" / "crew"
    monkeypatch.setenv("CREW_STATE_DIR", str(state))
    monkeypatch.setenv("LINEAR_API_KEY", "lin-test")
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-test")
    spec = importlib.util.spec_from_file_location("crew", crew_dir / "crew.py")
    crew = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "crew", crew)
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(crew)
    monkeypatch.setattr(sys, "path", list(sys.path))  # the bridge inserts one
    spec = importlib.util.spec_from_file_location("sb_crew_bridge", BRIDGE)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)

    def make(*bodies):
        comments = [
            {"id": f"c-{n}", "createdAt": f"2026-11-17T1{n}:00:00.000Z",
             "body": b, "author": "Michael"}
            for n, b in enumerate(bodies, 1)
        ]  # fmt: skip
        world = World(crew, comments)
        monkeypatch.setattr(crew, "linear", world.linear)
        monkeypatch.setattr(crew, "slack", world.slack)
        return world

    def run(*args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = bridge.main(["--repo", str(repo), "rule", *args])
        return code, json.loads(out.getvalue())

    return crew, make, run


def still_open(crew, world):
    entries = crew.parse_issue_rulings(world.comments)
    return [a["subject"] for a in crew.open_asks("NEW-1", entries)]


# 1, 2
def test_rule_long_answer_cut_in_line_whole_in_comment(real):
    crew, make, run = real
    world = make(T2_ASK)
    answer = "Keep the rate in `rate_bps`.\n\n" + "Because the ledger reads it. " * 12
    code, out = run("c-1", "--answer", answer)
    assert code == 0, out
    flat = " ".join(answer.split())
    assert len(flat) > crew.APPLY_DEFAULT_MAX
    (made,) = world.created
    ruling = f"ruled NEW-1 Q3: {flat} (Mustafa, in writing)"
    first, key = made["body"].splitlines()
    assert first == ruling
    sha = crew.ask_key("NEW-1", "Which column holds the rate?").rsplit(":", 1)[1]
    assert key == f"Key rule:NEW-1:{sha}"
    assert out == {
        "linear": "ok", "slack": "posted", "ruling": ruling,
        "line": f"ruled <@{MUSTAFA}> NEW-1 Q3: "
        f"{flat[: crew.APPLY_DEFAULT_MAX]} (Mustafa, in writing)",
        "reason": None,
    }  # fmt: skip
    assert world.posted == [out["line"]]
    assert crew.lint_line(out["line"]) is None
    assert still_open(crew, world) == []  # crew reads the T2 ask as closed


# 3
def test_rule_twice_writes_one_comment(real):
    _crew, make, run = real
    world = make(T2_ASK)
    first = run("c-1", "--answer", "rate_bps")
    second = run("c-1", "--answer", "rate_bps")
    assert first[0] == 0 and first[1]["linear"] == "ok"
    assert second == (0, {**first[1], "linear": "skipped", "slack": "duplicate"})
    assert len(world.created) == 1 and len(world.posted) == 1


def test_crash_after_comment_posts_line_once(real, tmp_path):
    _crew, make, run = real
    world = make(T2_ASK)
    code, first = run("c-1", "--answer", "rate_bps")
    assert code == 0
    # the run died before its post: the line's claim was never made
    for claim in (tmp_path / "state" / "crew" / "posted").iterdir():
        claim.unlink()
    world.posted.clear()
    code, again = run("c-1", "--answer", "a different click")
    assert code == 0
    assert (again["linear"], again["slack"]) == ("skipped", "posted")
    assert again["line"] == first["line"]  # built from the comment on Linear
    assert world.posted == [first["line"]] and len(world.created) == 1
    assert run("c-1", "--answer", "x")[1]["slack"] == "duplicate"


# 4
def test_default_is_a_person_in_writing(real):
    crew, make, run = real
    world = make(T1_ASK)
    code, out = run("c-1", "--default")
    assert code == 0, out
    assert out["ruling"] == "ruled NEW-1 Q4: snake_case (Mustafa, in writing)"
    (entry,) = [
        e for e in crew.parse_issue_rulings(world.comments) if e["kind"] == "ruled"
    ]
    assert entry["defaultApplied"] is False
    assert crew._person_ruled(entry)
    assert still_open(crew, world) == []


# 5
def test_default_on_t2_refused_nothing_written(real):
    _crew, make, run = real
    world = make(T2_ASK)
    code, out = run("c-1", "--default")
    assert code == 1
    assert out["reason"] == "A T2 ask has no default"
    assert world.created == [] and world.posted == []


def test_not_owner_refused(real):
    _crew, make, run = real
    world = make(T2_ASK.replace("? Mustafa", "? Willy"))
    code, out = run("c-1", "--answer", "yes")
    assert code == 1
    assert out["reason"].startswith("Mustafa is not an owner or a backup of NEW-1 Q3")
    assert world.created == []
