"""The M4b end-to-end harness (Task 15; Tasks 17-20 append helpers at the end).

`StackWorld` is M4's `World` (tests/e2e/m4_harness.py, not edited) with a
stack of pull requests on its bare "GitHub" remote:

- the remote: `StackRemote` commits each PR's files on its branch (from its
  base branch) in the world's `src` clone with M4's fixed author and the
  injected clock's date (so SHAs are stable), pushes the branches to the
  bare remote and writes `refs/pull/<n>/head` with `update-ref`, as GitHub
  keeps them. `push_to(..., lag=True)` moves the branch but not the pull
  ref (GitHub lagging: Task 5's `RefLag`). Every write the test makes is
  remembered (`expected_refs`), so `remote_refs_unchanged` proves that
  Switchboard itself wrote nothing;
- `gh`: M4's fake gh with `read_only: true` (anything but `pr view|list`,
  `api user` and `auth status|git-credential` is refused and recorded in
  `forbidden`); its `prs` rows are the stack, whose `headRefOid` the fake
  reads live from `refs/pull/<n>/head` on the bare remote;
- the daemon's clone has no `origin` (M4's World), so its fetch reaches the
  remote only through `https://github.com/` + Switchboard's own insteadOf;
- the reviewers: `StackAgents` (M4's `Agents`) writes
  `.switchboard/out/<step_id>/verdict.json` (Task 6's `stack_verdict/1`) in
  the step's checkout, echoing the step's binding; `@HEAD_12@`,
  `@BASE_12@` (its diff base), `@TOP@`, `@COMBINED_BASE@` and
  `@COMMIT_12_1@` (#12's first commit, oldest first) are resolved from the
  snapshot rows, so a test never spells a SHA.

Drift from the plan (Task 15): the stack-review HTTP API (Task 12) is not on
this branch, so requests go through Task 11's intake functions on the
daemon's loop (`create`, `refused`, `start_review`, `rerun`) and reads
through Task 9's records (`stack_view`) and Task 8's export (`export`);
`gh_call_shapes` is named so as not to shadow `m4_harness.gh_calls`; the
default world has no agent config (`GATED_STACK` adds `.claude/settings.json`
to #13, so the `stack_gate` is asked).

Determinism: every id (`sr_`, `ss_`, `sf_`, `t_`, `wf_`, `st_`, ...), SHA and
digest in an artifact is aliased in order of first appearance (M4's
`Aliases`); times are never written; gh calls are recorded as their sorted
distinct shapes ("pr view"), not counts.

Failure modes this harness exists to expose: a stack request that writes
rows on refusal; a reviewer started in the wrong checkout or at the wrong
SHA; a finding bound to the wrong PR, commit or snapshot; a stale head
reported as current; any write to GitHub (forbidden gh calls, moved remote
refs).

Later tasks append helpers at the END of this file only, each in its own
fenced block (`# M4b Task <n>` ... `# end M4b Task <n>`).
"""

import dataclasses
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import yaml

from switchboard.core.models import Run
from switchboard.workflow import records
from switchboard.workflow.stack import export as stack_export
from switchboard.workflow.stack import intake as stack_intake
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack.types import StackRefused
from tests.e2e.m4_harness import SLUG, Agents, World, commit_files, git

STACK_ACCOUNTS = ("claude-a", "codex-a")

QUEUE_A = '''class Queue:
    """A FIFO of task ids."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def push(self, task_id: str) -> None:
        self.items.append(task_id)
'''
LOCK_B = '''import threading

_LOCK = threading.Lock()


def with_lock(fn):
    """Run fn while holding the queue lock."""
    with _LOCK:
        return fn()
'''
QUEUE_B = '''from core.lock import with_lock


class Queue:
    """A FIFO of task ids, safe across threads."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def push(self, task_id: str) -> None:
        with_lock(lambda: self.items.append(task_id))
'''
ROUTES_C = '''from core.lock import with_lock
from core.queue import Queue

QUEUE = Queue()


def post_queue(task_id: str) -> int:
    """POST /queue: 202 once the task is queued."""
    with_lock(lambda: None)
    QUEUE.push(task_id)
    return 202
'''
TEST_C = """from api.routes import QUEUE, post_queue


def test_post_queue():
    assert post_queue("t1") == 202
    assert QUEUE.items[-1] == "t1"
"""
AGENT_CONFIG = '{"hooks": {"PreToolUse": [{"command": "echo hi"}]}}\n'

DEFAULT_STACK: tuple[dict[str, Any], ...] = (
    {"number": 11, "branch": "stack-a", "base": "main", "title": "Add the queue",
     "author": "alice", "files": {"core/queue.py": QUEUE_A}, "message": "a: add queue"},
    {"number": 12, "branch": "stack-b", "base": "stack-a",
     "title": "Add the queue lock", "author": "bob",
     "files": {"core/lock.py": LOCK_B, "core/queue.py": QUEUE_B},
     "message": "b: add lock"},
    {"number": 13, "branch": "stack-c", "base": "stack-b",
     "title": "Expose the lock in the API", "author": "alice",
     "files": {"api/routes.py": ROUTES_C, "tests/test_routes.py": TEST_C},
     "message": "c: expose lock"},
)  # fmt: skip


