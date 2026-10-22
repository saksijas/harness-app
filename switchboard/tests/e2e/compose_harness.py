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

import copy  # 031 Task 7
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta  # 031 Task 7
from pathlib import Path
from types import SimpleNamespace  # 031 Task 4
from typing import Any, NamedTuple

import yaml  # 031 Task 6

from switchboard.compose import (
    admit,
    records,
    wakes,  # 031 Task 7
)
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
from switchboard.workflow import records as wrecords  # 031 Task 3
from tests.e2e import m4_harness
from tests.e2e.m4_harness import ScriptedBrain, commit_files, git
from tests.e2e.m4l_harness import LinearWorld  # 031 Task 13
from tests.e2e.m4r_harness import M4RAgents, M4RWorld
from tests.e2e.p2b_harness import OPERATOR as GH_OPERATOR  # 031 Task 13
from tests.e2e.p2b_harness import IssuesWorld  # 031 Task 13
from tests.e2e.p5a_harness import ImproveWorld  # 031 Task 13

REPO = "app"
_TASK_ID = re.compile(r"\bt_[0-9a-f]{12}\b")
_PLACEHOLDER = re.compile(r"\$agent:(\d+)|\$task\b")
# 031 Task 4: a named ref (`$other`, `$other_agent`), from `compose_named`;
# a name the world does not hold is left for _PLACEHOLDER (`$task`, `$agent`).
_NAMED = re.compile(r"\$[a-z][a-z_]*")
# end 031 Task 4
# 031 Task 7: a compose wake's kind, the head of its task_event line
_REASON = re.compile(r"\[task_event\] (compose\.[a-z_]+)\b")
# end 031 Task 7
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
        # 031 Task 7: None for a user session (the chat, or `fresh_user`'s),
        # as ClaudeBrain.session_kind; this brain makes no `ephemeral` twin,
        # so the Orchestrator reuses it for the other wakes
        self.session_kind: str | None = None
        # end 031 Task 7

    async def open(self, session_id: str | None) -> None:
        self._fresh = session_id is None
        self.w.brain_opens.append(session_id)  # 031 Task 9

    # 031 Task 7: the fresh user session (F6), a twin as ClaudeBrain's: its
    # own state, the same world, tools and WakeContext
    def fresh_user(self) -> "ComposeBrain":
        twin = copy.copy(self)
        twin._fresh, twin._made, twin.session_kind = False, [], None
        return twin

    def connectors_on(self) -> bool:
        """ClaudeBrain.connectors_on's session rule, with connectors listed."""
        return self.session_kind in (None, TASK_WAKE)

    # end 031 Task 7

    def view(self, prompt: str) -> WakeView:
        event = prompt.removeprefix(RETRY_NOTE)
        head = event.split("\n\nStatus snapshot:\n", 1)[0]
        # 031 Task 7: a named user wake's own text ends where Core's context
        # starts; a task wake names its tasks in the WakeContext (agent ids
        # inside a notebook are never `$task`)
        for marker in wakes.USER_SECTIONS:
            head = head.split(f"\n\n{marker}", 1)[0]
        ids = tuple(dict.fromkeys(_TASK_ID.findall(head)))
        if self.tools.wake.kind == TASK_WAKE:
            ids = tuple(self.tools.wake.task_ids)
        # end 031 Task 7
        return WakeView(self.tools.wake.kind, head, ids, prompt)

    async def ask(self, prompt: str) -> BrainReply:
        # 031 Task 8: an attempt that ends in error (`fail_next_asks`),
        # before anything is recorded or called
        if self.w.__dict__.get("_fail_asks", 0) > 0:
            self.w.__dict__["_fail_asks"] -= 1
            return BrainReply(self.session_id, True, "scripted failure")
        # end 031 Task 8
        self.w.brain_prompts.append(prompt)
        self.w.brain_accounts.append(self.account)
        view = self.view(prompt)
        fresh, self._fresh = self._fresh, False
        reason = _REASON.match(prompt.removeprefix(RETRY_NOTE))  # 031 Task 7
        self.w.compose_wakes.append(
            {
                "kind": view.kind,
                "task_ids": list(view.task_ids),
                "prompt": prompt,
                "fresh_session": fresh,
                # 031 Task 7
                "reason": reason[1] if reason else None,
                "message_id": self.tools.wake.message_id,
                "connectors_on": self.connectors_on(),
                # end 031 Task 7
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
        # 031 Task 9: the session id each brain session opened with, oldest
        # first (it survives a restart, as compose_wakes does)
        self.brain_opens: list[str | None] = []
        # end 031 Task 9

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
    # 031 Task 6: `seconds` (a 200-call wake takes longer than 10 s)
    def brain_task_wake(
        self, task_id: str, calls: list[tuple[str, dict]], *, seconds: float = 10
    ) -> dict:
        # end 031 Task 6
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
                seconds,  # 031 Task 6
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
        # 031 Task 8 fix: mine's agent at work, so a worker wake's end of turn
        # arms Core's wait (only idle agents would raise compose.idle)
        at_work(self, self.seed_agent(mine))
        # end 031 Task 8 fix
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

    # 031 Task 6: reads the state when `state` is None (Task 6's callers)
    def agent_state(self, agent_id: str, state: str | None = None) -> str:
        """An agent row's state, written as Core would (Task 5's callers);
        with no `state`, read."""
        if state is None:
            return str(self.call(records.agent, self.core, agent_id).state)

        def write() -> None:
            with self.core.tx():
                records.set_agent_state_tx(self.core, agent_id, state)

        self.call(write)
        return state

    # end 031 Task 6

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
        """Kept for its callers. 031 Task 6: a no-op; the real
        `RunManager._spec` builds a composed agent's spec from its ceiling
        (`compose_child=True` included)."""

    # end 031 Task 5 correction 1

    def composed_with_build_agent(
        self, a: "ComposeAgents", *, title: str = "Add login"
    ) -> tuple[str, str]:
        """open_composed + a real build agent: (task id, agent id).
        031 Task 6: the REAL `spawn_agent` tool (in a user-message wake, with
        no chat round trip, so the scenarios' own wakes and calls are theirs
        alone), then the agent's first turn ends with no summary, so it is
        idle as the seeded agent was."""
        t = self.open_composed(title, f"{title}, tested")
        # 031 Task 6
        got = self.spawn_quiet(t, "build", "claude")
        assert not got.get("is_error"), got
        agent = json.loads(got["content"][0]["text"])["agent_id"]
        self.add_ref("agents", agent)
        run_id = self.call(records.agent, self.core, agent).run_id
        assert run_id is not None, f"agent {agent} did not start"
        self.call(self.manager.turn_finished, run_id, "")
        self.settle()
        return t, agent
        # end 031 Task 6

    # 031 Task 6: real agents (spawn_agent, message_agent, stop_agent), the
    # capacity config, and what the runs got.
    def config_capacity(
        self, *, max_concurrent_runs: int, accounts: dict[str, list[tuple[str, int]]]
    ) -> None:
        """Before start: the run slots and the accounts, {provider: [(alias,
        max_runs)]}, each with its own config dir."""
        self.edit_settings(max_concurrent_runs=max_concurrent_runs)
        root = self.tmp / "accounts"
        rows = []
        for provider, pairs in accounts.items():
            for alias, max_runs in pairs:
                (root / alias).mkdir(parents=True, exist_ok=True)
                rows.append(
                    {"alias": alias, "provider": provider, "max_runs": max_runs,
                     "config_dir": str(root / alias)}
                )  # fmt: skip
        (self.cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": rows}))

    def tool_call(
        self, name: str, args: dict, *, kind: str = "user_message"
    ) -> dict:
        """One call of the real orchestrator tool `name` in a wake of `kind`
        (no chat round trip); its record (`tool`, `args`, `result`,
        `is_error`), as `brain_calls` keeps it."""
        assert self.brain is not None
        brain = self.brain

        async def go() -> None:
            with brain.tools.in_wake(kind):
                await brain.call(name, args)

        self.call(go)
        return self.brain_calls[-1]

    def spawn_quiet(self, task_id: str, capability: str, runtime: str) -> dict:
        """The real `spawn_agent` tool in a user-message wake, kept out of
        `brain_calls` (composed_with_build_agent's scenarios count them)."""
        assert self.brain is not None
        tools = self.brain.tools
        args = {"task": task_id, "brief": f"{capability} for {task_id}",
                "runtime": runtime, "capability": capability}  # fmt: skip

        async def go() -> dict:
            with tools.in_wake("user_message"):
                return await tools.spawn_agent(args)

        return self.call(go)

    def spawn_raw(
        self,
        task_id: str,
        capability: str,
        runtime: str,
        *,
        brief: str | None = None,
        kind: str = "user_message",
        **extra: Any,
    ) -> dict:
        """`spawn_agent` (see tool_call); a spawned agent joins the refs."""
        args = {
            "task": task_id,
            "brief": brief if brief is not None else f"{capability} the login",
            "runtime": runtime,
            "capability": capability,
            **extra,
        }
        got = self.tool_call("spawn_agent", args, kind=kind)
        if not got["is_error"]:
            self.add_ref("agents", json.loads(got["result"])["agent_id"])
        return got

    def spawn(
        self, task_id: str, capability: str = "build", runtime: str = "claude",
        **kw: Any,
    ) -> str:  # fmt: skip
        got = self.spawn_raw(task_id, capability, runtime, **kw)
        assert not got["is_error"], got
        self.settle()
        return str(json.loads(got["result"])["agent_id"])

    def agent(self, agent_id: str) -> Any:
        return self.call(records.agent, self.core, agent_id)

    def run_counts(self) -> SimpleNamespace:
        """Runs holding a slot now (starting, running, waiting): how many,
        per account; and the agents still queued."""
        live = self.rows(
            "SELECT account, COUNT(*) AS n FROM runs WHERE status IN"
            " ('starting', 'running', 'waiting') GROUP BY account"
        )
        per = {r["account"]: r["n"] for r in live}
        queued = self.rows("SELECT agent_id FROM compose_agents WHERE state = 'queued'")
        return SimpleNamespace(
            live=sum(per.values()), per_account=per, queued=len(queued)
        )

    def finish_runs(self, n: int) -> list[str]:
        """The first `n` running agents (in start order) end their turn, as
        their runtime reports it (each `turn_finished` pumps the queue); the
        agent ids."""
        rows = self.rows(
            "SELECT a.agent_id, r.id AS run_id FROM compose_agents a JOIN runs r"
            " ON r.id = a.run_id WHERE r.status = 'running' ORDER BY r.rowid"
        )[:n]
        for row in rows:
            self.call(self.manager.turn_finished, row["run_id"], "finished")
        self.settle()
        return [r["agent_id"] for r in rows]

    def started_order(self, runtime: str | None = None) -> list[str]:
        """Agents (of `runtime`) in the order their runs started."""
        rows = self.rows(
            "SELECT a.agent_id, a.runtime FROM compose_agents a JOIN runs r"
            " ON r.task_id = a.agent_id ORDER BY r.rowid"
        )
        got = [r["agent_id"] for r in rows if runtime in (None, r["runtime"])]
        return list(dict.fromkeys(got))

    def spawn_order(self, runtime: str | None = None) -> list[str]:
        """Agents (of `runtime`) in the order they were spawned."""
        rows = self.rows("SELECT agent_id, runtime FROM compose_agents ORDER BY rowid")
        return [r["agent_id"] for r in rows if runtime in (None, r["runtime"])]

    # end 031 Task 6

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

    # 031 Task 9
    def brain_open_calls(self) -> list[str | None]:
        """The session id each orchestrator session was opened with (None:
        a fresh one), oldest first."""
        return list(self.brain_opens)

    # end 031 Task 9

    def brain_wakes(self) -> list[dict]:
        """Per orchestrator wake: kind, task_ids, prompt, fresh_session.
        031 Task 7: and its compose `reason` (None: not a compose wake), the
        WakeContext's `message_id` and the session's `connectors_on`."""
        return list(self.compose_wakes)

    # 031 Task 7: the operator's message with the brain's calls for it, the
    # compose wakes delivered, and what the agents' runtimes got.
    def chat(self, text: str, brain_calls: list[tuple[str, dict]] | None = None) -> str:
        """World.chat; with `brain_calls`, the brain makes them (through the
        real tools) in that message's wake, and they are waited for."""
        if not brain_calls:
            return super().chat(text)
        rule = Rule(lambda v: v.kind == "user_message" and text in v.text, brain_calls)
        before = len(self.brain_calls)
        self.compose_script.append(rule)
        try:
            msg = super().chat(text)
            self.wait(
                lambda: len(self.brain_calls) >= before + len(brain_calls),
                f"the {len(brain_calls)} calls of the wake on {text!r}",
            )
        finally:
            self.compose_script.remove(rule)
        self.settle()
        return msg

    def settle_wakes(self, seconds: float = 10) -> None:
        """Every compose wake submitted so far (`compose.wake` events) has
        reached the brain, and the engine's work has settled."""
        self.settle()

        def done() -> bool:
            sent = len(self.events(kind="compose.wake"))
            got = sum(1 for x in self.compose_wakes if x["reason"])
            return got >= sent

        self.wait(done, "the compose wakes", seconds)
        self.settle()

    def interrupted_runs(self) -> set[str]:
        """The agents whose current run a runtime was told to interrupt."""
        fakes = self.runtimes.values()
        runs = {r for rt in fakes for r in getattr(rt, "interrupted", [])}
        rows = self.rows("SELECT agent_id, run_id FROM compose_agents")
        return {r["agent_id"] for r in rows if r["run_id"] in runs}

    def sent_texts(self, agent_id: str) -> list[str]:
        """The texts the agent's runtime was sent on its current run."""
        ag = self.agent(agent_id)
        return [t for r, t, _ in self.fake(ag.runtime).sent if r == ag.run_id]

    # end 031 Task 7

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
        # 031 Task 7
        """The agent's current turn ends with `summary`, as its runtime
        reports it (the real RunManager.turn_finished)."""
        run_id = self._run_of(agent_id)
        self.w.call(self.w.manager.turn_finished, run_id, summary)
        self.w.settle()
        # end 031 Task 7

    # 031 Task 6: an agent's own tool calls, as the real runtimes make them
    # (`worker_tools.pair_body` with the compose role, then Core's answer
    # through RunManager.pair_tool).
    def report(self, agent_id: str, text: str) -> str:
        """The agent calls `send_to_peer(text)`; what Core tells it."""
        return self.tool(agent_id, "send_to_peer", {"text": text})

    def verdict(self, agent_id: str, kind: str, text: str = "") -> str:
        """A review agent calls `verdict(kind, text)`; what Core tells it."""
        return self.tool(agent_id, "verdict", {"kind": kind, "text": text})

    def tool(self, agent_id: str, name: str, args: dict) -> str:
        from switchboard.runtimes import worker_tools

        run_id = self._run_of(agent_id)
        try:
            body = worker_tools.pair_body(name, "reviewer", args)
        except ValueError as exc:
            return f"invalid {name} call: {exc}"
        return str(self.w.call(self.w.manager.pair_tool, run_id, name, body))

    def request_permission(self, agent_id: str, request: str) -> dict:
        """The agent asks for `Tool(input)` (`Bash(curl example.com)`) as its
        runtime would: Claude through the REAL ClaudeRuntime's can_use_tool
        (the world's RunManager as its callbacks), Codex as an approval its
        app-server sends (FakeRuntime.ask, RunManager.question). Its outcome:
        {runtime, decision, message}."""
        from claude_agent_sdk import PermissionResultDeny, ToolPermissionContext

        tool, _, rest = request.partition("(")
        command = rest.removesuffix(")")
        tool_input = {"command": command} if tool == "Bash" else {"input": command}
        ag = self.w.call(records.agent, self.w.core, agent_id)
        if ag.runtime == "claude":
            options = self._options(agent_id)
            ctx = ToolPermissionContext(tool_use_id="tu_ask")
            got = self.w.call(options.can_use_tool, tool, tool_input, ctx)
            deny = isinstance(got, PermissionResultDeny)
            return {"runtime": "claude", "decision": "deny" if deny else "allow",
                    "message": got.message if deny else ""}  # fmt: skip
        run_id = self._run_of(agent_id)
        fake = self.w.fake("codex")
        body = {"tool": tool, "input": tool_input, "title": f"Run {command}"}

        async def ask() -> dict:
            return await fake.ask(run_id, "permission", body)

        answer = self.w.call(ask)
        return {"runtime": "codex", "decision": "allow" if answer.get("allow") else
                "deny", "message": str(answer.get("message", ""))}  # fmt: skip

    # end 031 Task 6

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
    # 031 Task 6: the agent's real run and spec (RunManager._spec)
    def _run_of(self, agent_id: str) -> str:
        """The agent's current run (`compose_agents.run_id`), started now
        (as the queue would) for an agent that has none: a seeded one."""
        w = self.w
        ag = w.call(records.agent, w.core, agent_id)
        if ag.run_id:
            return ag.run_id

        async def start() -> str:
            run = await w.manager.start_task(agent_id, runtime=ag.runtime)
            assert run is not None, f"agent {agent_id} did not start"
            return run.id

        return str(w.call(start))

    def agent_spec(self, agent_id: str) -> RunSpec:
        """The spec the fake runtime started the agent's current run with:
        the one RunManager._spec built from the agent's ceiling."""
        run_id = self._run_of(agent_id)
        runtime = self.w.call(records.agent, self.w.core, agent_id).runtime
        fake = self.w.fake(runtime)
        return next(
            s for s, _ in reversed([*fake.started, *fake.resumed]) if s.run_id == run_id
        )

    # end 031 Task 6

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

    # 031 Task 8
    def spend(self, agent_id: str, *, usd: float) -> None:
        """The agent's runtime reports `usd` more spent on its current run,
        as a running total of its own segment (the real usage callback, so
        `usage.record` writes the child's own rows)."""
        from switchboard.runtimes.base import UsageSample

        totals = self.__dict__.setdefault("_spent", {})
        seq, total = totals.get(agent_id, (0, 0.0))
        seq, total = seq + 1, round(total + usd, 4)
        totals[agent_id] = (seq, total)
        sample = UsageSample(f"seg-{agent_id}", seq, "running_total", cost_usd=total)
        self.report_usage(self._run_of(agent_id), sample)
        self.w.settle()

    # end 031 Task 8

    # 031 Task 10
    def write_note(self, agent_id: str, relpath: str, text: str) -> Path:
        """The agent writes `text` at `relpath` in its worktree (uncommitted,
        as an agent's notes under .switchboard/ are)."""
        path = self._worktree(agent_id) / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    # end 031 Task 10


# 031 Task 5: a scripted call's outcome, and the composed tasks the publish
# scenarios start from.
PLAN_PATH = "docs/plans/login.md"
PLAN = "# Add login\n\nThe login page and its session, tested.\n"
APPROVED_TEXT = "The plan is approved: build it."  # 031 Task 8 fix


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
    # 031 Task 8 fix: the Approve answer's wake does what a real orchestrator
    # would (it tells the agent to build), so the agent is at work and Core
    # arms its wait, rather than the idle task raising compose.idle
    before = len(w.brain_calls)
    go = acts_on_answers(w, t, agent)
    try:
        assert w.tap_label(t, "Approve") == "✓ Approve"
        w.wait(lambda: len(w.brain_calls) > before, "the Approve wake's message")
        settle_orchestrator(w)
    finally:
        w.compose_script.remove(go)
    # end 031 Task 8 fix
    return t, agent


# 031 Task 8 fix: a turn that leaves only idle agents raises compose.idle, so
# a scenario about something else has its orchestrator act as a real one
# would: answers are passed on to the agent, a seeded agent is put to work.
def acts_on_answers(
    w: ComposeWorld, t: str, agent: str, text: str = APPROVED_TEXT
) -> Rule:
    """The orchestrator's script: each answer's wake about `t` (all but
    Stop) messages `agent` with `text`, so it is at work and the end of the
    turn arms Core's wait. Appended to the script; the rule, to remove."""

    def match(v: WakeView) -> bool:
        first = v.text.split("\n", 1)[0]
        return (
            v.kind == TASK_WAKE
            and t in v.task_ids
            and "compose.answered" in first
            and not first.endswith(": stop")
        )

    rule = Rule(match, [("message_agent", {"agent_id": agent, "text": text})])
    w.compose_script.append(rule)
    return rule


def at_work(w: ComposeWorld, agent: str) -> None:
    """A seeded agent's run starts, as the queue would start it: `running`."""
    w.agents._run_of(agent)
    w.settle()
    assert w.agent_state(agent) == "running", agent


# end 031 Task 8 fix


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


# 031 Task 6: what a spawned agent's run got (Review Focus 3, B-R8), read
# from the spec RunManager._spec built and the real runtimes.
def captured_spec(w: ComposeWorld, agent_id: str) -> SimpleNamespace:
    """The agent's RunSpec fields plus what they amount to: `cwd_branch`
    (the cwd's checked-out branch, "HEAD" when detached, None for no git),
    `codex_sandbox` (CodexRuntime._turn_params' sandboxPolicy),
    `network_hosts` (the model hosts plus the Bash sandbox's domains,
    egress.egress_for_run), `repo_paths_readable` (policy.decide on a Read
    of the repo's README), `cwd_kind`, `claude_env` (031 Task 10)."""
    from switchboard.egress import render
    from switchboard.runtimes import egress, policy
    from switchboard.runtimes.codex import CodexRuntime

    spec = w.agents.agent_spec(agent_id)
    repo = w.config.repo(REPO)
    branch = None
    if (spec.cwd / ".git").exists():
        branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=spec.cwd)
    # 031 Task 10: the plan the runtime's own egress_for_run picks (R-A: a
    # composed build agent gets no author hosts)
    import asyncio

    plan = asyncio.run(egress.egress_for_run(egress.RunEgress(w.config), None, spec))
    assert plan is not None
    # end 031 Task 10
    read = policy.decide(
        "Read", {"file_path": str(repo.path / "README.md")}, spec.cwd,
        spec.auto_allow_commands, spec.capability, allowed_tools=spec.tools,
        pair=spec.pair, scratch=spec.scratch_dirs, compose_child=spec.compose_child,
    )  # fmt: skip
    facts = {f: getattr(spec, f) for f in RunSpec.__dataclass_fields__}
    return SimpleNamespace(
        **facts,
        cwd_branch=branch,
        codex_sandbox=CodexRuntime._turn_params(spec, "th", "x")["sandboxPolicy"],
        network_hosts=tuple(
            sorted({*render.model_hosts(w.config), *plan.sandbox_domains})
        ),
        repo_paths_readable=read.kind == "allow",
        cwd_kind=spec.compose.cwd_kind if spec.compose is not None else None,
        # 031 Task 10: the env the real ClaudeRuntime gives the CLI (R-A: no
        # GH_CONFIG_DIR, no gh credential helper); None on Codex
        claude_env=dict(w.agents._options(agent_id).env or {})
        if spec.runtime == "claude"
        else None,
        # end 031 Task 10
    )


def served_worker_tools(w: ComposeWorld, agent_id: str) -> set[str]:
    """The `switchboard_worker` tools the agent's REAL runtime serves for
    its spec: Claude's in-process server (tools/list), Codex's thread/start
    `dynamicTools` (the scripted app-server)."""

    spec = w.agents.agent_spec(agent_id)
    if spec.runtime == "claude":
        server = w.agents._options(agent_id).mcp_servers.get("switchboard_worker")
        if server is None:
            return set()

        async def names() -> set[str]:
            entry = server["instance"].get_request_handler("tools/list")
            res = await entry.handler(None, None)
            return {t.name for t in res.tools}

        return set(w.call(names))
    start = codex_thread_start(w, agent_id)
    return {t["name"] for t in start.get("dynamicTools") or []}


def codex_probe(
    w: ComposeWorld, agent_id: str, turn: list[dict] | None = None
) -> SimpleNamespace:
    """The REAL CodexRuntime against the scripted app-server, opened with the
    agent's spec (its compose fields on the probe's own paths): what it sent
    on thread/start and turn/start, its replies, and every question its
    callbacks were asked."""
    import asyncio
    import dataclasses

    from tests.test_codex_runtime import Callbacks, make, settle

    class Probe(Callbacks):
        async def pair_tool(self, run_id: str, name: str, body: dict) -> str:
            return f"core:{name}"

        async def record_runtime_event(self, run_id: str, kind: str, data: dict):
            self.events.append(("runtime_event", kind, data))

    spec = w.agents.agent_spec(agent_id)
    base = w.tmp / "codex_probe" / agent_id
    base.mkdir(parents=True, exist_ok=True)
    script = {"turns": [[*(turn or []), {"complete": {"status": "completed"}}]]}
    fake, rt, _, probe_spec = make(base, script)
    cb = Probe()
    rt.callbacks = cb
    probe_spec = dataclasses.replace(
        probe_spec, compose=spec.compose, compose_child=spec.compose_child,
        capability=spec.capability, pair_role=spec.pair_role, pair=spec.pair,
        yolo=spec.yolo, tools=spec.tools, connectors=spec.connectors,
    )  # fmt: skip

    async def go() -> None:
        await rt.start(probe_spec, "go")
        await settle(cb, "finished")
        await rt.close(probe_spec.run_id)

    asyncio.run(go())
    [start] = fake.received("thread/start")
    turns = fake.received("turn/start")
    replies = {r["reply"]: r["message"] for r in fake.records() if "reply" in r}
    return SimpleNamespace(
        start=start, turn=turns[0] if turns else {}, replies=replies,
        questions=cb.kinds("question"),
    )  # fmt: skip


def codex_thread_start(w: ComposeWorld, agent_id: str) -> dict:
    return codex_probe(w, agent_id).start


# end 031 Task 6


# 031 Task 7: wake routing's vocabulary: arming a wait, the compose wakes
# recorded (`compose.wake` task events), tasks with running agents, and the
# invariant events each driven through the REAL paths (the runtime policy,
# RunManager.failed, the heartbeat, run_recovery).
LIMIT = "You've hit your usage limit."  # no reset time in it


def arm(w: ComposeWorld, t: str, until: str, timeout: int | None = None) -> dict:
    """The real `wait_for` tool on the operator's message; its record."""
    args: dict[str, Any] = {"task": t, "until": until}
    if timeout is not None:
        args["timeout"] = timeout
    return w.tool_call("wait_for", args)


def kinds(w: ComposeWorld, t: str | None = None) -> list[str]:
    """The compose wakes submitted (for task `t`), oldest first."""
    return [
        str(e["wake_kind"])
        for e in w.events(kind="compose.wake")
        if t is None or e["subject_id"] == t
    ]


def task_wakes(w: ComposeWorld, t: str) -> int:
    return len(kinds(w, t))


def agent_of(w: ComposeWorld, t: str) -> str:
    """The task's first agent."""
    return w.call(records.agents, w.core, t)[0].agent_id


def _title(w: ComposeWorld) -> str:
    w.__dict__["_t7_n"] = w.__dict__.get("_t7_n", 0) + 1
    return f"Wakes {w.__dict__['_t7_n']}"


def two_composed_tasks_with_agents(
    w: ComposeWorld, a: ComposeAgents
) -> tuple[str, str]:
    """Two composed tasks, each with one build agent whose first turn is
    still running."""
    return tuple(  # type: ignore[return-value]
        task_with_n_agents(w, 1)[0] for _ in range(2)
    )


def task_with_two_agents(
    w: ComposeWorld, a: ComposeAgents
) -> tuple[str, tuple[str, str]]:
    """A composed task with two build agents, both running their first turn."""
    t, agents = task_with_n_agents(w, 2)
    return t, (agents[0], agents[1])


def task_with_n_agents(w: ComposeWorld, n: int) -> tuple[str, list[str]]:
    title = _title(w)
    t = w.open_composed(title, f"{title}, tested")
    agents = [w.spawn(t) for _ in range(n)]
    for agent in agents:
        run = w.call(w.core.get_run, w.agent(agent).run_id)
        assert run.status == "running", (agent, run.status)
    return t, agents


def _wake_after(w: ComposeWorld, before: int, what: str) -> None:
    w.wait(lambda: len(w.events(kind="compose.wake")) > before, what)
    w.settle_wakes()


def deny_push(w: ComposeWorld, a: ComposeAgents, agent: str) -> None:
    """The agent's own `git push`, denied by the real ClaudeRuntime policy."""
    before = len(w.events(kind="compose.wake"))
    assert a.try_push(agent, "git push origin HEAD:refs/heads/sb/$task") == "deny"
    _wake_after(w, before, "the push_denied wake")


def crash_twice(w: ComposeWorld, t: str) -> str:
    """A new agent of `t` crashes mid-turn, is resumed once, and crashes
    again; its id."""
    agent = w.spawn(t)
    run_id = w.agent(agent).run_id
    before = len(w.events(kind="compose.wake"))
    w.call(w.manager.failed, run_id, "crash", "ClosedResourceError()")
    w.settle()
    assert w.call(w.core.get_run, run_id).status == "running"
    assert len(w.events(kind="compose.wake")) == before  # the first: quiet
    w.clock.advance(timedelta(minutes=1))
    w.call(w.manager.failed, w.agent(agent).run_id, "crash", "ClosedResourceError()")
    _wake_after(w, before, "the crash wake")
    return agent


def stall_twice(w: ComposeWorld, t: str) -> str:
    """A new agent of `t` hangs: the heartbeat restarts it quietly, then it
    hangs again; its id."""
    agent = w.spawn(t)
    run_id = w.agent(agent).run_id
    before = len(w.events(kind="compose.wake"))
    w.agents.hang(run_id)
    w.tick_until("silent", limit_minutes=25)
    assert len(w.events(kind="compose.wake")) == before  # the first: quiet
    w.agents.session_started(run_id, "sess-stall-2")
    w.agents.hang(run_id)
    w.tick_until("silent", limit_minutes=25)
    _wake_after(w, before, "the stall wake")
    return agent


def no_account_to_move(w: ComposeWorld, t: str) -> str:
    """A new agent of `t`, pinned to a free Claude account (so it may move
    to no other; the orchestrator keeps the other account), hits a usage
    limit with a known reset: run_recovery's quiet wait; its id."""
    live = w.rows(
        "SELECT account, COUNT(*) AS n FROM runs WHERE status IN"
        " ('starting', 'running', 'waiting', 'idle') GROUP BY account"
    )
    busy = {r["account"]: r["n"] for r in live}
    aliases = [a.alias for a in w.config.accounts if a.provider == "claude"]
    alias = min(aliases, key=lambda a: (busy.get(a, 0), a))
    agent = w.spawn(t, account=alias)
    run = w.call(w.core.get_run, w.agent(agent).run_id)
    assert run.account == alias and run.status == "running", run
    before = len(w.events(kind="compose.wake"))
    reset = int((w.clock.now + timedelta(hours=1)).timestamp())
    w.call(w.manager.failed, run.id, "rate_limit", f"usage limit reached|{reset}")
    _wake_after(w, before, "the agent_waiting wake")
    return agent


def quiet_move(w: ComposeWorld, agent: str) -> None:
    """The agent hits a usage limit while another account is free: Core moves
    its session there by itself (`run.account_moved`)."""
    run = w.call(w.core.get_run, w.agent(agent).run_id)
    home = next(a.config_dir for a in w.config.accounts if a.alias == run.account)
    sid = "11111111-2222-4333-8444-555555555555"
    project = home / "projects" / "-wt-app"
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user","message":"hi"}\n')
    w.call(w.manager.session_started, run.id, sid)
    w.call(w.manager.failed, run.id, "rate_limit", LIMIT)
    w.settle()
    moved = w.call(w.core.get_run, run.id)
    assert moved.account != run.account and moved.status == "running", moved


# end 031 Task 7


# 031 Task 8: turns, the end-of-turn rule and budgets (Review Focus 5): the
# orchestrator's queue drained, worker wakes in bulk, a task's state, its
# rolled-up spend and the budget tick.
def fail_next_asks(w: ComposeWorld, n: int) -> None:
    """The brain's next `n` attempts end in error (BrainReply.is_error)."""
    w.__dict__["_fail_asks"] = n


def settle_orchestrator(w: ComposeWorld, seconds: float = 20) -> None:
    """Every wake submitted so far has run to its end (end-of-turn
    included): the queue is empty and no turn is in flight; then the
    engine's work settles."""
    from switchboard.core import restart

    orch = w.app.state.orchestrator

    def idle() -> bool:
        return orch.queue.empty() and not restart._IN_FLIGHT.get(restart.ORCH_TURN)

    w.wait(lambda: w.call(idle), "the orchestrator's queue", seconds)
    w.settle()


def task_wake(
    w: ComposeWorld, t: str, calls: list[tuple[str, dict]] | None = None
) -> list[dict]:
    """One worker (task_event) wake about `t`, as Task 7's routing submits
    it, in which the brain makes `calls`; their records, after the turn
    ended."""
    before = len(w.brain_calls)
    if calls:
        rule = Rule(lambda v: v.kind == TASK_WAKE and t in v.task_ids, calls)
        w.compose_script.append(rule)
    try:
        event = WakeEvent(TASK_WAKE, f"task {t}: worker wake", task_ids=(t,))
        w.call(w.app.state.orchestrator.submit, event)
        settle_orchestrator(w)
    finally:
        if calls:
            w.compose_script.remove(rule)
    return w.brain_calls[before:]


def burn_turns(w: ComposeWorld, t: str, n: int) -> None:
    """`n` worker wakes about `t` in which the brain calls nothing (unless
    the scenario's own script matches them)."""
    orch = w.app.state.orchestrator
    for i in range(n):
        event = WakeEvent(TASK_WAKE, f"task {t}: burn {i + 1}", task_ids=(t,))
        w.call(orch.submit, event)
    settle_orchestrator(w, seconds=60)


def fresh_task(w: ComposeWorld, agents: int = 0) -> tuple[str, list[str]]:
    """A composed task the operator started, with `agents` running build
    agents (spawned on the operator's message, no orchestrator turn)."""
    w.__dict__["_t8_n"] = w.__dict__.get("_t8_n", 0) + 1
    title = f"Caps {w.__dict__['_t8_n']}"
    t = w.open_composed(title, f"{title}, tested")
    return t, [w.spawn(t) for _ in range(agents)]


def state(w: ComposeWorld, t: str) -> SimpleNamespace:
    """The task as Review Focus 5 reads it: its armed wait (who armed it),
    its open interrupts (their kinds), finished, turns and cap."""
    c = w.call(records.get, w.core, t)
    wait = w.call(records.armed_wait, w.core, t)
    opened = w.interrupts(t, open_only=True)
    return SimpleNamespace(
        armed_wait=None if wait is None else wait.armed_by,
        open_interrupts=len(opened),
        open_kinds=[i["event_kind"] for i in opened],
        finished=c.finished_outcome is not None,
        turns=c.turns,
        turn_cap=c.turn_cap,
    )


def task_spend(w: ComposeWorld, t: str) -> float:
    """The task's cost toward its budget (its composed children's included)."""
    from switchboard.core import usage

    b = w.call(usage.budget, w.core, t, w.config.settings.budget)
    return round(b.cost_usd, 4)


def tick_budgets(w: ComposeWorld) -> None:
    """One daemon tick (agent time, then the budget check), settled."""
    w.tick(seconds=30)
    w.settle()


# end 031 Task 8


# 031 Task 9: restarts (B-R18, F16): a mark before the daemon stops, what
# came after it (the runs RunManager resumed, the compose wakes), and the
# four tasks of Review Focus 5's restart.
@dataclass(frozen=True)
class Mark:
    event_id: int  # the last event before the mark
    prompts: int  # len(prompt_log)
    wakes: int  # len(compose_wakes)
    calls: int  # len(brain_calls)


def mark(w: ComposeWorld) -> Mark:
    return Mark(
        w._last_event_id(), len(w.prompt_log), len(w.compose_wakes), len(w.brain_calls)
    )


def restart(w: ComposeWorld) -> Mark:
    """The daemon restarts (World.restart: same state dir, a new app and
    brain), then every wake its boot submitted has run; the mark taken just
    before it stopped."""
    before = mark(w)
    w.restart()
    settle_orchestrator(w)
    return before


def runs_resumed(w: ComposeWorld, since: Mark) -> list[str]:
    """The runs a runtime was asked to resume (`prompt_log`) after `since`."""
    return [p["run_id"] for p in w.prompt_log[since.prompts :] if p["how"] == "resume"]


def wakes_since(w: ComposeWorld, since: Mark, t: str | None = None) -> list[str]:
    """The compose wakes submitted (for task `t`) after `since`."""
    rows = w.rows(
        "SELECT subject_id, data_json FROM events WHERE kind = ? AND id > ?"
        " ORDER BY id",
        wakes.WAKE_EVENT,
        since.event_id,
    )
    return [
        str(json.loads(r["data_json"])["wake_kind"])
        for r in rows
        if t is None or r["subject_id"] == t
    ]


def resume_wakes(w: ComposeWorld, since: Mark) -> list[str]:
    """The tasks given a `compose.resume` wake after `since`, in order."""
    rows = w.rows(
        "SELECT subject_id, data_json FROM events WHERE kind = ? AND id > ?"
        " ORDER BY id",
        wakes.WAKE_EVENT,
        since.event_id,
    )
    return [
        r["subject_id"]
        for r in rows
        if json.loads(r["data_json"])["wake_kind"] == "compose.resume"
    ]


def four_tasks(w: ComposeWorld, a: ComposeAgents) -> SimpleNamespace:
    """`waiting`: a running agent and the orchestrator's wait_for(all_idle,
    3600); `idle_task`: admitted, never woken, no agent, nothing armed;
    `asking`: an open ask_operator question; `finished`: finish(cancelled),
    completed."""
    waiting, (agent,) = task_with_n_agents(w, 1)
    armed = arm(w, waiting, "all_idle", 3600)
    assert not armed["is_error"], armed
    idle_task = w.open_composed("Never woken", "Never woken, tested")
    asking = w.open_composed("Asking", "Asking, tested")
    open_ask(w, asking)
    finished = w.open_composed("Finished", "Finished, tested")
    done = w.brain_user_wake(
        f"cancel {finished}",
        calls=[("finish", {"task": finished, "outcome": "cancelled"})],
    )
    assert not done["is_error"], done
    w.wait(lambda: w.task(finished)["status"] == "cancelled", "the finish")
    settle_orchestrator(w)
    return SimpleNamespace(
        waiting=waiting, agent=agent, idle_task=idle_task, asking=asking,
        finished=finished,
    )  # fmt: skip


# end 031 Task 9


# 031 Task 13: intake sources admit composed tasks (B-R22). ComposeWorld mixed
# with the GitHub issues, Linear and Improve worlds (M4RLinearWorld's
# precedent), `compose.intake` written before the daemon is built.
#
# More ways a mixed world could lie:
# 6. the settings are applied after the build, so intake reads as off (each
#    world writes `compose` in __init__, before `start`);
# 7. a poll that never ran, so "no task" reads as a refusal (`label_issue`
#    polls and settles, and the scenarios assert the issue row's state);
# 8. a second world's `start` override dropped by the MRO (each mixed world
#    is checked in its scenario: the issues job, the Linear transport, the
#    improve jobs are there).
ISSUE_LABEL = "switchboard"


class ComposeIssuesWorld(ComposeWorld, IssuesWorld):
    """ComposeWorld with GitHub issues on (IssuesWorld's fake and passes);
    MRO: ComposeWorld, IssuesWorld, P2World, M4RWorld, World."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        enabled: bool = True,
        intake: bool = True,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, enabled=enabled, **kw)
        self.edit_settings(compose={"enabled": enabled, "intake": intake})


class ComposeLinearWorld(ComposeWorld, LinearWorld):
    """ComposeWorld with Linear on (LinearWorld's fake, `poll`, `pump`);
    MRO: ComposeWorld, M4RWorld, LinearWorld, World."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        enabled: bool = True,
        intake: bool = True,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, enabled=enabled, **kw)
        self.edit_settings(compose={"enabled": enabled, "intake": intake})


class ComposeImproveWorld(ComposeWorld, ImproveWorld):
    """ComposeWorld with Improve on (findings, the improve jobs);
    MRO: ComposeWorld, ImproveWorld, M4RWorld, World."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        enabled: bool = True,
        intake: bool = True,
        **kw: Any,
    ) -> None:
        super().__init__(tmp_path, monkeypatch, enabled=enabled, **kw)
        self.edit_settings(compose={"enabled": enabled, "intake": intake})

    def add_finding(self, fingerprint: str, title: str, detail: str) -> str:
        """One `new` `script` finding from the miner; its id."""
        from switchboard.improve import store

        def write() -> str:
            with self.core.tx():
                return store.upsert_finding_tx(
                    self.core.conn, source="miner", kind="script",
                    fingerprint=fingerprint, title=title, summary="s",
                    detail_md=detail, evidence={}, now=self.clock(),
                )[0]  # fmt: skip

        return self.call(write)


def label_issue(
    w: ComposeIssuesWorld,
    number: int,
    *,
    actor: str | None = None,
    title: str | None = None,
    body: str = "",
) -> None:
    """Issue #number assigned to the operator and labelled `switchboard` by
    `actor` (the operator when omitted), then one poll, settled."""
    w.add_label_event(m4_harness.SLUG, number, actor=actor)
    w.set_issue(
        m4_harness.SLUG, number, title=title or f"Issue {number}", body=body,
        labels=[ISSUE_LABEL], assignees=[{"login": GH_OPERATOR}],
    )  # fmt: skip
    w.issues_poll()
    w.settle()


def issue_comments(w: ComposeIssuesWorld, number: int) -> list[str]:
    """The issue's comments as the gh fake has them, oldest first."""
    issues = w.gh_state().get("issues", {})
    row = issues.get(f"{m4_harness.SLUG}#{number}") or {"comments": []}
    return [str(c["body"]) for c in row["comments"]]


def composes_on_resume(w: ComposeWorld) -> Rule:
    """The orchestrator's script: each `compose.resume` wake spawns one build
    agent on its task (B: compose it from the goal), so the turn ends with
    an agent at work rather than the idle question. Appended; the rule."""

    def match(v: WakeView) -> bool:
        reason = _REASON.match(v.text)
        return v.kind == TASK_WAKE and bool(reason) and reason[1] == "compose.resume"

    spawn = {"task": "$task", "brief": "build it", "runtime": "claude",
             "capability": "build"}  # fmt: skip
    rule = Rule(match, [("spawn_agent", spawn)])
    w.compose_script.append(rule)
    return rule


def publish_pr(w: ComposeWorld, t: str) -> dict:
    """The composed task `t` (its agent at work, `composes_on_resume`)
    finishes with a PR, all on the operator's messages (B-R25: no plan check
    there): the agent commits, the orchestrator pushes, opens the PR and
    finishes(pr). The PR's row."""
    agent = agent_of(w, t)
    w.agents.commit(agent, {"app/login.py": "def login():\n    return True\n"})
    opened = w.brain_user_wake(
        f"publish {t}",
        calls=[
            ("push_branch", {"task": t, "agent_id": agent}),
            ("open_pr", {"task": t, "title": "Login", "body": "b"}),
        ],
    )
    assert not opened["is_error"], opened
    pr = w.prs()[-1]
    done = w.brain_user_wake(
        f"finish {t}",
        calls=[("finish", {"task": t, "outcome": "pr", "pr_url": pr["url"]})],
    )
    assert done["result"] == "finished: PR verified", done
    w.wait(lambda: w.task(t)["status"] == "done", "the finish")
    settle_orchestrator(w)
    return pr


# end 031 Task 13
