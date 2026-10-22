"""The composed-task (design B, roadmap 031) end-to-end harness: the
vocabulary every 031 task's scenarios use (F14). Task 1 builds it; later
tasks add their helpers in fenced blocks (`# 031 Task <n>` ...
`# end 031 Task <n>`).

`ComposeWorld` is `M4RWorld` (the test drives the tick; fake claude and codex
runtimes, the gh fake, the Telegram fake) with `compose.enabled` on and the
repo `app`. Its orchestrator model is `ComposeBrain`: a script of `Rule`s,
each a match on the wake (`WakeView`) and the calls it makes, in order,
through the REAL `OrchestratorTools`. `$task` and `$agent:<n>` in a call's
arguments resolve from earlier results (see `ComposeBrain.resolve`). Every
call is recorded in `brain_calls`, every wake in `brain_wakes()`.

`seed_agent` writes Core rows only (no run): the child task, its
`compose_agents` row and a real git worktree, so Tasks 2 to 5 test before
Task 6's `spawn_agent` exists. `ComposeAgents` commits for real in that
worktree; the helpers that need later tasks raise NotImplementedError naming
the task that fills them in.

Ways this harness could make a scenario lie, written down before the code:
1. compose is off in the world, so a refusal reads as the behaviour under
   test (`ComposeWorld(enabled=False)` is the only way to turn it off);
2. `seed_agent` writes a row a real spawn never would (a run, a parent's
   started_by not copied) or a worktree that is not a git worktree on
   `sb/<child-id>`;
3. a placeholder resolves to the wrong task or agent, or silently to
   nothing (an unresolved one is recorded as an error call, never sent);
4. a scripted call bypasses the real tools (every call goes through
   `ScriptedBrain.call`, so through OrchestratorTools);
5. an artifact carries an unaliased id, a SHA, a temp path or a wall-clock
   time (`World.record` aliases; times come from the world clock only).
"""

import dataclasses  # 031 Task 5
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace  # 031 Task 4
from typing import Any, NamedTuple

from switchboard.compose import admit, records
from switchboard.core import worktrees
from switchboard.core.models import Question  # 031 Task 3
from switchboard.core.store import new_id
from switchboard.orchestrator.agent import (
    RETRY_NOTE,
    BrainReply,
    WakeEvent,  # 031 Task 4
)
from switchboard.orchestrator.policy import TASK_WAKE  # 031 Task 4
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.base import RunSpec  # 031 Task 5
from switchboard.runtimes.pair_context import PairContext  # 031 Task 5
from switchboard.workflow import records as wrecords  # 031 Task 3
from tests.e2e import m4_harness
from tests.e2e.m4_harness import ScriptedBrain, commit_files, git
from tests.e2e.m4r_harness import M4RAgents, M4RWorld

REPO = "app"
_TASK_ID = re.compile(r"\bt_[0-9a-f]{12}\b")
_PLACEHOLDER = re.compile(r"\$agent:(\d+)|\$task\b")
# 031 Task 4: a named ref (`$other`, `$other_agent`), from `compose_named`;
# a name the world does not hold is left for _PLACEHOLDER (`$task`, `$agent`).
_NAMED = re.compile(r"\$[a-z][a-z_]*")
# end 031 Task 4
# Tools whose result names a new task or agent, for `$task` / `$agent:<n>`:
# tool -> (refs list, payload key). Tasks 4 and 6 build these tools.
CREATES: dict[str, tuple[str, str]] = {
    "open_task": ("tasks", "task_id"),
    "spawn_agent": ("agents", "agent_id"),
}
# A seeded agent's child task mode per capability (core/personas.MODES).
CAPABILITY_MODES = {
    "build": "code", "review": "review", "read": "plan", "research": "plan"
}  # fmt: skip


# --- the orchestrator's model ----------------------------------------------------


@dataclass(frozen=True)
class WakeView:
    """What a rule matches on: the wake's kind (the WakeContext's), its event
    text (the prompt before the status snapshot), the task ids that text
    names, and the whole prompt."""

    kind: str | None
    text: str
    task_ids: tuple[str, ...]
    prompt: str


class Rule(NamedTuple):
    match: Callable[[WakeView], bool]
    calls: list[tuple[str, dict]]


class Unresolved(Exception):
    pass