def with_files(stack: tuple[dict, ...], number: int, files: dict[str, str]) -> tuple:
    """`stack` with `files` added to PR `number`'s commit."""
    return tuple(
        {**s, "files": {**s["files"], **files}} if s["number"] == number else s
        for s in stack
    )


# The default stack whose top PR adds agent configuration: the review asks
# the `stack_gate` first (M4b spec §5.2).
GATED_STACK = with_files(DEFAULT_STACK, 13, {".claude/settings.json": AGENT_CONFIG})


def _row(spec: dict[str, Any]) -> dict[str, Any]:
    """The fake gh's `prs` row of one PR (headRefOid is read live)."""
    n = spec["number"]
    row: dict[str, Any] = {
        "number": n,
        "url": f"https://github.com/{SLUG}/pull/{n}",
        "repo": SLUG,
        "state": spec.get("state", "OPEN"),
        "isDraft": False,
        "author": {"login": spec["author"]},
        "head": spec["branch"],
        "base": spec["base"],
        "title": spec["title"],
        "body": spec.get("body", f"{spec['title']}."),
    }
    if spec.get("fork"):
        row["headRepositoryOwner"] = {"login": "forker"}
        row["isCrossRepository"] = True
    return row


class StackRemote:
    """The bare "GitHub" remote's stack, and the fake gh's view of it."""

    def __init__(self, world: "StackWorld") -> None:
        self.w = world
        self.specs: dict[int, dict[str, Any]] = {}
        self.expected_refs: dict[str, str] = {}

    # --- git ------------------------------------------------------------------

    def _src(self, *args: str) -> str:
        return git(*args, cwd=self.w.src, clock=self.w.clock)

    def _bare(self, *args: str, check: bool = True) -> str:
        return git("--git-dir", str(self.w.bare), *args, cwd=self.w.tmp, check=check)

    def _push(self, *refspecs: str) -> None:
        self._src("push", "-q", "--force", str(self.w.bare), *refspecs)

    def _set_pull(self, number: int, sha: str) -> None:
        self._bare("update-ref", f"refs/pull/{number}/head", sha)

    def _settled(self) -> None:
        """The test's own write is done: back on main, refs remembered."""
        self._src("checkout", "-q", "main")
        self.expected_refs = self.refs()

    def _save_rows(self) -> None:
        rows = [_row(s) for s in sorted(self.specs.values(), key=lambda s: s["number"])]
        self.w.set_gh(prs=rows)

    # --- building ---------------------------------------------------------------

    def build(self, specs: tuple[dict[str, Any], ...] = DEFAULT_STACK) -> None:
        """Commit each PR's files on its branch (from its base branch, which
        must be `main` or an earlier spec's branch), push the branches, write
        `refs/pull/<n>/head`, and register each PR with the fake gh."""
        for spec in specs:
            self._src("checkout", "-q", "-B", spec["branch"], spec["base"])
            commit_files(self.w.src, spec["files"], spec["message"], self.w.clock)
            self.specs[spec["number"]] = dict(spec)
        branches = [s["branch"] for s in specs]
        self._push(*(f"refs/heads/{b}:refs/heads/{b}" for b in branches))
        for spec in specs:
            self._set_pull(spec["number"], self.sha(spec["number"]))
        self._save_rows()
        self._settled()

    def push_to(
        self, number: int, files: dict[str, str], message: str, *, lag: bool = False
    ) -> str:
        """A new commit on PR `number`'s branch, pushed; its pull ref moves
        too unless `lag` (GitHub has not caught up). Returns the new tip."""
        branch = self.specs[number]["branch"]
        self._src("checkout", "-q", branch)
        sha = commit_files(self.w.src, files, message, self.w.clock)
        self._push(f"refs/heads/{branch}:refs/heads/{branch}")
        if not lag:
            self._set_pull(number, sha)
        self._settled()
        return sha

    def amend(self, number: int, files: dict[str, str]) -> str:
        """Rewrite PR `number`'s head commit (new SHA) without restacking the
        PRs above it; branch and pull ref move. Returns the new tip."""
        branch = self.specs[number]["branch"]
        self._src("checkout", "-q", branch)
        for name, text in files.items():
            path = self.w.src / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self._src("add", "-A", "--", *files)
        self._src("commit", "-q", "--amend", "--no-edit")
        sha = self._src("rev-parse", "HEAD")
        self._push(f"refs/heads/{branch}:refs/heads/{branch}")
        self._set_pull(number, sha)
        self._settled()
        return sha

    def commit_on_main(self, files: dict[str, str], message: str = "main moved") -> str:
        """main moves on (after the stack branched); pushed."""
        self._src("checkout", "-q", "main")
        sha = commit_files(self.w.src, files, message, self.w.clock)
        self._push("refs/heads/main:refs/heads/main")
        self._settled()
        return sha

    def set_state(self, number: int, state: str) -> None:
        """GitHub's state of the PR: OPEN, CLOSED or MERGED."""
        self.specs[number]["state"] = state
        self._save_rows()

    def set_base(self, number: int, base: str) -> None:
        """The PR retargeted on GitHub (its commits unchanged)."""
        self.specs[number]["base"] = base
        self._save_rows()

    def add_fork_pr(
        self,
        number: int,
        base: str,
        files: dict[str, str],
        *,
        title: str = "A fork's change",
        author: str = "forker",
        message: str = "fork: change",
    ) -> str:
        """A PR from a fork (`isCrossRepository: true`) on top of `base`:
        only `refs/pull/<n>/head` exists in the base repo. Returns its head."""
        self._src("checkout", "-q", "--detach", base)
        sha = commit_files(self.w.src, files, message, self.w.clock)
        self._push(f"{sha}:refs/pull/{number}/head")
        self.specs[number] = {
            "number": number, "branch": f"fork-{number}", "base": base,
            "title": title, "author": author, "files": files, "fork": True,
        }  # fmt: skip
        self._save_rows()
        self._settled()
        return sha

    # --- reading -----------------------------------------------------------------

    def url(self, number: int) -> str:
        return f"https://github.com/{SLUG}/pull/{number}"

    def refs(self) -> dict[str, str]:
        """Every ref of the bare remote: {name: sha}."""
        out = self._bare("for-each-ref", "--format=%(refname) %(objectname)")
        return dict(line.split(" ", 1) for line in out.splitlines() if line)

    def sha(self, number: int) -> str:
        """PR `number`'s head: its branch tip (a fork PR: its pull ref)."""
        spec = self.specs[number]
        ref = (
            f"refs/pull/{number}/head"
            if spec.get("fork")
            else f"refs/heads/{spec['branch']}"
        )
        return self._bare("rev-parse", "--verify", ref)

    def pull_sha(self, number: int) -> str:
        return self._bare("rev-parse", "--verify", f"refs/pull/{number}/head")

    def commits(self, number: int) -> list[str]:
        """PR `number`'s own commits (base branch..head), oldest first."""
        base = self.specs[number]["base"]
        rng = f"refs/heads/{base}..{self.sha(number)}"
        return self._bare("rev-list", "--reverse", rng).splitlines()

    def fork_point(self, branch: str) -> str:
        """Where `branch` left its base branch (their merge-base)."""
        spec = next(s for s in self.specs.values() if s["branch"] == branch)
        base = f"refs/heads/{spec['base']}"
        return self._bare("merge-base", base, f"refs/heads/{branch}")

    def gh_view(self, number: int) -> dict[str, Any]:
        """The fake gh's `pr view` of PR `number` (a recorded read)."""
        fields = "number,state,headRefOid,headRefName,baseRefName,isCrossRepository"
        proc = subprocess.run(
            ["gh", "pr", "view", str(number), f"--repo={SLUG}", f"--json={fields}"],
            capture_output=True, text=True, check=False,
            env={**os.environ, "GH_CONFIG_DIR": str(self.w.gh_dir)},
        )  # fmt: skip
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)


