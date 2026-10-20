"""P5a Task 3: the transcript Miner (code only, no model call).

Ways it can fail, written before the code:
1. a shape keeps a path, a number or a quoted string, so the same work in
   different sessions never groups (or a secret slips into a shape);
2. a threshold is off by one: a sequence in 2 sessions, a call failing twice,
   a read-only run of 14 calls or an error class seen in one session is
   reported; the clean session yields anything;
3. a Claude turn written as one record per content block (same message id)
   is counted twice in tokens and dollars;
4. a Codex shell call (`bash -lc` wrapper, list argv) does not group with the
   same Claude Bash command;
5. mining twice makes duplicate findings (an unstable fingerprint);
6. records older than `since` are counted;
7. a `ghp_`/`sk-` token or a $HOME path reaches a finding, the report, an
   event, the state dir or a model prompt;
8. an operator's rejection of a tool call is counted as waste;
9. the Phase 2a audit's weaknesses come along: a loose loop regex (any `for`
   word), an unanchored `state`, `gh pr view --comments` taken as a poll.
"""

import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from switchboard.improve import miner
from switchboard.tools import cache_ttl
from tests.e2e.p5a_harness import ImproveWorld

SONNET = "claude-sonnet-5-5"
USAGE = {
    "input_tokens": 100,
    "cache_creation_input_tokens": 200,
    "cache_read_input_tokens": 1000,
    "output_tokens": 50,
}
TURN_TOKENS = 1300
TURN_USD = (100 * 2.0 + 200 * 2.0 * 1.25 + 1000 * 0.2) / 1e6  # sonnet-5-5
CODEX_TURN_USD = (300 * 4.0 + 1000 * 0.4) / 1e6  # an unknown model's price


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


class Claude:
    """A synthetic Claude Code transcript: one assistant turn per `turn`,
    each tool_use in its own record carrying the same message id and usage
    (as Claude Code writes them), then a user record with the results."""

    def __init__(self, sid: str, start: datetime) -> None:
        self.sid, self.at, self.events, self.n = sid, start, [], 0

    def turn(self, *calls: tuple[str, dict[str, Any], str | None]) -> "Claude":
        self.n += 1
        self.at += timedelta(seconds=30)
        mid = f"msg_{self.sid[:8]}_{self.n}"
        results = []
        for i, (name, inp, error) in enumerate(calls):
            cid = f"toolu_{self.sid[:8]}_{self.n}_{i}"
            self.events.append({
                "type": "assistant", "sessionId": self.sid, "timestamp": _iso(self.at),
                "message": {
                    "id": mid, "model": SONNET, "role": "assistant", "usage": USAGE,
                    "content": [{"type": "tool_use", "id": cid, "name": name,
                                 "input": inp}],
                },
            })  # fmt: skip
            block = {"type": "tool_result", "tool_use_id": cid,
                     "content": error if error is not None else "ok"}  # fmt: skip
            if error is not None:
                block["is_error"] = True
            results.append(block)
        self.at += timedelta(seconds=5)
        self.events.append({
            "type": "user", "sessionId": self.sid, "timestamp": _iso(self.at),
            "message": {"role": "user", "content": results},
        })  # fmt: skip
        return self

    def bash(self, cmd: str, error: str | None = None) -> "Claude":
        return self.turn(("Bash", {"command": cmd}, error))

    def read(self, path: str) -> "Claude":
        return self.turn(("Read", {"file_path": path}, None))

    def edit(self, path: str, error: str | None = None) -> "Claude":
        return self.turn(("Edit", {"file_path": path, "old_string": "a",
                                   "new_string": "b"}, error))  # fmt: skip