class ComposeBrain(ScriptedBrain):
    """The orchestrator's model in a ComposeWorld: on every wake, each rule
    of `world.compose_script` whose `match` is true makes its calls, in
    script order. Nothing else happens (M4's `deliver:` and routine
    behaviours are not ScriptedBrain's here). Created per daemon."""

    w: "ComposeWorld"

    def __init__(self, tools: OrchestratorTools, world: "ComposeWorld") -> None:
        super().__init__(tools, world)
        self._fresh = False  # the next ask runs in a session opened with no id
        self._made: list[str] = []  # tasks this wake's calls created

    async def open(self, session_id: str | None) -> None:
        self._fresh = session_id is None

    def view(self, prompt: str) -> WakeView:
        event = prompt.removeprefix(RETRY_NOTE)
        head = event.split("\n\nStatus snapshot:\n", 1)[0]
        ids = tuple(dict.fromkeys(_TASK_ID.findall(head)))
        return WakeView(self.tools.wake.kind, head, ids, prompt)

    async def ask(self, prompt: str) -> BrainReply:
        self.w.brain_prompts.append(prompt)
        self.w.brain_accounts.append(self.account)
        view = self.view(prompt)
        fresh, self._fresh = self._fresh, False
        self.w.compose_wakes.append(
            {
                "kind": view.kind,
                "task_ids": list(view.task_ids),
                "prompt": prompt,
                "fresh_session": fresh,
            }
        )
        self._made = []
        for rule in list(self.w.compose_script):
            if not rule.match(view):
                continue
            for name, args in rule.calls:
                await self.scripted_call(name, args, view)
        return BrainReply(self.session_id, False, "")

    async def scripted_call(self, name: str, args: dict, view: WakeView) -> None:
        try:
            resolved = self.resolve(args, view)
        except Unresolved as exc:
            self.w.brain_calls.append(
                {"tool": name, "args": args, "result": str(exc), "is_error": True}
            )
            return
        result = await self.call(name, resolved)
        # 031 Task 4: the shared WakeContext's task_ids right after the call
        self.w.wake_task_ids.append(tuple(self.tools.wake.task_ids))
        # end 031 Task 4
        if result.get("is_error") or name not in CREATES:
            return
        refs, key = CREATES[name]
        try:
            made = json.loads(result["content"][0]["text"]).get(key)
        except (ValueError, AttributeError):
            return
        if isinstance(made, str):
            self.w.add_ref(refs, made)
            if refs == "tasks":
                self._made.append(made)

    def resolve(self, value: Any, view: WakeView) -> Any:
        """`$agent:<n>`: the n-th agent (1-based) the world knows, seeded or
        spawned, in order. `$task`: the last task this wake's calls created,
        else the first task the wake names, else the last task the world
        knows. Unresolvable: Unresolved."""
        if isinstance(value, dict):
            return {k: self.resolve(v, view) for k, v in value.items()}
        if isinstance(value, list):
            return [self.resolve(v, view) for v in value]
        if not isinstance(value, str):
            return value
        # 031 Task 4
        named = self.w.compose_named
        value = _NAMED.sub(lambda m: named.get(m[0], m[0]), value)
        # end 031 Task 4
        return _PLACEHOLDER.sub(lambda m: self._one(m, view), value)

    def _one(self, m: re.Match[str], view: WakeView) -> str:
        refs = self.w.compose_refs
        if m[1] is not None:
            n = int(m[1])
            if not 1 <= n <= len(refs["agents"]):
                known = len(refs["agents"])
                raise Unresolved(f"{m[0]}: the world knows {known} agents")
            return refs["agents"][n - 1]
        task = (
            self._made[-1]
            if self._made
            else view.task_ids[0]
            if view.task_ids
            else refs["tasks"][-1]
            if refs["tasks"]
            else None
        )
        if task is None:
            raise Unresolved("$task: no task is known yet")
        return task


# --- the world -------------------------------------------------------------------