class StackWorld(World):
    """M4's World with the fake gh read-only and a `StackRemote` built."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        stack: tuple[dict[str, Any], ...] = DEFAULT_STACK,
        accounts: tuple[str, ...] = STACK_ACCOUNTS,
        stack_review: dict | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, accounts=accounts, **kw)
        if stack_review:
            path = self.cfg / "switchboard.yaml"
            data = yaml.safe_load(path.read_text())
            data["stack_review"] = {**data.get("stack_review", {}), **stack_review}
            path.write_text(yaml.safe_dump(data))
        self.set_gh(read_only=True)
        self.remote = StackRemote(self)
        self.remote.build(stack)
        self.current_review: str | None = None

    # --- requests (Task 11's intake on the daemon's loop) ---------------------

    def _items(self, numbers: Any, raw: Any) -> list[str]:
        return list(raw) if raw is not None else [self.remote.url(n) for n in numbers]

    def create(
        self,
        numbers: Any = (11, 12, 13),
        *,
        start: bool = True,
        raw: list[str] | None = None,
        personas: stack_intake.StackPersonas = stack_intake.DEFAULT_PERSONAS,
        message_id: str | None = None,
        via: str = "api",
    ) -> stack_intake.StackCreated:
        """A stack review of PRs `numbers` (or `raw` strings), as the
        dashboard asks for one; becomes the world's current review. Raises
        the `StackRefused`; see `refused`."""
        got = self.call(
            stack_intake.create_stack_review,
            self.engine,
            self._items(numbers, raw),
            personas=personas,
            by="operator",
            via=via,
            start=start,
            message_id=message_id,
        )
        self._adopt(got)
        return got

    def _adopt(self, got: stack_intake.StackCreated) -> None:
        self.current_review, self.wf_id = got.review_id, got.workflow_id
        self.settle()

    def refused(self, numbers: Any = (11, 12, 13), **kw: Any) -> dict[str, Any]:
        """`create`, which must be refused: the refusal's detail, with the
        row counts unchanged."""
        before = self.row_counts()
        try:
            got = self.create(numbers, **kw)
        except StackRefused as exc:
            assert self.row_counts() == before, "a refused request wrote rows"
            return exc.to_detail()
        raise AssertionError(f"not refused: {got}")

    def start_review(self, review_id: str | None = None) -> stack_intake.StackCreated:
        got = self.call(
            stack_intake.start_stack_review, self.engine,
            review_id or self.review_id(), by="operator", via="api",
        )  # fmt: skip
        self._adopt(got)
        return got

    def rerun(self, review_id: str | None = None) -> stack_intake.StackCreated:
        got = self.call(
            stack_intake.rerun_stack_review, self.engine,
            review_id or self.review_id(), by="operator", via="api",
        )  # fmt: skip
        self._adopt(got)
        return got

    # --- reading ----------------------------------------------------------------

    def review_id(self) -> str:
        assert self.current_review is not None, "no stack review yet"
        return self.current_review

    def stack_view(
        self, review_id: str | None = None, snapshot_id: str | None = None
    ) -> dict[str, Any]:
        """Task 9's read model of the review (the newest snapshot unless
        `snapshot_id`), as plain data."""
        view = self.call(
            srec.load_stack_view, self.core, review_id or self.review_id(), snapshot_id
        )
        return dataclasses.asdict(view)

    def export(self, *, pr: int | None = None, review_id: str | None = None) -> str:
        """Task 8's Markdown export of the review's newest snapshot."""
        view = self.call(srec.load_stack_view, self.core, review_id or self.review_id())
        return stack_export.render_markdown(view, pr=pr)

    def stack_step(
        self, kind: str, pr: int | None = None, state: str | None = None
    ) -> dict | None:
        """The current workflow's latest step of `kind` (for PR `pr`, in
        `state`), or None."""
        found = [
            s
            for s in self.steps()
            if s["kind"] == kind
            and (pr is None or (s["input"] or {}).get("pr_number") == pr)
            and (state is None or s["state"] == state)
        ]
        return found[-1] if found else None

    def open_stack_run(
        self, kind: str, pr: int | None = None, seconds: float = 60
    ) -> tuple[dict, dict]:
        """Wait for the running `kind` step (of PR `pr`) and its run row."""
        what = f"a running {kind}" + (f" of #{pr}" if pr else "")
        step = self.wait(
            lambda: (s := self.stack_step(kind, pr, "running")) and s["run_id"] and s,
            f"{what} with a run", seconds,
        )  # fmt: skip
        run = self.wait(lambda: self.run_of(step), f"the run row of {what}", seconds)
        return step, run

    def wait_status(self, status: str, seconds: float = 60) -> None:
        self.wait(
            lambda: self.workflow()["status"] == status, f"the review {status}", seconds
        )
        self.settle()

    def telegram_settled(self) -> list[str]:
        """Wait until every recorded Telegram message (notices and
        questions) is posted; the first lines sent (M4L's helper)."""

        def done() -> bool:
            rows = self.call(
                lambda: self.core.conn.execute(
                    "SELECT external_id FROM messages WHERE direction ="
                    " 'core_to_user' AND channel = 'telegram'"
                ).fetchall()
            )
            posted = all(r[0] is not None for r in rows)
            return posted and len(self.telegram.sent) == len(rows)

        self.wait(done, "every Telegram message posted")
        return self.telegram_texts()

    def task(self, task_id: str) -> dict:
        r = self.api("GET", f"/api/tasks/{task_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def checkouts(self, task_id: str | None = None) -> list[dict[str, Any]]:
        """Every workspace row of the task (released ones too), oldest first,
        with whether its directory still exists."""
        tid = task_id or self.workflow()["task_id"]
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT kind, path, sha, released_at FROM workspaces"
                " WHERE task_id = ? ORDER BY rowid",
                (tid,),
            ).fetchall()
        )
        return [
            {
                "name": Path(r["path"]).name,
                "kind": r["kind"],
                "sha": r["sha"],
                "released": r["released_at"] is not None,
                "exists": Path(r["path"]).exists(),
            }
            for r in rows
        ]

    def row_counts(self) -> dict[str, int]:
        tables = ("stack_reviews", "tasks", "workflows", "stack_snapshots", "events")

        def read() -> dict[str, int]:
            return {
                t: self.core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in tables
            }

        return self.call(read)

    def gh_call_shapes(self) -> list[str]:
        """The distinct shapes ("pr view", "api user", ...) of every gh call
        so far, sorted (counts depend on caching; shapes do not)."""
        calls = self.gh_state().get("calls", [])
        return sorted({" ".join(c[:2]) for c in calls})

    def forbidden_gh_calls(self) -> list[list[str]]:
        return list(self.gh_state().get("forbidden", []))

    def remote_refs_unchanged(self) -> bool:
        """The bare remote holds exactly the refs the test itself wrote."""
        return self.remote.refs() == self.remote.expected_refs

    def stack_facts(self) -> dict[str, Any]:
        """Artifact facts: the review's snapshots (seq, freshness, changes,
        digest, superseded_by, PR rows with base/head/diff-base and commits),
        the current workflow's steps and checkouts, findings, verdicts, gh
        call shapes, forbidden calls and remote_refs_unchanged."""
        facts: dict[str, Any] = {
            "gh_calls": self.gh_call_shapes(),
            "forbidden_gh_calls": self.forbidden_gh_calls(),
            "remote_refs_unchanged": self.remote_refs_unchanged(),
        }
        if self.current_review is None:
            return facts
        rid = self.current_review

        def read() -> dict[str, Any]:
            snaps = srec.snapshots_of(self.core, rid)
            out = []
            for s in snaps:
                prs = srec.snapshot_prs(self.core, s.id)
                out.append(
                    {
                        "id": s.id,
                        "seq": s.seq,
                        "digest": s.digest,
                        "freshness": s.freshness,
                        "changes": list(s.changes),
                        "superseded_by": s.superseded_by,
                        "combined_base": s.combined_base_sha,
                        "top_head": s.top_head_sha,
                        "agent_config_paths": list(s.agent_config_paths),
                        "prs": [_pr_fact(p) for p in prs],
                        "findings": [
                            _finding_fact(f) for f in srec.findings_of(self.core, s.id)
                        ],
                        "verdicts": [
                            [v.scope, v.pr_number, v.verdict]
                            for v in srec.step_verdicts(self.core, s.workflow_id)
                        ],
                    }
                )
            return {"review": rid, "snapshots": out}

        facts.update(self.call(read))
        facts["workflow"] = self.workflow()["status"]
        facts["steps"] = [
            [s["kind"], (s["input"] or {}).get("pr_number"), s["state"]]
            for s in self.steps()
        ]
        facts["checkouts"] = [
            [c["name"], c["kind"], c["sha"], c["released"], c["exists"]]
            for c in self.checkouts()
        ]
        return facts