class Codex:
    """A synthetic Codex rollout: shell function calls, their outputs and a
    token_count event per model turn."""

    def __init__(self, sid: str, start: datetime) -> None:
        self.at, self.n = start, 0
        self.events: list[dict[str, Any]] = [
            {"timestamp": _iso(start), "type": "session_meta",
             "payload": {"id": sid, "cwd": "/w"}},
            {"timestamp": _iso(start), "type": "turn_context",
             "payload": {"model": "gpt-5-codex"}},
        ]  # fmt: skip

    def shell(self, script: str, exit_code: int = 0) -> "Codex":
        self.n += 1
        self.at += timedelta(seconds=30)
        cid = f"call_{self.n}"
        at = _iso(self.at)
        args = json.dumps({"command": ["bash", "-lc", script]})
        out = json.dumps({"output": "x", "metadata": {"exit_code": exit_code}})
        self.events += [
            {"timestamp": at, "type": "response_item", "payload": {
                "type": "function_call", "name": "shell", "arguments": args,
                "call_id": cid}},
            {"timestamp": at, "type": "event_msg", "payload": {
                "type": "token_count", "info": {"last_token_usage": {
                    "input_tokens": 1300, "cached_input_tokens": 1000,
                    "output_tokens": 50}}}},
            {"timestamp": at, "type": "response_item", "payload": {
                "type": "function_call_output", "call_id": cid, "output": out}},
        ]  # fmt: skip
        return self


def _write(w: ImproveWorld, sid: str, events: list[dict[str, Any]]) -> Path:
    path = w.write_transcript(sid, events)
    mtime = w.clock().timestamp()
    os.utime(path, (mtime, mtime))
    return path


SEQ = [
    ("cd {home}/Repos/app && git status --short",
     "cd {home}/Repos/app2 && git status --short"),
    ("uv run pytest -q tests/test_a.py -k 12",
     "uv run pytest -q tests/test_b.py -k 7"),
    ('git commit -m "first message"', "git commit -m 'another one'"),
    ("git push origin main", "git push origin main"),
]  # fmt: skip


def seed_patterns(w: ImproveWorld) -> dict[str, str]:
    """One fixture per I6 pattern type, near misses, and a clean session.
    Returns the session ids by role."""
    home = str(Path.home())
    start = w.clock() - timedelta(days=2)
    ids = {
        "seq1": "a1111111-0000-4000-8000-000000000001",
        "seq2": "a2222222-0000-4000-8000-000000000002",
        "seq3": "a3333333-0000-4000-8000-000000000003",  # Codex
        "read1": "b1111111-0000-4000-8000-000000000001",
        "read2": "b2222222-0000-4000-8000-000000000002",
        "read3": "b3333333-0000-4000-8000-000000000003",
        "retry": "c1111111-0000-4000-8000-000000000001",
        "err1": "d1111111-0000-4000-8000-000000000001",
        "err2": "d2222222-0000-4000-8000-000000000002",
        "ro": "e1111111-0000-4000-8000-000000000001",
        "clean": "f1111111-0000-4000-8000-000000000001",
    }
    # Repeated sequence: the same 4 normalized commands in 3 sessions (two
    # overlapping windows of 3, merged), paths, numbers and quoted strings
    # differing; the third session is Codex.
    for key, variant in (("seq1", 0), ("seq2", 1)):
        s = Claude(ids[key], start).bash("ls")
        for cmd in SEQ:
            s.bash(cmd[variant].format(home=home))
        _write(w, ids[key], s.events)
    cx = Codex(ids["seq3"], start)
    for cmd in SEQ:
        cx.shell(cmd[0].format(home=home))
    _write(w, ids["seq3"], cx.events)

    # The same file read first in 3 sessions (in different worktrees).
    for i, key in enumerate(("read1", "read2", "read3")):
        s = Claude(ids[key], start)
        s.read(f"{home}/Repos/app/.claude/worktrees/t{i}/AGENTS.md")
        s.edit(f"{home}/Repos/app/src/x{i}.py")
        _write(w, ids[key], s.events)

    # A retry loop: the same failing call 3 times in one session; the near
    # misses (`npm ci` failing twice; 3 failing runs that differ only in a
    # number) and a 2-session sequence stay quiet.
    s = Claude(ids["retry"], start)
    for _ in range(3):
        s.bash("uv run pytest -q tests/test_flaky.py -x",
               error="Exit code 1\nFAILED tests/test_flaky.py::test_x")  # fmt: skip
    for n in (1, 2, 3):
        s.bash(f"npx vitest --shard {n}", error="Exit code 1")
    s.bash("npm ci", error="Exit code 1\nnpm ERR!")
    s.bash("npm ci", error="Exit code 1\nnpm ERR!")
    for cmd in ("make build", "make test", "make dist"):
        s.bash(cmd)
    _write(w, ids["retry"], s.events)

    # Failed calls by error class: 4 Edit misses over 2 sessions (reported;
    # the 3 in one session are on different files, so not a retry loop),
    # 3 operator rejections over 2 sessions (not waste, not reported).
    reject = "The user doesn't want to proceed with this tool use."
    s = Claude(ids["err1"], start)
    for f in ("src/a.py", "src/b.py", "src/b2.py"):
        s.edit(f, error="String to replace not found in file.")
    s.bash("rm -rf build", error=reject).bash("git push --force", error=reject)
    _write(w, ids["err1"], s.events)
    s = Claude(ids["err2"], start)
    s.edit("src/c.py", error="<tool_use_error>String to replace not found in file.")
    s.bash("rm -rf dist", error=reject)
    _write(w, ids["err2"], s.events)

    # Deterministic work done by a model: 16 read-only calls, no edit; one of
    # its turns runs two tools (two records, one message id, counted once).
    s = Claude(ids["ro"], start)
    s.turn(("Read", {"file_path": "src/one.py"}, None),
           ("Grep", {"pattern": "def x"}, None))  # fmt: skip
    for i in range(7):
        s.read(f"src/m{i}.py").bash(f"git log --oneline -n {i + 3}")
    _write(w, ids["ro"], s.events)

    # Clean: varied work with edits; a 14-call read-only run (one short);
    # the make sequence's second session; an old retry loop before `since`.
    old = Claude(ids["clean"], w.clock() - timedelta(days=40))
    for _ in range(3):
        old.bash("make lint", error="Exit code 2")
    s = Claude(ids["clean"], start)
    for i in range(7):
        s.read(f"docs/d{i}.md").bash("git diff --stat")
    s.edit("docs/d0.md")
    for cmd in ("make build", "make test", "make dist"):
        s.bash(cmd)
    s.bash("gh pr view 12 --comments").bash("for f in a b; do echo $f; done")
    s.edit("docs/d1.md")
    _write(w, ids["clean"], old.events + s.events)
    return ids