class ComposeWorld(M4RWorld):
    """M4RWorld with compose on (see the module docstring)."""

    def __init__(
        self, tmp_path: Path, monkeypatch: Any, *, enabled: bool = True, **kw: Any
    ) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.edit_settings(compose={"enabled": enabled})
        # World.start builds its brain from this module name.
        monkeypatch.setattr(m4_harness, "ScriptedBrain", ComposeBrain)
        self.agents = ComposeAgents(self)
        self.compose_script: list[Rule] = []
        self.compose_wakes: list[dict[str, Any]] = []
        self.compose_refs: dict[str, list[str]] = {"tasks": [], "agents": []}
        # 031 Task 4: named refs (`setup_three_tasks`) and the last wake's mark
        self.compose_named: dict[str, str] = {}
        self._wake_mark = 0
        # per scripted call (sent to the tools): wake.task_ids after it
        self.wake_task_ids: list[tuple[str, ...]] = []
        # end 031 Task 4

    def add_ref(self, refs: str, ident: str) -> None:
        if ident not in self.compose_refs[refs]:
            self.compose_refs[refs].append(ident)

    # --- acting -----------------------------------------------------------------

    def open_composed(
        self,
        title: str,
        goal: str,
        *,
        started_by: str = "operator",
        budget_usd: float | None = None,
    ) -> str:
        """A composed task on `app`, as the dashboard (an operator) or Core
        admits one. `budget_usd` sets the world's per-task cost cap (every
        task's: caps are settings)."""
        if budget_usd is not None:
            self.config.settings.budget.max_task_cost_usd = budget_usd
        got = self.call(
            admit.admit_composed,
            self.core,
            self.config,
            title=title,
            repo=REPO,
            goal=goal,
            started_by=started_by,  # type: ignore[arg-type]
            origin="dashboard" if started_by == "operator" else "workflow",
        )
        assert got.error is None and got.task is not None, got.error
        self.add_ref("tasks", got.task.id)
        return got.task.id

    def seed_agent(
        self, task_id: str, capability: str = "build", runtime: str = "claude"
    ) -> str:
        """An idle agent with no run (see the module docstring); returns the
        agent id (the child task's id)."""
        parent = self.task(task_id)
        branch = self.call(records.get, self.core, task_id).branch
        assert branch, f"composed task {task_id} has no branch"
        repo = self.config.repo(parent["repo"])
        tip = worktrees.branch_head(repo, branch)
        if tip is None:  # the task branch, from the default head
            git("branch", "--no-track", branch, repo.default_branch, cwd=repo.path)
            tip = worktrees.branch_head(repo, branch)
        assert tip is not None, f"no tip for {branch}"
        child = new_id("t")
        path, child_branch = worktrees.ensure_worktree_at(
            repo, Path(self.config.settings.worktree_root), child, start_sha=tip
        )
        title = f"{capability}: {parent['title']}"

        def write() -> None:
            core = self.core
            with core.tx():
                core._insert_task(
                    child, title, parent["repo"], body="", linear_id=None,
                    runtime=runtime, queued=False,
                    mode=CAPABILITY_MODES[capability], persona_id=None,
                    workflow="manual",
                )  # fmt: skip
                core.conn.execute(
                    "UPDATE tasks SET parent_id = ?, started_by = ?,"
                    " status = 'active', worktree = ?, branch = ? WHERE id = ?",
                    (task_id, parent["started_by"], str(path), child_branch, child),
                )
                records.insert_agent_tx(
                    core,
                    agent_id=child,
                    task_id=task_id,
                    capability=capability,
                    runtime=runtime,
                    branch=child_branch,
                    checkout_ref=tip,
                    state="idle",
                    brief_digest=hashlib.sha256(title.encode()).hexdigest(),
                )

        self.call(write)
        self.add_ref("agents", child)
        return child

    # 031 Task 2
    def brain_user_wake(self, text: str, calls: list[tuple[str, dict]]) -> dict:
        """The operator says `text` in chat; for that one wake the brain makes
        `calls` (through the real tools). Returns the last call's record
        (`tool`, `args`, `result`, `is_error`)."""
        assert calls, "brain_user_wake needs at least one call"
        rule = Rule(lambda v: v.kind == "user_message" and text in v.text, calls)
        before = len(self.brain_calls)
        self.compose_script.append(rule)
        try:
            self.chat(text)
            self.wait(
                lambda: len(self.brain_calls) >= before + len(calls),
                f"the {len(calls)} calls of the wake on {text!r}",
            )
        finally:
            self.compose_script.remove(rule)
        return self.brain_calls[-1]

    # end 031 Task 2

    # 031 Task 3: one call per wake, the task's pending question, and the
    # Telegram side of it (M4RWorld.tap keeps its own signature).
    def brain_call(self, tool: str, args: dict) -> dict:
        """One user wake whose only call is `tool(args)`; its record."""
        self._brain_call_n = getattr(self, "_brain_call_n", 0) + 1
        text = f"brain call {self._brain_call_n}: {tool}"
        return self.brain_user_wake(text, calls=[(tool, args)])

    def pending_question(self, task_id: str) -> Question:
        """The composed task's pending workflow question (asserts one)."""

        def read() -> Question | None:
            wf_id = records.get(self.core, task_id).workflow_id
            return wrecords.pending_question(self.core, str(wf_id))

        q = self.call(read)
        assert q is not None, f"task {task_id} has no pending question"
        return q

    def tap_label(self, task_id: str, label: str, seconds: float = 10) -> str:
        """Press the button labelled `label` on the Telegram message of the
        task's pending question; the channel's answer to the tap."""
        q = self.pending_question(task_id)
        message = self.wait(
            lambda: self._message_of(q.id), "the question's Telegram message", seconds
        )
        for row in message["buttons"]:
            for b in row:
                if b.get("text") == label and "callback_data" in b:
                    ack = self.tap(q.id, b["callback_data"].rsplit(":", 1)[1], seconds)
                    self.settle()
                    return ack
        labels = [[b.get("text") for b in row] for row in message["buttons"]]
        raise AssertionError(f"no button {label!r} on {q.id}: {labels}")

    def reply_to_question(self, task_id: str, text: str, seconds: float = 10) -> None:
        """The operator replies `text` to the Telegram message of the task's
        pending question; waits until the question is no longer pending."""
        q = self.pending_question(task_id)
        message = self.wait(
            lambda: self._message_of(q.id), "the question's Telegram message", seconds
        )
        m4_harness.operator_reply(self, message["message_id"], text)
        self.wait(
            lambda: self.call(self.core.get_question, q.id).status != "pending",
            "the reply's answer",
            seconds,
        )
        self.settle()

    def telegram_photos(self) -> list[dict]:
        """Every mockup photo sent, oldest first: {method, sha, caption,
        before} (`before`: how many texts were sent before it)."""
        return [
            {"method": p["method"], "sha": sha, "caption": cap, "before": p["before"]}
            for p in self.telegram.photos
            for sha, cap in p["items"]
        ]

    # end 031 Task 3

    # 031 Task 4: an agent (task-event) wake, the three tasks of the scope
    # scenarios, the events since a wake began and a PR someone opened.
    def brain_task_wake(self, task_id: str, calls: list[tuple[str, dict]]) -> dict:
        """A `task_event` wake about `task_id` (as Task 7's routing will
        submit it); for that wake the brain makes `calls`. Returns the last
        call's record. The wake's mark is taken first (`events_since_wake`)."""
        assert calls, "brain_task_wake needs at least one call"
        rule = Rule(lambda v: v.kind == TASK_WAKE and task_id in v.task_ids, calls)
        before = len(self.brain_calls)
        self.compose_script.append(rule)
        self._wake_mark = self._last_event_id()
        event = WakeEvent(TASK_WAKE, f"task {task_id}: agent wake", task_ids=(task_id,))
        try:
            self.call(self.app.state.orchestrator.submit, event)
            self.wait(
                lambda: len(self.brain_calls) >= before + len(calls),
                f"the {len(calls)} calls of the task wake on {task_id}",
            )
        finally:
            self.compose_script.remove(rule)
        self.settle()
        return self.brain_calls[-1]

    def setup_three_tasks(self) -> tuple[str, str, str]:
        """`mine` and `other` (started by the operator) and `core_started`,
        each with a seeded build agent; `$mine`, `$other`, `$other_agent` and
        `$core_started` resolve to them in scripted calls."""
        mine = self.open_composed("Mine", "Mine, tested")
        other = self.open_composed("Other", "Other, tested")
        core_started = self.open_composed("Core's", "Core's, tested", started_by="core")
        self.seed_agent(mine)
        other_agent = self.seed_agent(other)
        self.seed_agent(core_started)
        self.compose_named.update(
            {
                "$mine": mine,
                "$other": other,
                "$other_agent": other_agent,
                "$core_started": core_started,
            }
        )
        return mine, other, core_started

    def _last_event_id(self) -> int:
        return int(self.rows("SELECT COALESCE(MAX(id), 0) AS n FROM events")[0]["n"])

    def events_since_wake(self, kinds: set[str]) -> list[dict]:
        """Events of `kinds` after the mark the last `brain_task_wake` took."""
        rows = self.rows(
            "SELECT subject_type, subject_id, kind FROM events WHERE id > ?"
            " ORDER BY id",
            self._wake_mark,
        )
        return [r for r in rows if r["kind"] in kinds]

    def gh_open_pr(self, head: str, files: dict[str, str] | None = None) -> Any:
        """Someone else's commit on `head` (from main) on the remote, and an
        open PR of it in the gh fake (test_orch_control's `push_branch` and
        `add_pr`). Returns its number, head and SHA."""
        git(
            "fetch", "-q", str(self.bare), "+refs/heads/*:refs/remotes/bare/*",
            cwd=self.src,
        )  # fmt: skip
        git("checkout", "-q", "-B", head, "bare/main", cwd=self.src)
        sha = commit_files(
            self.src, files or {"docs/login.md": "login by a person\n"},
            f"work on {head}", self.clock,
        )  # fmt: skip
        git("push", "-q", str(self.bare), f"HEAD:refs/heads/{head}", cwd=self.src)
        state = self.gh_state()
        number = max(state.get("next", 1), 1)
        state["prs"].append(
            {
                "number": number,
                "url": f"https://github.com/{m4_harness.SLUG}/pull/{number}",
                "repo": m4_harness.SLUG,
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": sha,
                "author": {"login": "someone-else"},
                "head": head,
                "base": "main",
                "title": "Feature from a person",
                "body": "",
            }
        )
        state["next"] = number + 1
        self.set_gh(**{k: v for k, v in state.items() if k != "calls"})
        return SimpleNamespace(number=number, head=head, sha=sha)

    # end 031 Task 4

    # 031 Task 5: the remote, the PR's merge, the push race seam, two calls
    # at once, an agent's summary, the config file and the CI question.
    def merge(self, pr: dict) -> None:
        """GitHub merges `pr`: its row (and the watcher's read of it) is
        MERGED from now on."""
        state = self.gh_state()
        for row in state["prs"]:
            if row["number"] == pr["number"]:
                row["state"] = "MERGED"
        reads = state.setdefault("pr_reads", {})
        reads[f"{m4_harness.SLUG}#{pr['number']}"] = {
            "number": pr["number"], "url": pr["url"], "state": "MERGED",
            "headRefOid": self.remote_sha(pr["head"]) or pr["headRefOid"],
            "baseRefName": pr["base"], "headRefName": pr["head"],
            "author": pr["author"], "isDraft": False, "isCrossRepository": False,
            "mergedAt": self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "issue_comments": [], "review_comments": [], "reviews": [],
            "checks": "none",
        }  # fmt: skip
        self.set_gh(**{k: v for k, v in state.items() if k != "calls"})

    def on_before_push(self, fn: Callable[[], Any]) -> None:
        """`fn` runs once (in a thread) inside the next composed push's
        before_push: after measure and the scan, inside the push lock."""
        import asyncio

        from switchboard.compose import publish

        real = publish.check_push

        async def once(*args: Any, **kwargs: Any) -> Any:
            publish.check_push = real
            await asyncio.to_thread(fn)
            return await real(*args, **kwargs)

        self._m5_mp.setattr(publish, "check_push", once)

    def concurrently(self, *calls: tuple[str, dict]) -> list["Outcome"]:
        """The calls at once on the daemon's loop, through the real tools,
        in one task-event wake about their tasks; their outcomes in order."""
        import asyncio

        assert self.brain is not None
        brain, wake = self.brain, self.brain.tools.wake

        async def go() -> list[dict]:
            before = (wake.kind, wake.message_id, wake.question_ids, wake.task_ids)
            wake.kind, wake.message_id, wake.question_ids = TASK_WAKE, None, ()
            wake.task_ids = tuple(dict.fromkeys(a["task"] for _, a in calls))
            try:
                return await asyncio.gather(*(brain.call(n, a) for n, a in calls))
            finally:
                wake.kind, wake.message_id, wake.question_ids, wake.task_ids = before

        return [
            outcome({"result": r["content"][0]["text"], "is_error": r.get("is_error")})
            for r in self.call(go)
        ]

    def notebook_summary(self, task_id: str, agent_id: str, text: str) -> None:
        """An agent's (fenced) summary in the task's notebook."""
        from switchboard.compose import notebook

        def write() -> None:
            with self.core.tx():
                notebook.summary_tx(self.core, task_id, agent_id, text)

        self.call(write)

    def config_file(self) -> str:
        return (self.cfg / "switchboard.yaml").read_text()

    def agent_state(self, agent_id: str, state: str) -> None:
        """An agent row's state, written as Core would (Task 6's stop)."""

        def write() -> None:
            with self.core.tx():
                records.set_agent_state_tx(self.core, agent_id, state)

        self.call(write)

    def tap_ci(self, task_id: str, choice: str) -> str:
        """The operator taps Allow push / Deny on the task's pending CI
        question (Telegram); the answer shown."""
        from switchboard.orchestrator import push_ci

        asks = self.call(push_ci.pending, self.core)
        asks = [a for a in asks if a.task_id == task_id]
        assert len(asks) == 1, asks
        before = len(self.telegram.acks)
        self.telegram.updates.append(
            [
                {
                    "update_id": 9800 + before,
                    "callback_query": {
                        "id": f"cb-ci-{before}",
                        "from": {"id": m4_harness.CHAT},
                        "data": push_ci.callback(choice, asks[0].id),
                        "message": {
                            "message_id": 1,
                            "chat": {"id": m4_harness.CHAT, "type": "private"},
                        },
                    },
                }
            ]
        )
        self.wait(lambda: len(self.telegram.acks) > before, f"the {choice} tap")
        self.settle()
        return str(self.telegram.acks[before][1])

    # end 031 Task 5

    # 031 Task 5 correction 1 (vd_2751d66eeae0): a close that fails once,
    # and composed agents' runs as Task 6's _spec will make them.
    def fail_close_once(self, task_id: str) -> None:
        """The next `RunManager.close_task(task_id, ...)` of this daemon
        raises (a step failing after finish wrote its outcome); later ones
        run. A restart builds a new manager without it."""
        manager = self.manager
        real = manager.close_task
        armed = [True]

        async def close_task(tid: str, status: Any) -> Any:
            if tid == task_id and armed[0]:
                armed[0] = False
                raise RuntimeError(f"close failed for {tid}")
            return await real(tid, status)

        manager.close_task = close_task

    def compose_child_specs(self) -> None:
        """Before start: a composed agent's run (a child task with a
        compose_agents row) gets `compose_child=True`, as Task 6's real
        `_spec` will set it; nothing else of the spec changes."""
        from switchboard.core.runs import RunManager

        real = RunManager._spec

        def _spec(mgr: RunManager, run: Any, *, resuming: bool = False) -> Any:
            spec = real(mgr, run, resuming=resuming)
            row = mgr.core.conn.execute(
                "SELECT 1 FROM compose_agents WHERE agent_id = ?", (run.task_id,)
            ).fetchone()
            return dataclasses.replace(spec, compose_child=True) if row else spec

        self._m5_mp.setattr(RunManager, "_spec", _spec)

    # end 031 Task 5 correction 1

    def composed_with_build_agent(
        self, a: "ComposeAgents", *, title: str = "Add login"
    ) -> tuple[str, str]:
        """open_composed + seed_agent(build): (task id, agent id). Task 6
        switches it to a real spawn_agent, with the same return shape."""
        t = self.open_composed(title, f"{title}, tested")
        return t, self.seed_agent(t, "build")

    # --- reading ----------------------------------------------------------------

    def task(self, task_id: str) -> dict:
        rows = self.rows("SELECT * FROM tasks WHERE id = ?", task_id)
        assert rows, f"no task {task_id}"
        return rows[0]

    def worktree(self, task_id: str) -> Path:
        return self.worktree_of(task_id)

    def notebook(self, task_id: str) -> str:
        """compose.notebook.render (Task 2 builds it)."""
        try:
            from switchboard.compose import notebook  # type: ignore[attr-defined]
        except ImportError:
            raise NotImplementedError("Task 2: compose/notebook.py") from None
        return self.call(notebook.render, self.core, task_id)

    def interrupts(
        self, task_id: str | None = None, *, open_only: bool = False
    ) -> list[dict]:
        """The attention gate's interrupts, oldest first (`open_only`: not
        closed yet)."""
        sql = "SELECT * FROM attention_items WHERE decision = 'interrupt'"
        args: list[Any] = []
        if task_id is not None:
            sql += " AND task_id = ?"
            args.append(task_id)
        if open_only:
            sql += " AND closed_at IS NULL"
        return self.rows(sql + " ORDER BY created_at, rowid", *args)

    def brain_wakes(self) -> list[dict]:
        """Per orchestrator wake: kind, task_ids, prompt, fresh_session."""
        return list(self.compose_wakes)

    def events(self, *, kind: str) -> list[dict]:
        """Every event of `kind`, oldest first: its subject and its data."""
        rows = self.rows(
            "SELECT subject_type, subject_id, kind, data_json FROM events"
            " WHERE kind = ? ORDER BY id",
            kind,
        )
        return [
            {
                "subject_type": r["subject_type"],
                "subject_id": r["subject_id"],
                "kind": r["kind"],
                **json.loads(r["data_json"]),
            }
            for r in rows
        ]