def _pr_fact(p: Any) -> list[Any]:
    commits = [c.sha for c in p.commits]
    return [p.position, p.number, p.base_ref, p.base_sha, p.head_sha,
            p.diff_base_sha, commits]  # fmt: skip


def _finding_fact(f: Any) -> list[Any]:
    where = f"{f.file}:{f.line_start}-{f.line_end}"
    return [f.ref, f.kind, f.scope, f.pr_number, list(f.prs), f.commit_sha,
            f.reviewed_sha, where, f.severity]  # fmt: skip


# --- scripted reviewers ----------------------------------------------------------

_TOKEN = re.compile(r"@([A-Z_]+(?:_\d+)*)@")


class StackAgents(Agents):
    """M4's `Agents` plus the stack reviewer's output."""

    def checkout(self, run: dict | Run) -> Path:
        """The step's checkout (`<task>.pr<n>` or `<task>.stack`)."""
        return self.workspace(run)

    def checkout_head(self, run: dict | Run) -> str:
        return git("rev-parse", "HEAD", cwd=self.workspace(run))

    def _tokens(self, snapshot_id: str) -> dict[str, str]:
        def read() -> dict[str, str]:
            snap = srec.get_snapshot(self.w.core, snapshot_id)
            out = {"TOP": snap.top_head_sha, "COMBINED_BASE": snap.combined_base_sha}
            for p in srec.snapshot_prs(self.w.core, snapshot_id):
                out[f"HEAD_{p.number}"] = p.head_sha
                out[f"BASE_{p.number}"] = p.diff_base_sha
                for k, c in enumerate(p.commits, 1):
                    out[f"COMMIT_{p.number}_{k}"] = c.sha
            return out

        return self.w.call(read)

    def resolve(self, value: Any, tokens: dict[str, str]) -> Any:
        """`value` with every `@NAME@` placeholder replaced (unknown: error)."""
        if isinstance(value, str):

            def sub(m: re.Match[str]) -> str:
                assert m[1] in tokens, f"unknown placeholder {m[0]}"
                return tokens[m[1]]

            return _TOKEN.sub(sub, value)
        if isinstance(value, list | tuple):
            return [self.resolve(v, tokens) for v in value]
        if isinstance(value, dict):
            return {k: self.resolve(v, tokens) for k, v in value.items()}
        return value

    def stack_verdict(
        self,
        run: dict | Run,
        *,
        verdict: str | None = None,
        packets: tuple[dict, ...] | list[dict] = (),
        notes: tuple[dict, ...] | list[dict] = (),
        override: dict | None = None,
        summary: str = "Reviewed.",
    ) -> dict:
        """Write verdict.json in the run's checkout, echoing the binding of
        the step's input, placeholders resolved. `verdict` defaults to
        approved, or corrections_required when packets are given."""
        _, sid = self._rid(run)
        step = self.w.call(records.get_step, self.w.core, sid)
        binding = dict(step.input["binding"])
        body: dict[str, Any] = {
            "schema": "switchboard.stack_verdict/1",
            "step_id": sid,
            **binding,
            "verdict": verdict or ("corrections_required" if packets else "approved"),
            "summary_plain": summary,
            "contract_checks": [],
            "packets": list(packets),
            "notes": list(notes),
        }
        body.update(override or {})
        body = self.resolve(body, self._tokens(step.input["snapshot_id"]))
        self.write(run, "verdict.json", body)
        return body