def _pattern_json(p: miner.Pattern) -> dict[str, Any]:
    return {
        "type": p.type, "shape": p.shape, "sessions": p.sessions,
        "session_ids": p.session_ids, "occurrences": p.occurrences,
        "tokens": p.tokens, "usd": round(p.usd, 6),
    }  # fmt: skip


def test_miner_finds_patterns(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        ids = seed_patterns(w)
        since = w.clock() - timedelta(days=w.config.settings.improve.transcript_days)
        report = miner.mine([w.transcripts_dir], since=since, prices=cache_ttl.price)
        by_type: dict[str, list[miner.Pattern]] = {}
        for p in report.patterns:
            by_type.setdefault(p.type, []).append(p)
        assert report.sessions == len(ids)
        assert sorted(by_type) == sorted(miner.PATTERN_TYPES)
        w.record("1 one pattern per fixture, nothing from the clean session",
                 sessions=report.sessions,
                 patterns=[_pattern_json(p) for p in report.patterns])  # fmt: skip

        [seq] = by_type["repeated_sequence"]
        assert seq.shape == (
            "cd <path> && git status --short → uv run pytest -q <path> -k <n>"
            " → git commit -m <str> → git push origin main"
        )
        assert seq.session_ids == ["a1111111", "a2222222", "a3333333"]
        assert seq.occurrences == 3 and seq.tokens == 12 * TURN_TOKENS
        assert seq.usd == pytest.approx(8 * TURN_USD + 4 * CODEX_TURN_USD)
        [first] = by_type["first_read"]
        assert first.shape == "~/Repos/app/.claude/worktrees/<worktree>/AGENTS.md"
        assert first.sessions == 3 and first.usd == pytest.approx(3 * TURN_USD)
        [retry] = by_type["retry_loop"]
        assert retry.shape == "Bash: uv run pytest -q <path> -x"
        assert (retry.sessions, retry.occurrences) == (1, 3)
        [err] = by_type["error_class"]
        assert err.shape == "Edit: edit_no_match"
        assert (err.sessions, err.occurrences) == (2, 4)
        [ro] = by_type["readonly_run"]
        assert ro.session_ids == ["e1111111"] and ro.occurrences == 16
        # 15 turns: the two-tool turn is one message id.
        assert ro.tokens == 15 * TURN_TOKENS
        assert ro.usd == pytest.approx(15 * TURN_USD)
        shapes = " ".join(p.shape for p in report.patterns)
        assert "make" not in shapes and "npm" not in shapes
        assert "rejected" not in shapes and "gh pr" not in shapes
        assert "vitest" not in shapes
        w.record("2 shapes are normalized; near misses and old records stay out")

        reads = ["ls -la src", "git log --oneline -n 5", "git branch -a",
                 "git remote -v", "sed -n 1,20p a.py", "grep -rn x src 2>&1",
                 "cat a.py 2>/dev/null", "find . -name '*.py'"]  # fmt: skip
        writes = ["ls > out.txt", "git log >> log.txt", "git branch -D old",
                  "git remote add up url", "cat <<'EOF' > f.py\nx = 1\nEOF",
                  "find . -name '*.pyc' -delete", "find . -exec rm {} +",
                  "sort -o out.txt in.txt", "sed -i s/a/b/ f.py",
                  "echo x | tee f"]  # fmt: skip
        verdicts = {c: miner.is_read_only_command(c) for c in reads + writes}
        assert verdicts == {c: c in reads for c in reads + writes}
        w.record("5 redirects and writing arguments are not read-only",
                 verdicts=verdicts)  # fmt: skip

        created = miner.store_findings(w.core, report, now=w.clock())
        again = miner.store_findings(w.core, report, now=w.clock())
        rows = w.findings()
        assert (created, again, len(rows)) == (5, 0, 5)
        for row in rows:
            ev = json.loads(row["evidence_json"])
            # Pair Task 4 (noise fix 2): a read-only run is keyed by its type
            key = ev["pattern"] + ("" if ev["pattern"] in miner.KEY_BY_TYPE
                                   else ev["shape"])  # fmt: skip
            fp = hashlib.sha1(key.encode()).hexdigest()
            assert row["fingerprint"] == fp
            assert (row["source"], row["kind"], row["state"]) == (
                "miner", "idea", "new")  # fmt: skip
            assert len(row["summary"]) <= 200
        w.record("3 stored once as miner ideas", created=created, again=again,
                 findings=[{k: r[k] for k in ("source", "kind", "state", "title",
                            "summary", "evidence_json", "est_usd_saved")}
                           for r in rows])  # fmt: skip

        path = miner.write_report(w.config.settings.db_path.parent, report,
                                  now=w.clock())  # fmt: skip
        assert path == w.state / "improve" / f"miner-{w.clock().date()}.md"
        text = path.read_text()
        assert "| repeated_sequence |" in text and "a1111111" in text
        w.record("4 weekly report", name=path.name, report=text.splitlines())
    finally:
        w.stop()
    w.write_artifact("p5a_miner_patterns")


CANARY = "ghp_" + "Zq9" * 12  # 36 characters after the prefix
SK = "sk-ant-api03-" + "Xy7" * 10
KEY = "a1B2" * 10  # an unknown 40-character key
LETTERS = "abcdefABCDEF" * 3  # an all-letter 36-character key
HEXKEY = "deadbeef" * 4  # all-letter hex, 32 characters
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl"
PROBES = [CANARY, SK, KEY, LETTERS, HEXKEY, JWT, "hunter2", "pw-hunter3",
          "password123", "S3cr3t", "abc123tok", "bearerval99", "basicval88",
          "ops.person@example.com", "deploy@build-host", "otheruser",
          "someone", "id_ed25519", ".env.local", "server.pem"]  # fmt: skip
PROBE_CMD = (
    "GH_TOKEN={canary} gh api repos/octo/app/pulls --header 'x: {canary}'"
    " -F key={sk} --api-key={key} --token=hunter2 --password pw-hunter3"
    " -p password123 -pS3cr3t --with-token abc123tok {letters} {hexkey}"
    " {jwt} Bearer bearerval99 Basic basicval88 ops.person@example.com"
    " deploy@build-host /Users/otheruser/x /home/someone/y > {home}/out.txt"
)


def test_miner_redacts_and_never_sends_raw(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    home = str(Path.home())
    assert home.startswith(str(tmp_path))  # the world's HOME, never the real one
    try:
        start = w.clock() - timedelta(days=1)
        for i in range(3):
            sid = f"9{i}aaaaaa-0000-4000-8000-00000000000{i}"
            s = Claude(sid, start)
            s.read(f"{home}/private/{CANARY}/plan.md")
            s.read("/Users/otheruser/notes/plan.md")
            s.read(f"{home}/.ssh/id_ed25519").read(f"{home}/app/.env.local")
            s.bash(f"cat {home}/certs/server.pem")
            cmd = PROBE_CMD.format(canary=CANARY, sk=SK, key=KEY, letters=LETTERS,
                                   hexkey=HEXKEY, jwt=JWT, home=home)  # fmt: skip
            for _ in range(3):
                s.bash(cmd, error=f"Exit code 1\nbad credentials {CANARY} in {home}")
            _write(w, sid, s.events)
        run = w.call(miner.run_miner, w.core, w.config.settings, [w.transcripts_dir],
                     now=w.clock())  # fmt: skip
        types = sorted({p.type for p in run.report.patterns})
        assert types == [
            "error_class", "first_read", "repeated_sequence", "retry_loop"]  # fmt: skip
        firsts = sorted(p.shape for p in run.report.patterns if p.type == "first_read")
        assert firsts == ["<home>/notes/plan.md", "~/private/<secret>/plan.md"]
        retry = next(p for p in run.report.patterns if p.type == "retry_loop")
        assert retry.shape == (
            "Bash: GH_TOKEN=<str> gh api <path> --header <str> -F key=<str>"
            " --api-key=<str> --token=<str> --password <secret> -p <secret>"
            " -p<secret> --with-token <secret> <secret> <secret> <secret>"
            " <secret> <secret> <email> <email> <path> <path> > <path>"
        )

        texts = {
            "findings": json.dumps(w.findings()),
            "report": run.path.read_text(),
            "events": json.dumps([dict(r) for r in w.core.conn.execute(
                "SELECT * FROM events WHERE subject_type = 'improve'")]),
            "model_calls": json.dumps(w.model_calls),
        }  # fmt: skip
        assert texts["events"] != "[]" and texts["findings"] != "[]"
        probes = [*PROBES, "ghp_", "sk-ant", "eyJ", home]
        leaks = {k: [s for s in probes if s in v] for k, v in texts.items()}
        assert leaks == {k: [] for k in texts}
        for f in w.state.rglob("*"):
            if f.is_file():
                data = f.read_bytes()
                assert not [k for k in PROBES if k.encode() in data], f
        w.record("1 no token or $HOME path anywhere", leaks=leaks,
                 shapes=sorted(p.shape for p in run.report.patterns),
                 created=run.created, model_calls=len(w.model_calls))  # fmt: skip
    finally:
        w.stop()
    w.write_artifact("p5a_miner_redaction")


def test_miner_keys_subagent_sessions_on_full_id(tmp_path, monkeypatch):
    """Subagent stems (`agent-a1…`) share their first 8 characters: sessions
    are counted by full id and shown by the 8 characters after `agent-`."""
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        start = w.clock() - timedelta(days=1)
        for tail in ("aaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbb", "ccccccccccccccc"):
            sid = f"agent-a1{tail}"
            s = Claude(sid, start).read("docs/guide.md").edit("src/x.py")
            path = w.write_transcript(sid, s.events, project="proj/parent/subagents")
            os.utime(path, (w.clock().timestamp(),) * 2)
        since = w.clock() - timedelta(days=14)
        report = miner.mine([w.transcripts_dir], since=since, prices=cache_ttl.price)
        [p] = report.patterns
        assert (p.type, p.sessions) == ("first_read", 3)
        assert p.session_ids == ["a1aaaaaa", "a1bbbbbb", "a1cccccc"]
        w.record("1 three subagent sessions, three ids", pattern=_pattern_json(p))
    finally:
        w.stop()
    w.write_artifact("p5a_miner_subagents")