# --- scripted agents ---------------------------------------------------------------


class ComposeAgents(M4RAgents):
    """M4R's agents plus a composed task's agents, by agent id."""

    w: ComposeWorld

    def _worktree(self, agent_id: str) -> Path:
        return self.w.worktree(agent_id)

    def idle(self, agent_id: str, summary: str) -> None:
        raise NotImplementedError("ComposeAgents.idle: Task 7 (wake routing) fills it")

    def report(self, agent_id: str, text: str) -> str:
        raise NotImplementedError("ComposeAgents.report: Task 6 (agent runs) fills it")

    def commit_plan(self, agent_id: str, path: str, text: str) -> str:
        """Commit the plan file in the agent's worktree; returns the SHA."""
        return commit_files(
            self._worktree(agent_id), {path: text}, f"plan: {path}", self.w.clock
        )

    def commit(self, agent_id: str, files: dict[str, str]) -> str:
        """Commit `files` in the agent's worktree; returns the SHA."""
        return commit_files(self._worktree(agent_id), files, "change", self.w.clock)

    def head(self, agent_id: str) -> str:
        return git("rev-parse", "HEAD", cwd=self._worktree(agent_id))

    # 031 Task 5: an agent's own Bash, through the REAL ClaudeRuntime's
    # PreToolUse hook and can_use_tool (the PairGuardWorld pattern), with the
    # world's RunManager as its callbacks.
    def _run_of(self, agent_id: str) -> str:
        """The agent's run: started now (on the fake runtime) when it has none,
        so Core's rows know which task the run is."""
        w = self.w
        ag = w.call(records.agent, w.core, agent_id)
        if ag.run_id:
            return ag.run_id

        async def start() -> str:
            run = await w.manager.start_task(agent_id, prompt="brief")
            assert run is not None, f"agent {agent_id} did not start"
            with w.core.tx():
                records.set_agent_run_tx(w.core, agent_id, run.id)
            return run.id

        return str(w.call(start))

    def agent_spec(self, agent_id: str) -> RunSpec:
        """`compose_child=True` with the Pair author context whose task is
        the parent (until Task 6's real `_spec`)."""
        run_id = self._run_of(agent_id)
        spec = next(
            s for s, _ in reversed(self.w.fake("claude").started) if s.run_id == run_id
        )
        parent = self.w.call(records.agent, self.w.core, agent_id).task_id
        ctx = PairContext(
            task_id=parent, repo_slug=m4_harness.SLUG, default_branch="main",
            pr_number=None, cwd=spec.cwd, scratch=(),
        )  # fmt: skip
        return dataclasses.replace(
            spec, compose_child=True, pair_role="author", pair=ctx
        )

    def _options(self, agent_id: str) -> Any:
        """The real ClaudeRuntime's options for the agent's spec (a capturing
        client: no CLI ever starts)."""
        cache = self.__dict__.setdefault("_claude_options", {})
        if agent_id in cache:
            return cache[agent_id]
        from switchboard.runtimes.claude import ClaudeRuntime
        from tests.e2e.m4s_harness import CapturingClient

        clients: list[CapturingClient] = []

        def capture(options: Any) -> CapturingClient:
            clients.append(CapturingClient(options))
            return clients[-1]

        spec = self.agent_spec(agent_id)
        rt = ClaudeRuntime.for_config(self.w.config, client_factory=capture)
        rt.callbacks = self.w.manager
        self.w.call(rt.start, spec, "brief")
        cache[agent_id] = clients[-1].options
        return cache[agent_id]

    def try_push(self, agent_id: str, command: str) -> str:
        """The agent runs `command` in Bash (`$task`: its parent task): the
        hook's answer, then (unless it denied) can_use_tool's, as the CLI
        asks them. "deny" or "allow" ("ask" never for a publish)."""
        from claude_agent_sdk import PermissionResultDeny, ToolPermissionContext

        parent = self.w.call(records.agent, self.w.core, agent_id).task_id
        command = command.replace("$task", parent)
        options = self._options(agent_id)
        tool_input = {"command": command}
        denials = self.__dict__.setdefault("_denials", {})
        for matcher in (options.hooks or {}).get("PreToolUse") or []:
            for hook in matcher.hooks:
                out = self.w.call(
                    hook,
                    {"tool_name": "Bash", "tool_input": tool_input,
                     "hook_event_name": "PreToolUse"},
                    "tu_compose", {"signal": None},
                )  # fmt: skip
                decided = (out or {}).get("hookSpecificOutput") or {}
                if decided.get("permissionDecision") == "deny":
                    denials[agent_id] = decided.get("permissionDecisionReason", "")
                    return "deny"
        ctx = ToolPermissionContext(tool_use_id="tu_compose")
        got = self.w.call(options.can_use_tool, "Bash", tool_input, ctx)
        if isinstance(got, PermissionResultDeny):
            denials[agent_id] = got.message
            return "deny"
        return "allow"

    def last_denial(self, agent_id: str) -> str:
        return str(self.__dict__.get("_denials", {}).get(agent_id, ""))

    # end 031 Task 5