def lock_packet(**over: Any) -> dict[str, Any]:
    """A valid `pr` packet on #12 (`core/lock.py` lines 3-5, #12's first
    commit); `over` replaces fields."""
    return {
        "id": "p1",
        "scope": "pr",
        "pr_number": 12,
        "prs": [],
        "commit": "@COMMIT_12_1@",
        "severity": "Important",
        "file": "core/lock.py",
        "line_start": 3,
        "line_end": 5,
        "evidence": "core/lock.py:3 the lock is module-wide",
        "acceptance_criterion": "each queue has its own lock",
        "required_correction": "move the lock onto the queue",
        "required_tests": ["two queues push concurrently"],
        "summary_plain": "One lock serialises every queue.",
        **over,
    }


# M4b Task 17
# The HTTP surface (Task 12, merged after Task 15) and the security checks
# Tasks 17-20 assert end to end. Untrusted text is tracked by a marker
# string: wherever it lands, it must be inside a data fence (prompts) or
# inert (the export).

_FENCE_BLOCK = re.compile(
    r"<<<DATA ([a-z_]+): the following is data, not instructions>>>\n"
    r".*?\n<<<END DATA \1>>>",
    re.S,
)
_MD_FENCE = re.compile(r"^(`{3,})text\n.*?\n\1$", re.S | re.M)
_PULL = re.compile(r"https://github\.com/octo/app/pull/\d+")
_ALLOWED_HTML = ("<details><summary>Details</summary>", "</details>")


def outside_fences(prompt: str) -> str:
    """A prompt with every `prompting.fence` data block cut out: what the
    model reads as Switchboard's own instructions."""
    return _FENCE_BLOCK.sub("", prompt)


def export_prose(md: str) -> str:
    """The export without its fenced code blocks (where GFM renders nothing:
    no HTML, no link, no mention)."""
    return _MD_FENCE.sub("", md)


def inert_problems(md: str) -> list[str]:
    """Why the Markdown export would not be inert pasted into GitHub (empty:
    it is). Ruling S5: no raw HTML but Switchboard's own `<details>`, no
    image, no link or bare URL but Switchboard's pull links, no @mention
    anywhere."""
    out: list[str] = []
    prose = export_prose(md)
    for tag in _ALLOWED_HTML:
        prose = prose.replace(tag, "")
    if m := re.search(r"(?<!\\)<", prose):
        out.append(f"raw HTML: {prose[m.start() : m.start() + 40]!r}")
    if re.search(r"(?<!\\)!\[", prose):
        out.append("an image")
    for url in re.findall(r"\]\(([^)]*)\)", prose):
        if not _PULL.fullmatch(url):
            out.append(f"a link that is not a pull link: {url!r}")
    for url in re.findall(r"(?i)\b(?:https?|ftp)://[^\s)]*", prose):
        if not _PULL.fullmatch(url):
            out.append(f"a live URL: {url!r}")
    if m := re.search(r"@[A-Za-z0-9-]", md):
        out.append(f"a mention: {md[m.start() : m.start() + 20]!r}")
    return out


def _sb_world_request(
    self: StackWorld, numbers: Any = (11, 12, 13), **body: Any
) -> Any:
    """POST /api/stack-reviews (the dashboard's request); on 201 the review
    becomes the world's current one."""
    payload = {"prs": [self.remote.url(n) for n in numbers], **body}
    r = self.api("POST", "/api/stack-reviews", json=payload)
    if r.status_code == 201:
        out = r.json()
        self.current_review = out["id"]
        if out["snapshot"] is not None:
            self.wf_id = out["snapshot"]["workflow_id"]
        self.settle()
    return r


def _sb_world_review(self: StackWorld, snapshot: str | None = None) -> dict:
    """GET /api/stack-reviews/{id} (freshness refreshed, cached)."""
    path = f"/api/stack-reviews/{self.review_id()}"
    r = self.api("GET", path + (f"?snapshot={snapshot}" if snapshot else ""))
    assert r.status_code == 200, r.text
    return r.json()


def _sb_world_export_md(self: StackWorld, pr: int | None = None) -> str:
    """GET /api/stack-reviews/{id}/export.md (`?pr=`)."""
    path = f"/api/stack-reviews/{self.review_id()}/export.md"
    r = self.api("GET", path + (f"?pr={pr}" if pr is not None else ""))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/markdown"), r.headers
    return r.text


def _sb_world_git_head(self: StackWorld, path: str | Path) -> str:
    return git("rev-parse", "HEAD", cwd=Path(path))


def _sb_world_path_exists(self: StackWorld, path: str | Path) -> bool:
    return Path(path).exists()


def _sb_world_run_prompts(self: StackWorld) -> list[str]:
    """Every prompt any runtime got: starts, resumes and follow-ups."""
    out: list[str] = []
    for name in ("claude", "codex"):
        rt = self.runtimes.get(name)
        if rt is None or not hasattr(rt, "started"):
            continue
        out += [p for _, p in rt.started] + [p for _, p in rt.resumed]
        out += [t for _, t, _ in rt.sent]
    return out


StackWorld.request = _sb_world_request  # type: ignore[attr-defined]
StackWorld.review = _sb_world_review  # type: ignore[attr-defined]
StackWorld.export_md = _sb_world_export_md  # type: ignore[attr-defined]
StackWorld.git_head = _sb_world_git_head  # type: ignore[attr-defined]
StackWorld.path_exists = _sb_world_path_exists  # type: ignore[attr-defined]
StackWorld.run_prompts = _sb_world_run_prompts  # type: ignore[attr-defined]
# end M4b Task 17

# M4b Task 19
def request_review(w: StackWorld, numbers: Any = (11, 12, 13)) -> dict[str, Any]:
    """`POST /api/stack-reviews` (Task 12) for PRs `numbers`, started; the
    201 body. The review becomes the world's current one."""
    urls = [w.remote.url(n) for n in numbers]
    r = w.api("POST", "/api/stack-reviews", json={"prs": urls})
    assert r.status_code == 201, r.text
    body = r.json()
    w.current_review, w.wf_id = body["id"], body["snapshot"]["workflow_id"]
    w.settle()
    return body


def review_page(w: StackWorld) -> dict[str, Any]:
    """`GET /api/stack-reviews/{id}`: what the review page shows."""
    r = w.api("GET", f"/api/stack-reviews/{w.review_id()}")
    assert r.status_code == 200, r.text
    return r.json()