# 031 Task 5: a scripted call's outcome, and the composed tasks the publish
# scenarios start from.
PLAN_PATH = "docs/plans/login.md"
PLAN = "# Add login\n\nThe login page and its session, tested.\n"


@dataclass(frozen=True)
class Outcome:
    refused: bool
    reason: str  # the refusal ("" when it went through)
    status: str  # "pushed", "asked", "nothing to push", "refused", "ok"
    result: Any  # the JSON result, or the text


def outcome(record: dict) -> Outcome:
    """A brain call record (`result`, `is_error`) as an Outcome."""
    text = str(record["result"])
    try:
        parsed: Any = json.loads(text)
    except ValueError:
        parsed = text
    if record.get("is_error"):
        status = "nothing to push" if text.startswith("nothing to push") else "refused"
        return Outcome(True, text, status, parsed)
    status = parsed.get("status", "ok") if isinstance(parsed, dict) else "ok"
    return Outcome(False, "", str(status), parsed)


def approved_task(
    w: ComposeWorld, a: ComposeAgents, *, title: str = "Add login"
) -> tuple[str, str]:
    """A composed task whose build agent committed PLAN at PLAN_PATH, asked
    on the operator's message and approved on Telegram: (task, agent)."""
    t, agent = w.composed_with_build_agent(a, title=title)
    a.commit_plan(agent, PLAN_PATH, PLAN)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[
            (
                "request_plan_approval",
                {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"},
            )
        ],
    )
    assert not got["is_error"], got
    assert w.tap_label(t, "Approve") == "✓ Approve"
    return t, agent


def open_ask(w: ComposeWorld, t: str) -> str:
    """An open ask_operator question on the task; its id."""
    got = w.brain_user_wake(
        f"ask about {t}",
        calls=[("ask_operator", {"task": t, "question": "OAuth or magic link?",
                                 "options": ["OAuth", "Magic link"]})],
    )  # fmt: skip
    assert not got["is_error"], got
    return got["result"].removeprefix("asked: ")


def approved_then_cancelled(w: ComposeWorld, a: ComposeAgents) -> str:
    """approved_task, then the operator's message cancels it (finish)."""
    t, _ = approved_task(w, a)
    got = w.brain_user_wake(
        f"cancel {t}", calls=[("finish", {"task": t, "outcome": "cancelled"})]
    )
    assert not got["is_error"], got
    return t


# end 031 Task 5