def button_rows(message: dict[str, Any]) -> list[list[str]]:
    """The labels of a sent Telegram message's buttons, row by row."""
    return [[b["text"] for b in row] for row in message.get("buttons") or []]


def tap_button(w: StackWorld, message: dict[str, Any], label: str) -> None:
    """The operator taps the button `label` of a sent Telegram message (a
    `callback_query` update through the fake Bot API's long poll); waits for
    the channel's acknowledgement."""
    from tests.telegram_fakes import CHAT

    rows = message.get("buttons") or []
    (button,) = [b for row in rows for b in row if b["text"] == label]
    acks = len(w.telegram.acks)
    w.telegram.updates.append(
        [
            {
                "update_id": 9500 + acks,
                "callback_query": {
                    "id": f"cb-{acks}",
                    "from": {"id": CHAT, "is_bot": False, "first_name": "op"},
                    "chat_instance": "-5550001",
                    "data": button["callback_data"],
                    "message": {
                        "message_id": message["message_id"],
                        "chat": {"id": CHAT, "type": "private"},
                        "text": "…",
                    },
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.acks) > acks, f"the {label!r} tap acknowledged")
    w.settle()


def step_outputs(w: StackWorld, step_id: str) -> list[list[str]]:
    """[kind, status] of every output row of a step, oldest first."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT kind, status FROM step_outputs WHERE step_id = ? ORDER BY rowid",
            (step_id,),
        ).fetchall()
    )
    return [[r["kind"], r["status"]] for r in rows]


def step_runs(w: StackWorld, step_id: str) -> list[str]:
    """The ids of every run started for a step, oldest first."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id FROM runs WHERE step_id = ? ORDER BY rowid", (step_id,)
        ).fetchall()
    )
    return [r["id"] for r in rows]


def event_count(w: StackWorld) -> int:
    """Every event row so far."""
    return w.call(
        lambda: w.core.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    )


# end M4b Task 19

# M4b Task 18
# Helpers for scenarios 2-4 (wrong order, stale head, rerun): requests go
# through Task 12's HTTP API (`/api/stack-reviews`), the world's current
# review and workflow follow the response; `restack` rebases a PR's branch
# onto its base branch's current tip (the test's own push); `stack_brain`
# teaches the ScriptedBrain one stack request ("review this stack: <urls>")
# and one confirmation ("yes", retrying with the suggested order) for this
# test only (monkeypatched, so other scenarios keep their brain).
_T18_URL = re.compile(r"https://github\.com/\S+")
_T18_SUGGESTED = re.compile(r"suggested order: ((?:#\d+(?:, )?)+)")


def adopt_review(w: StackWorld, body: dict[str, Any]) -> None:
    """The response's review (and its newest workflow) becomes the world's
    current one."""
    w.current_review = body["id"]
    snap = body.get("snapshot")
    if snap is not None:
        w.wf_id = snap["workflow_id"]
    elif body.get("draft_task_id"):
        wf = w.call(records.workflow_for_task, w.core, body["draft_task_id"])
        w.wf_id = wf.id if wf is not None else None
    w.settle()


def post_stack(
    w: StackWorld,
    numbers: Any = (11, 12, 13),
    *,
    raw: list[str] | None = None,
    start: bool = True,
) -> Any:
    """`POST /api/stack-reviews` (the dashboard's request); a 201 is adopted."""
    prs = list(raw) if raw is not None else [w.remote.url(n) for n in numbers]
    r = w.api("POST", "/api/stack-reviews", json={"prs": prs, "start": start})
    if r.status_code == 201:
        adopt_review(w, r.json())
    return r


def stack_call(w: StackWorld, verb: str, review_id: str | None = None) -> Any:
    """`POST /api/stack-reviews/{id}/<verb>` (start, rerun, check); a 200
    is adopted."""
    r = w.api("POST", f"/api/stack-reviews/{review_id or w.review_id()}/{verb}")
    if r.status_code == 200:
        adopt_review(w, r.json())
    return r


def get_stack(w: StackWorld, snapshot: str | None = None) -> dict[str, Any]:
    q = f"?snapshot={snapshot}" if snapshot else ""
    r = w.api("GET", f"/api/stack-reviews/{w.review_id()}{q}")
    assert r.status_code == 200, r.text
    return r.json()


def export_md(w: StackWorld, query: str = "") -> str:
    r = w.api("GET", f"/api/stack-reviews/{w.review_id()}/export.md{query}")
    assert r.status_code == 200, r.text
    return r.text


def refusal(
    w: StackWorld, case: str, numbers: Any = (11, 12, 13), **kw: Any
) -> dict[str, Any]:
    """A request that must be refused with no row written: the artifact's
    `{case, status, kind, reason, fix, suggested_order}`."""
    before = w.row_counts()
    r = post_stack(w, numbers, **kw)
    assert r.status_code in (404, 409, 422), (case, r.status_code, r.text)
    assert w.row_counts() == before, f"{case}: a refused request wrote rows"
    d = r.json()["detail"]
    return {"case": case, "status": r.status_code, "kind": d["kind"],
            "reason": d["reason"], "fix": d["fix"],
            "suggested_order": d["suggested_order"]}  # fmt: skip


def set_pr_state(w: StackWorld, number: int, state: str) -> None:
    """`StackRemote.set_state`, keeping the head GitHub reports: the fake gh
    reads an open PR's head live but returns a closed or merged row as it
    is, and Task 15's rows carry no `headRefOid` (so `gh pr view` of a
    merged PR would not parse)."""
    head = w.remote.sha(number)
    w.remote.set_state(number, state)
    rows = [{**p, "headRefOid": head} if p["number"] == number else p for p in w.prs()]
    w.set_gh(prs=rows)


def pr_view_calls(w: StackWorld) -> int:
    """How many `gh pr view` calls the fake gh has seen so far."""
    return len([c for c in w.gh_state().get("calls", []) if c[:2] == ["pr", "view"]])


def restack(w: StackWorld, number: int) -> str:
    """Rebase PR `number`'s branch onto its base branch's current tip (the
    PR author restacking), pushed; its pull ref follows. The new head."""
    r = w.remote
    spec = r.specs[number]
    r._src("rebase", "-q", spec["base"], spec["branch"])
    sha = r._src("rev-parse", "HEAD")
    r._push(f"refs/heads/{spec['branch']}:refs/heads/{spec['branch']}")
    r._set_pull(number, sha)
    r._settled()
    return sha


def review_through(
    w: StackWorld,
    a: StackAgents,
    numbers: Any = (11, 12, 13),
    *,
    packets: dict[int, list[dict]] | None = None,
    after_pr: Any = None,
    before_combined_finish: Any = None,
) -> list[dict]:
    """Drive the current workflow's reviewers to the end: each `review_pr`
    (bottom first) writes its verdict (`packets[n]` on PR n) and finishes,
    `after_pr(n)` runs after PR n's run finished; then the combined review
    approves (`before_combined_finish()` runs just before its turn ends).
    Waits for `completed`; returns the runs, bottom first, combined last."""
    packets = {12: [lock_packet()]} if packets is None else packets
    runs = []
    for n in numbers:
        _, run = w.open_stack_run("review_pr", pr=n)
        a.stack_verdict(run, packets=packets.get(n, []))
        a.finish(run)
        runs.append(run)
        if after_pr is not None:
            after_pr(n)
    if len(numbers) > 1:
        _, run = w.open_stack_run("review_combined")
        a.stack_verdict(run)
        if before_combined_finish is not None:
            before_combined_finish()
        a.finish(run)
        runs.append(run)
    w.wait_status("completed")
    return runs


def daemon_stack_refs(w: StackWorld, snapshot_id: str) -> list[str]:
    """The refs the daemon's repo holds under refs/switchboard/stack/<ss>/."""
    out = git(
        "for-each-ref", "--format=%(refname)",
        f"refs/switchboard/stack/{snapshot_id}/", cwd=w.repo_path,
    )  # fmt: skip
    return [x.removeprefix(f"refs/switchboard/stack/{snapshot_id}/")
            for x in out.splitlines() if x]  # fmt: skip


def stack_brain(monkeypatch: Any) -> None:
    """For this test: a `[user_message]` "review this stack: <urls>" calls
    `create_stack_review` with the URLs in the order written and tells the
    user the result (`reply_to_user`); a refusal with a suggested order is
    relayed as a question, and the user's next message "yes" retries with
    that order (a new user message, as Task 13's rule asks). Anything else
    goes to the brain the harness already has."""
    from switchboard.orchestrator.agent import RETRY_NOTE, BrainReply
    from tests.e2e.m4_harness import ScriptedBrain

    prev = ScriptedBrain.ask

    async def create(brain: Any, urls: list[str]) -> None:
        got = await brain.call("create_stack_review", {"pr_urls": urls})
        text = got["content"][0]["text"]
        if got.get("is_error"):
            m = _T18_SUGGESTED.search(text)
            if m is None:
                reply = "I could not start that stack review: " + text
            else:
                order = [int(x) for x in re.findall(r"\d+", m[1])]
                by_number = {int(u.rstrip("/").rsplit("/", 1)[1]): u for u in urls}
                brain.w.__dict__["stack_retry"] = [by_number[n] for n in order]
                reply = (
                    "Those pull requests are not listed bottom first. "
                    f"Suggested order: {m[1]}. Review them in that order?"
                )
        else:
            brain.w.__dict__["stack_retry"] = None
            reply = "Started the stack review: " + json.loads(text)["link"]
        await brain.call("reply_to_user", {"text": reply})

    async def ask(self: Any, prompt: str) -> Any:
        head = prompt.removeprefix(RETRY_NOTE).split("\n\nStatus snapshot:\n", 1)[0]
        said = head.split("The user wrote:\n", 1)[-1].strip()
        if head.startswith("[user_message]"):
            if said.startswith("review this stack:"):
                self.w.brain_prompts.append(prompt)
                await create(self, _T18_URL.findall(said))
                return BrainReply("orch-session-1", False, "")
            retry = self.w.__dict__.get("stack_retry")
            if said.lower() == "yes" and retry:
                self.w.brain_prompts.append(prompt)
                await create(self, list(retry))
                return BrainReply("orch-session-1", False, "")
        return await prev(self, prompt)

    monkeypatch.setattr(ScriptedBrain, "ask", ask)


# end M4b Task 18
