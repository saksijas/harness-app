"""The orchestrator's design-B tools (`ComposeTools`), mixed into
`OrchestratorTools`, whose class body rebinds each handler through its guard
(`note = _guarded(ComposeTools.note)`): the routine-wake refusal, the error
mapping and the `orchestrator.tool` event, as for every other tool.

No module-level import of `orchestrator.tools` here: it imports this module,
so the handlers import its helpers inside their bodies. Each task adds its
group in a fence (`# 031 Task <n>` ... `# end 031 Task <n>`).
"""

import asyncio  # 031 Task 3
import json  # 031 Task 14
import logging  # 031 Task 3 correction
import re  # 091 Task 7
from pathlib import Path  # 031 Task 3
from typing import Any

from switchboard.compose import (
    admit,
    approval,  # 031 Task 3
    notebook,
    publish,  # 031 Task 5
    records,
)
from switchboard.compose import agents as compose_agents  # 031 Task 6
from switchboard.compose import finish as compose_finish  # 031 Task 5
from switchboard.compose import questions as compose_questions  # 031 Task 3
from switchboard.compose import wakes as compose_wakes  # 031 Task 7
from switchboard.config import (  # 031 Task 14
    auto_approve_plan_source,
    repo_auto_approve_plan,
    repo_task_mode,  # 091 Task 7
)
from switchboard.core import mockups  # 031 Task 3

log = logging.getLogger(__name__)  # 031 Task 3 correction

# 031 Task 3: an agent id, ":" and a path of at most approval.PATH_MAX.
PLAN_REF_MAX = 400
# end 031 Task 3
# 031 Task 14
ISSUE_NOTE = "opened; you will be woken to compose it from the issue's goal"
WOKEN_NOTE = "started; you will be woken to compose it from its goal"
# end 031 Task 14
# direct mode
WAIVED_NOTE = (
    "plan waived (direct mode): gather context, note it, build, review and push"
)
# end direct mode
# 091 Task 7: a native task (native/), its own session drives it
NATIVE_REFUSED = (
    "{tool} does not apply: {task} is a native task and its own session "
    "drives it. Use message_agent to tell it something."
)
NATIVE_NOTE = "started: the task's own session takes it from here"
NATIVE_DIRECT_NOTE = "direct mode: the session skips the plan PR and builds"
REVIEWERS_MAX = 10
REVIEWER_RE = re.compile(r"^[A-Za-z0-9-]{1,39}$")
# end 091 Task 7


# 031 Task 14 (review finding): plain open_task's record of the user message
# that opened a task, so a replay of that message finds it (`_opened_for`)
OPENED = "compose.opened"
ALREADY_OPENED = "already opened from this message: the same task"


def _opened_for(core: Any, opened: dict[str, Any]) -> str | None:
    """The task a plain open_task opened for the same message, repo, title
    and target, else None."""
    rows = core.conn.execute(
        "SELECT subject_id, data_json FROM events WHERE subject_type = 'task'"
        " AND kind = ? AND json_extract(data_json, '$.message_id') = ?"
        " ORDER BY id",
        (OPENED, opened["message_id"]),
    ).fetchall()
    for r in rows:
        seen = json.loads(r["data_json"])
        if all(seen.get(k) == v for k, v in opened.items()):
            return str(r["subject_id"])
    return None


# end 031 Task 14


class ComposeTools:
    """Uses `self.core`, `self.manager`, `self.engine` and `self.wake`
    (OrchestratorTools')."""

    core: Any
    manager: Any
    engine: Any  # 031 Task 3
    wake: Any
    _needs_user_message: Any  # 031 Task 4: OrchestratorTools'
    # 031 Task 14: OrchestratorTools' intake sources, lock and fallback
    linear: Any
    github_issues: Any
    _admit_locks: dict[str, Any]
    _linear_fallback: Any
    # end 031 Task 14

    # 091 Task 7
    def _native_task(self, args: Any) -> str | None:
        """The `task` argument when it names a native task, else None."""
        from switchboard.native import store as native_store

        raw = args.get("task") if isinstance(args, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            return None
        task_id = raw.strip()
        return task_id if native_store.for_task(self.core, task_id) else None

    def _native_refusal(self, tool: str, args: Any) -> dict[str, Any] | None:
        """A compose tool on a native task refuses and says why."""
        from switchboard.orchestrator.tools import _error

        if (task_id := self._native_task(args)) is None:
            return None
        return _error(NATIVE_REFUSED.format(tool=tool, task=task_id))

    def _where(self, task_id: str) -> tuple[str | None, int | None]:
        """(branch, pr_number) of a composed or a native task."""
        from switchboard.native import store as native_store

        if native_store.for_task(self.core, task_id) is not None:
            return self.core.get_task(task_id).branch, None
        c = records.get(self.core, task_id)
        return c.branch, c.pr_number

    # end 091 Task 7

    # 031 Task 2: the notebook group. Task 4 scopes both to the wake's tasks.
    def _compose_off(self) -> bool:
        """No B tool is served while compose is off (admit.OFF)."""
        return not self.manager.config.settings.compose.enabled

    async def note(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task, text}: one decision in a composed task's notebook."""
        from switchboard.orchestrator.tools import (
            ID_MAX,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        if self._compose_off():
            return _error(admit.OFF)
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        text = _str_arg(args, "text")
        try:
            with self.core.tx():
                notebook.note_tx(self.core, task_id, text)
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        return _ok("noted")

    async def notebook_read(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task}: Core's render of a composed task's notebook (read-only)."""
        from switchboard.orchestrator.tools import ID_MAX, _error, _ok, _str_arg

        if self._compose_off():
            return _error(admit.OFF)
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        records.get(self.core, task_id)  # NotFound: not a composed task
        text = notebook.render(self.core, task_id)
        return _ok({"task": task_id, "text": text, "bytes": len(text.encode())})

    # end 031 Task 2

    # 031 Task 3: the operator's two questions (compose/questions.py), one
    # open per task, each one interrupt. Task 4 scopes both to the wake's
    # tasks.
    async def request_plan_approval(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task, plan_ref}: record the plan `<agent_id>:<path>` and ask the
        operator to approve it."""
        from switchboard.orchestrator.tools import (
            ID_MAX,
            NO_ENGINE,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        if refused := self._native_refusal("request_plan_approval", args):  # 091 Task 7
            return refused
        if self._compose_off():
            return _error(admit.OFF)
        if self.engine is None:
            return _error(NO_ENGINE)
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        plan_ref = _str_arg(args, "plan_ref", max_length=PLAN_REF_MAX).strip()
        settings = self.manager.config.settings
        kept: list[Path] = []
        held: Path | None = None
        try:
            ref = approval.parse_ref(self.core, task_id, plan_ref)
            try:
                repo = self.manager.config.repo(self.core.get_task(task_id).repo)
            except KeyError:
                raise ValueError(f"task {task_id}'s repo is not registered") from None
            # 031 Task 14 (D2): the repo's auto_approve_plan approves at once,
            # only where the asked path could ask (review p3): checked before
            # the git read, and again in the transaction (the read awaits)
            auto = repo_auto_approve_plan(self.manager.config, repo.alias)
            if auto:
                compose_questions.askable(self.core, task_id)
            # end 031 Task 14
            commit, blob, data = await asyncio.to_thread(
                approval.read_committed, repo, ref
            )
            # 031 Task 14 (D2)
            if auto:
                source = auto_approve_plan_source(self.manager.config, repo.alias)
                with self.core.tx():
                    compose_questions.askable(self.core, task_id)
                    kept.append(
                        approval.record_plan_tx(
                            self.core, task_id, plan_ref=ref.ref, path=ref.path,
                            commit=commit, blob=blob, data=data,
                            state_dir=settings.db_path.parent,
                        )
                    )  # fmt: skip
                    approval.auto_approve_tx(
                        self.core, task_id, alias=repo.alias, source=source
                    )
                # 013 D3: a plan with tasks runs under Core at once
                from switchboard.compose import plan_run

                more = plan_run.approval_line(self.core, task_id)
                plan_run.kick(self.core, task_id)
                # end 013
                return _ok(
                    f"plan auto-approved (auto_approve_plan on {repo.alias}){more}"
                )
            # end 031 Task 14
            text = data.decode("utf-8", errors="replace")
            # correction p1: read and checked here, written only after commit
            staged = await asyncio.to_thread(mockups.stage, ref.worktree, "plan", text)
            # correction 2 p1: held on disk until published, so a crash or a
            # failed write after the commit is replayed at startup
            held = await asyncio.to_thread(mockups.hold, settings.mockups_dir, staged)
            # One transaction: a refused question keeps the earlier plan.
            with self.core.tx():
                kept.append(
                    approval.record_plan_tx(
                        self.core, task_id, plan_ref=ref.ref, path=ref.path,
                        commit=commit, blob=blob, data=data,
                        state_dir=settings.db_path.parent,
                    )
                )  # fmt: skip
                qid = compose_questions.raise_plan_tx(
                    self.core, task_id, plan_ref=ref.ref, plan_commit=commit,
                    plan_blob=blob, summary=compose_questions.summary_lines(text),
                    staged=staged,
                )  # fmt: skip
        except BaseException as exc:
            for path in kept:  # the copy of a plan whose transaction rolled back
                path.unlink(missing_ok=True)
            mockups.release(held)
            if isinstance(exc, ValueError):
                raise ToolInputError(str(exc)) from None
            raise
        # correction p1: the question is committed; its mockups' files now,
        # before the channels read them. A failed write leaves the rows
        # unverified (shown as missing) until the next start replays the
        # held copy (ComposeKind.recover), never a file without a row.
        try:
            await asyncio.to_thread(
                mockups.publish_held, settings.mockups_dir, staged, held
            )
        except Exception:
            log.exception("the mockups of plan question %s could not be kept", qid)
        await self._notify_question(task_id)
        return _ok(f"approval asked: {qid}")

    async def ask_operator(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task, question, options}: one question to the operator, answered
        with one of the options or a text."""
        from switchboard.orchestrator.tools import (
            ID_MAX,
            NO_ENGINE,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        if self._compose_off():
            return _error(admit.OFF)
        if self.engine is None:
            return _error(NO_ENGINE)
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        question = _str_arg(args, "question")
        options = args.get("options")
        if not isinstance(options, list) or not all(
            isinstance(o, str) for o in options
        ):
            raise ToolInputError("options must be a list of strings")
        # orchestrator first: outside the operator's message the ask says
        # why the orchestrator could not resolve it, and what it recommends
        why = args.get("why") if isinstance(args.get("why"), str) else ""
        rec = args.get("recommendation")
        rec = rec if isinstance(rec, str) else ""
        # end orchestrator first
        agent = args.get("agent")  # builders decide
        agent = agent.strip() if isinstance(agent, str) and agent.strip() else None
        try:
            with self.core.tx():
                qid = compose_questions.raise_ask_tx(
                    self.core, task_id, question=question, options=options,
                    why=why, recommendation=rec,  # orchestrator first
                    require_why=self.wake.kind != "user_message",
                    agent=agent,  # builders decide
                    # 075c: Core checks them (workflow/deadlines.py)
                    deadline_minutes=args.get("deadline_minutes"),
                    default_answer=args.get("default_answer"),
                    risk=args.get("risk"),
                )  # fmt: skip
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        await self._notify_question(task_id)
        return _ok(f"asked: {qid}")

    async def _notify_question(self, task_id: str) -> None:
        """After the commit: the question reaches the channels (one
        interrupt through the attention gate)."""
        wf_id = records.get(self.core, task_id).workflow_id
        if wf_id is not None:
            await self.engine.notify_workflow_question(wf_id)

    # end 031 Task 3

    # 031 Task 4: a composed task from the operator's message, and Core's
    # fenced read of a Linear issue.
    # 091 Task 7
    async def open_task(self, args: dict[str, Any]) -> dict[str, Any]:
        """091 Task 7: `reviewers` replaces a native task's repo default, and
        on a native repo every path below admits a native task and starts
        its session (`admit.NATIVE_ASK` carries reviewers and plan "skip"
        to the admission, whichever path it takes)."""
        if self._compose_off():
            return await self._open_task(args)
        if refused := self._needs_user_message("open_task runs"):
            return refused  # as _open_task's, before anything is read
        token = admit.ask_native(  # 091 final fix (minor): this task only
            _reviewers_arg(args), args.get("plan", "ask") == "skip"
        )
        try:
            return await self._open_task(args)
        finally:
            admit.NATIVE_ASK.reset(token)

    # end 091 Task 7

    async def _open_task(self, args: dict[str, Any]) -> dict[str, Any]:
        """{repo, title, goal, target?, issue?}: admit a composed task the
        operator started (B-R3); with `target` ({pr} or {branch}) on that
        existing PR or branch (B-R28). Its id joins this wake's tasks.
        031 Task 14: with `issue` (a Linear issue on any registered repo, or
        a GitHub issue of a repo that takes issues) Core captures the issue
        as the goal, fenced, and links it, as `deliver_linear_issue` and
        `deliver_github_issue` did."""
        from switchboard.orchestrator.tools import (
            ISSUE_REF_MAX,
            NO_ENGINE,
            REPO_MAX,
            TITLE_MAX,
            ToolInputError,
            _error,
            _str_arg,
        )

        if self._compose_off():
            return _error(admit.off_reason(self.manager.config))  # 031 Task 14
        if refused := self._needs_user_message("open_task runs"):
            return refused
        if self.engine is None:
            return _error(NO_ENGINE)
        repo = _str_arg(args, "repo", "", max_length=REPO_MAX).strip()
        # 031 Task 14: an issue is its own title and goal; its repo is
        # optional (review finding, 041 parity: a Linear issue follows the
        # team routing unless the user's message names a repo)
        # direct mode: plan "skip" waives the plan (the operator's message
        # only: this tool runs on no other wake)
        plan = args.get("plan", "ask")
        if plan not in approval.PLAN_CHOICES:
            raise ToolInputError("plan must be ask or skip")
        # end direct mode
        if args.get("issue") is not None:
            ref = _str_arg(args, "issue", max_length=ISSUE_REF_MAX).strip()
            got = await self._open_issue_task(repo or None, ref)
            return self._waive_opened(got) if plan == "skip" else got
        if not repo:
            raise ToolInputError("missing argument 'repo'")
        # end 031 Task 14
        title = _str_arg(args, "title", max_length=TITLE_MAX)
        goal = _str_arg(args, "goal", max_length=admit.GOAL_MAX_CHARS)
        # 031 Task 14 (review finding; the operator's ruling): a message
        # replayed after a crash does not open the same task twice; another
        # task of the same message is opened
        msg = self.wake.message_id or ""
        if not msg:
            return await self._open_plain(args, repo, title, goal, None)
        lock = self._admit_locks.setdefault(msg, asyncio.Lock())
        async with lock:
            return await self._open_plain(args, repo, title, goal, msg)
        # end 031 Task 14

    async def _open_plain(
        self, args: dict[str, Any], repo: str, title: str, goal: str, msg: str | None
    ) -> dict[str, Any]:
        """open_task without an issue; with `msg`, once per (message, repo,
        title, target): the same task again returns the first one. Direct
        mode: `plan` "skip" waives the new task's plan."""
        from switchboard.orchestrator.tools import _error, _ok
        from switchboard.workflow import targets
        from switchboard.workflow.intake import AdmissionRefused

        plan = args.get("plan", "ask")  # direct mode (checked by open_task)
        # 031 Task 14 (review finding): the same task of one message once
        opened = {"message_id": msg, "repo": repo, "title": title,
                  "target": args.get("target")}  # fmt: skip
        if msg and (done := _opened_for(self.core, opened)) is not None:
            if done not in self.wake.task_ids:  # a replay's new wake
                self.wake.task_ids = (*self.wake.task_ids, done)
            branch, pr_number = self._where(done)  # 091 Task 7
            got = _ok({"task_id": done, "branch": branch,
                       "pr_number": pr_number, "note": ALREADY_OPENED})  # fmt: skip
            return self._waive_opened(got) if plan == "skip" else got
        # end 031 Task 14
        target = None
        if args.get("target") is not None:
            # Checked against GitHub now; nothing is written on a refusal.
            try:
                parsed = targets.parse(args["target"], self.manager.config, repo)
                target = await targets.resolve(self.engine, repo, parsed)
            except AdmissionRefused as exc:
                return _error(f"task not opened: {exc.reason}. Fix: {exc.fix}")
        # 082 (spec 2026-11-12-082 D1): a task from the operator's words
        # (no target) gets its ticket decided first
        from switchboard.linear import ticket_judge

        ticket_plan = None
        # 091 Task 7: a native task's ticket is the jam's (create_issue or
        # open_task's issue): no judge
        native = repo_task_mode(self.manager.config, repo) == "native"
        if target is None and not native:
            # fix round 1: admission's cheap refusals first (no model call,
            # no Linear read for a task that would be refused)
            why = admit.precheck(
                self.core, self.manager.config, repo=repo, goal=goal,
                plan=plan, wake=self.wake,
            )  # fmt: skip
            if why is not None:  # as admit_composed's refusal below
                return _error(f"task not opened: {why}")
            ticket_plan = await ticket_judge.decide_for(
                self.linear, repo=repo, title=title, body=goal, choice=None
            )
        # end 082
        got = admit.admit_composed(
            self.core, self.manager.config, title=title, repo=repo, goal=goal,
            started_by="operator", origin="orchestrator", target=target,
            task_event=(OPENED, opened) if msg else None,  # 031 Task 14
            plan=plan, wake=self.wake,  # direct mode
        )  # fmt: skip
        if got.error is not None or got.task is None:
            return _error(f"task not opened: {got.error}")
        task_id = got.task.id
        self.wake.task_ids = (*self.wake.task_ids, task_id)
        # 091 Task 7: a native task: its session starts now
        if got.workflow_id is None:
            why = await admit.start_native(self.manager, task_id)
            native_out = {"task_id": task_id,
                          "branch": self.core.get_task(task_id).branch,
                          "pr_number": None, "note": NATIVE_NOTE}  # fmt: skip
            if why is not None:  # 091 final fix I2
                native_out["note"] = f"not started: {why}"
            if plan == "skip":
                native_out["plan"] = NATIVE_DIRECT_NOTE
            return _ok(native_out)
        # end 091 Task 7
        c = records.get(self.core, task_id)
        out = {"task_id": task_id, "branch": c.branch, "pr_number": c.pr_number}
        if plan == "skip":  # direct mode
            out["plan"] = WAIVED_NOTE
        if ticket_plan is not None:  # 082: tell the operator which ticket
            got_ticket = await ticket_judge.apply_or_note(
                self.linear, task_id, ticket_plan, repo=repo, title=title, body=goal
            )
            # linear branch names: the ticket may have named the branch
            out["branch"] = records.get(self.core, task_id).branch
            out["ticket"] = {
                "choice": got_ticket["choice"],
                "key": (got_ticket["ticket"] or {}).get("key"),
                "note": ticket_judge.plain(got_ticket["note"]),
            }
        return _ok(out)

    # direct mode: the plan waived on the operator's own message
    def _waive_opened(self, got: dict[str, Any]) -> dict[str, Any]:
        """open_task's result, with the opened task's plan waived (an issue's
        task, or a replay's first task); an error result is returned as it
        is."""
        from switchboard.orchestrator.tools import _error, _ok

        if got.get("is_error"):
            return got
        out = json.loads(got["content"][0]["text"])
        # 091 Task 7: a native task's direct mode is in its brief already
        if self._native_task({"task": out["task_id"]}) is not None:
            out["plan"] = NATIVE_DIRECT_NOTE
            return _ok(out)
        # end 091 Task 7
        try:
            self._waive(out["task_id"])
        except ValueError as exc:
            return _error(f"task {out['task_id']} opened; plan not waived: {exc}")
        out["plan"] = WAIVED_NOTE
        return _ok(out)

    def _waive(self, task_id: str) -> bool:
        """approval.waive_plan_tx on this wake's message; ValueError when this
        wake is not the operator's own message."""
        if (why := approval.waiver_refusal(self.wake)) is not None:
            raise ValueError(why)
        with self.core.tx():
            return approval.waive_plan_tx(
                self.core, task_id, message_id=self.wake.message_id
            )

    async def waive_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task}: waive a composed task's plan (direct mode), on the
        operator's own message only."""
        from switchboard.orchestrator.tools import (
            ID_MAX,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        if self._compose_off():
            return _error(admit.OFF)
        # 059 agents unblock: or on the operator's answer to the task's question
        if qid := str(args.get("question_id") or "").strip()[:ID_MAX]:
            task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
            try:
                with self.core.tx():
                    fresh = approval.waive_plan_on_answer_tx(
                        self.core, task_id, question_id=qid
                    )
            except ValueError as exc:
                raise ToolInputError(str(exc)) from None
            return _ok(WAIVED_NOTE if fresh else "the plan was waived already")
        # end 059 agents unblock
        if refused := self._needs_user_message("waive_plan runs"):
            return refused
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        records.get(self.core, task_id)  # NotFound: not a composed task
        try:
            fresh = self._waive(task_id)
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        return _ok(WAIVED_NOTE if fresh else "the plan was waived already")

    # end direct mode

    # 031 Task 14: open_task's issue (041 parity: a Linear link on any repo)
    async def _open_issue_task(self, repo: str | None, ref: str) -> dict[str, Any]:
        """The issue's composed task, through its intake source's pick (its
        routing, slot, dedupe and link), started by the operator with its
        one `compose.resume` wake, as an intake issue is: it is composed in
        that turn, from its captured goal, not in this one. One per user
        message, as the delivery tools were (Core's events under the
        message's lock)."""
        from switchboard.orchestrator.tools import (
            ALREADY_CREATED,
            ToolInputError,
            _error,
        )
        from switchboard.workflow import intake

        if not ref:
            raise ToolInputError("issue is empty")
        msg = self.wake.message_id or ""
        if not msg:
            return await self._issue_task(repo, ref, None)
        lock = self._admit_locks.setdefault(msg, asyncio.Lock())
        async with lock:
            done = intake.delivery_for_message(self.core, msg)
            if done is None:
                return await self._issue_task(repo, ref, msg)
        task = self.core.get_task(done)
        label = task.linear_id or task.github_issue or "from the conversation"
        if ref.casefold() == label.casefold():
            return _error(f"task {done} ({label}) is {ALREADY_CREATED}")
        return _error(
            f"one task per user message: this message already opened task {done}"
            f" ({label}). Ask the user to send the other issue in a new message"
        )

    async def _issue_task(
        self, repo: str | None, ref: str, message_id: str | None
    ) -> dict[str, Any]:
        from switchboard.github_issues import brief as gh_brief
        from switchboard.github_issues.records import GhIssueConflict, GhPickRefused
        from switchboard.linear.outbox import LinearConflict
        from switchboard.linear.records import LinearPickRefused
        from switchboard.orchestrator.tools import (
            GITHUB_ISSUES_OFF,
            LINEAR_OFF,
            _error,
            _ok,
        )
        from switchboard.workflow.intake import AdmissionRefused

        config = self.manager.config
        try:
            slug, _ = gh_brief.parse_issue_ref(ref, config.repos)
        except ValueError:
            slug = None
        try:
            if slug is not None:  # a GitHub issue: its own repo's
                if self.github_issues is None:
                    return _error(GITHUB_ISSUES_OFF)
                owner = next(
                    (r.alias for r in config.repos
                     if (r.github or "").casefold() == slug.casefold()),
                    None,
                )  # fmt: skip
                if owner is not None and repo and owner != repo:
                    return _error(
                        f"task not opened: the issue is in repo {owner}, not "
                        f"{repo}. Fix: pass repo {owner}"
                    )
                task_id = await self.github_issues.deliver(
                    ref, start=True, by="operator", via="orchestrator",
                    message_id=message_id,
                )  # fmt: skip
            else:  # a Linear issue, built in `repo` whatever its team (041)
                if self.linear is None:
                    return _error(self._linear_fallback() or LINEAR_OFF)
                got = await self.linear.deliver(
                    ref, start=True, by="operator", via="orchestrator",
                    message_id=message_id, repo=repo,
                )  # fmt: skip
                task_id = got.task.id
        except (LinearPickRefused, GhPickRefused) as exc:
            why = getattr(exc, "agent_reason", None) or exc.reason
            return _error(f"task not opened: {why}. Fix: {exc.fix}")
        except (LinearConflict, GhIssueConflict) as exc:
            return _error(f"task not opened: {exc}; follow it in the status snapshot")
        except AdmissionRefused as exc:
            return _error(f"task not opened: {exc.reason}. Fix: {exc.fix}")
        branch, pr_number = self._where(task_id)  # 091 Task 7
        task = self.core.get_task(task_id)
        native = self._native_task({"task": task_id}) is not None  # 091 Task 7
        return _ok({
            "task_id": task_id, "branch": branch, "pr_number": pr_number,
            "issue": task.linear_id or task.github_issue,
            "note": NATIVE_NOTE if native else ISSUE_NOTE,  # 091 Task 7
        })  # fmt: skip

    # end 031 Task 14

    async def linear_read(self, args: dict[str, Any]) -> dict[str, Any]:
        """{ref}: one Linear issue, read with Core's key, fenced as
        `linear_issue_untrusted` (the Pair author's read path, B-R20)."""
        from switchboard.orchestrator.tools import (
            ISSUE_REF_MAX,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )
        from switchboard.workflow.pair import linear_tools

        if self._compose_off():
            return _error(admit.OFF)
        ref = _str_arg(args, "ref", max_length=ISSUE_REF_MAX).strip()
        if not ref:
            raise ToolInputError("ref is empty")
        # `run` is used only by linear_comment, which is not an orchestrator
        # tool (policy.TOOL_NAMES): the read path never reads it.
        text = await linear_tools.handle(
            self.core, self.manager.config, None,  # type: ignore[arg-type]
            "linear_read", {"ref": ref},
            transport=getattr(self.manager, "linear_transport", None),
        )  # fmt: skip
        return _ok({"ref": ref, "text": text})

    # end 031 Task 4

    # 031 Task 5: Core publishes a composed task (compose/publish.py,
    # compose/finish.py); `push_branch` reaches push_composed_branch from
    # OrchestratorTools.push_branch.
    def _gh_runner(self) -> Any:
        from switchboard.core.github import run_cmd

        return getattr(self, "gh_runner", None) or run_cmd

    async def push_composed_branch(
        self, task_id: str, args: dict[str, Any], target: str | None
    ) -> dict[str, Any]:
        """`push_branch` on a composed task: one agent's branch (F3)."""
        from switchboard.orchestrator.repo_tools import Refused
        from switchboard.orchestrator.tools import (
            ID_MAX,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        if self._compose_off():
            return _error(admit.OFF)
        if args.get("agent_id") is None:
            raise ToolInputError("agent_id is required on a composed task")
        agent_id = _str_arg(args, "agent_id", max_length=ID_MAX).strip()
        try:
            got = await publish.push_composed(
                self.core, self.manager.config, self._gh_runner(), self.wake,
                task_id, agent_id=agent_id, target_branch=target,
            )  # fmt: skip
        except Refused as exc:
            return _error(str(exc))
        return _ok(got)

    async def open_pr(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task, title, body, draft?, branch?, base?}: the next PR of the
        task's stack, from its branch or an sb/<task>-<name> it pushed."""
        from switchboard.orchestrator.repo_tools import Refused
        from switchboard.orchestrator.tools import (
            BRANCH_MAX,  # stacked PRs
            ID_MAX,
            NO_ENGINE,
            TEXT_MAX,
            TITLE_MAX,
            _bool_arg,
            _error,
            _ok,
            _str_arg,
        )

        if refused := self._native_refusal("open_pr", args):  # 091 Task 7
            return refused
        if self._compose_off():
            return _error(admit.OFF)
        if self.engine is None:
            return _error(NO_ENGINE)
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        title = _str_arg(args, "title", max_length=TITLE_MAX).strip()
        body = _str_arg(args, "body", max_length=TEXT_MAX)
        draft = _bool_arg(args, "draft")
        # stacked PRs: the head and base (publish.open_pr checks them)
        refs = {
            k: _str_arg(args, k, max_length=BRANCH_MAX).strip() or None
            for k in ("branch", "base")
            if args.get(k) is not None
        }
        try:
            got = await publish.open_pr(
                self.core, self.manager.config, self._gh_runner(), self.wake,
                task_id, title=title or task_id, body=body, draft=draft, **refs,
            )  # fmt: skip
        except Refused as exc:
            return _error(str(exc))
        return _ok(got)

    async def finish(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task, outcome, pr_url?, pr_urls?}: end the composed task."""
        from switchboard.orchestrator.repo_tools import Refused
        from switchboard.orchestrator.tools import (
            ID_MAX,
            NO_ENGINE,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        if refused := self._native_refusal("finish", args):  # 091 Task 7
            return refused
        if self._compose_off():
            return _error(admit.OFF)
        if self.engine is None:
            return _error(NO_ENGINE)
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        outcome = _str_arg(args, "outcome", max_length=16).strip()
        pr_url = args.get("pr_url")
        if pr_url is not None and (not isinstance(pr_url, str) or len(pr_url) > 300):
            raise ToolInputError("pr_url must be a pull request link")
        # stacked PRs: the stack's links, bottom first
        pr_urls = args.get("pr_urls")
        if pr_urls is not None and (
            not isinstance(pr_urls, list)
            or not 1 <= len(pr_urls) <= records.STACK_MAX
            or not all(isinstance(u, str) and 0 < len(u) <= 300 for u in pr_urls)
        ):
            raise ToolInputError(
                f"pr_urls must be 1 to {records.STACK_MAX} pull request links"
            )
        try:
            text = await compose_finish.finish(
                self.engine, self.core, self.manager.config, self._gh_runner(),
                self.wake, task_id, outcome, pr_url, pr_urls,
            )  # fmt: skip
        except Refused as exc:
            return _error(str(exc))
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        return _ok(text)

    # end 031 Task 5

    # 031 Task 6: the task's agents (compose/agents.py): spawned inside their
    # ceiling, never refused for a count (B-R24), steered and stopped.
    async def spawn_agent(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task, brief, runtime, capability, account?, checkout_ref?, tier?}: a new
        agent of the task; {agent_id, state} (`queued` until a run slot and
        an account are free)."""
        from switchboard.orchestrator.tools import (
            ID_MAX,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        if refused := self._native_refusal("spawn_agent", args):  # 091 Task 7
            return refused
        if self._compose_off():
            return _error(admit.OFF)
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        brief = _str_arg(args, "brief", max_length=compose_agents.BRIEF_MAX * 2)
        runtime = _str_arg(args, "runtime", max_length=16).strip()
        capability = _str_arg(args, "capability", max_length=16).strip()
        account = args.get("account")
        if account is not None:
            account = _str_arg(args, "account", max_length=ID_MAX).strip()
        ref = args.get("checkout_ref")
        if ref is not None:
            ref = _str_arg(args, "checkout_ref", max_length=200).strip()
        tier = args.get("tier")  # 015 (W5)
        if tier is not None:
            tier = _str_arg(args, "tier", max_length=16).strip() or None
        # 052 Task 3: crew's gate before any record (drain, stop-all, the
        # lane's WIP when the account is named); a refusal is plain text.
        crew = getattr(self.manager, "crew", None)
        if crew is not None:
            from switchboard.core.crew_link import role_of

            if refused := await crew.refusal(role_of(capability), account or None):
                return _error(f"no agent spawned: {refused}")
        # end 052 Task 3
        try:
            agent = await compose_agents.spawn(
                self.manager, self.core, self.manager.config, task_id,
                brief=brief, runtime=runtime, capability=capability,
                account=account or None, checkout_ref=ref or None,
                tier=tier,  # 015 (W5)
            )  # fmt: skip
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        return _ok({"agent_id": agent.agent_id, "state": agent.state})

    async def message_agent(self, args: dict[str, Any]) -> dict[str, Any]:
        """{agent_id, text, mode?}: the orchestrator's message to the agent
        (`queue`, the default, or `interrupt` its turn first)."""
        from switchboard.orchestrator.tools import (
            ID_MAX,
            TEXT_MAX,
            ToolInputError,
            _error,
            _ok,
            _str_arg,
        )

        # 091 Task 7: {task} on a native task reaches its session
        if args.get("agent_id") is None and args.get("task") is not None:
            return await self._message_native(args)
        # end 091 Task 7
        if self._compose_off():
            return _error(admit.OFF)
        agent_id = _str_arg(args, "agent_id", max_length=ID_MAX).strip()
        text = _str_arg(args, "text", max_length=TEXT_MAX)
        if not text.strip():
            raise ToolInputError("text is empty")
        mode = args.get("mode", "queue")
        if mode not in ("queue", "interrupt"):
            raise ToolInputError("mode must be queue or interrupt")
        try:
            await compose_agents.message(self.manager, self.core, agent_id, text, mode)
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        state = records.agent(self.core, agent_id).state
        return _ok({"agent_id": agent_id, "state": state, "sent": mode})

    async def stop_agent(self, args: dict[str, Any]) -> dict[str, Any]:
        """{agent_id}: stop the agent (its run, or its place in the queue)."""
        from switchboard.orchestrator.tools import ID_MAX, _error, _ok, _str_arg

        # 091 Task 7: {task} on a native task stops its session
        if args.get("agent_id") is None and args.get("task") is not None:
            return await self._stop_native(args)
        # end 091 Task 7
        if self._compose_off():
            return _error(admit.OFF)
        agent_id = _str_arg(args, "agent_id", max_length=ID_MAX).strip()
        await compose_agents.stop(
            self.manager, self.core, agent_id, by="orchestrator"
        )
        return _ok({"agent_id": agent_id, "state": "stopped"})

    # 091 Task 7
    async def _message_native(self, args: dict[str, Any]) -> dict[str, Any]:
        """message_agent {task, text}: into the native task's session."""
        from switchboard.native import service as native_service
        from switchboard.orchestrator.tools import (
            TEXT_MAX,
            ToolInputError,
            _ok,
        )

        task_id = self._native_task(args)
        if task_id is None:
            raise ToolInputError(
                "task is not a native task; message a composed task's agent "
                "with agent_id"
            )
        text = _str_task_text(args, TEXT_MAX)
        try:
            # 091 Task 5 fix 1: the reply says how the message went
            delivery = await native_service.message(
                self.manager, task_id, text, message_id=self.wake.message_id or ""
            )
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        return _ok({"task": task_id, "message": delivery})

    async def _stop_native(self, args: dict[str, Any]) -> dict[str, Any]:
        """stop_agent {task}: stop the native task's live run."""
        from switchboard.orchestrator.tools import ToolInputError, _ok

        task_id = self._native_task(args)
        if task_id is None:
            raise ToolInputError(
                "task is not a native task; stop a composed task's agent with "
                "agent_id"
            )
        # 091 Task 7 fix 1: live runs only; a failed run keeps its history
        from switchboard.core.models import ACTIVE_RUN_STATUSES

        live = [
            r for r in self.core.list_runs(task_id=task_id)
            if r.status in (*ACTIVE_RUN_STATUSES, "idle")
        ]  # fmt: skip
        for run in live:
            await self.manager.stop(run.id, by="orchestrator")
        return _ok({"task": task_id, "state": "stopped", "runs": len(live)})

    # end 091 Task 7

    # end 031 Task 6

    # 031 Task 7: arm the task's one wait (compose/wakes.py, B-R9, B-R16).
    async def wait_for(self, args: dict[str, Any]) -> dict[str, Any]:
        """{task, until, timeout?}: be woken when `until` holds or after
        `timeout` seconds (clamped to the bounds, and said so); replaces the
        task's armed wait. A condition that holds already wakes right after
        this turn."""
        from switchboard.orchestrator.tools import (
            ID_MAX,
            ToolInputError,
            _bool_arg,
            _error,
            _ok,
            _str_arg,
        )

        if refused := self._native_refusal("wait_for", args):  # 091 Task 7
            return refused
        if self._compose_off():
            return _error(admit.OFF)
        waker = getattr(self.manager, "compose_waker", None)
        if waker is None:
            return _error("wait_for needs the orchestrator's wake routing; it is off")
        task_id = _str_arg(args, "task", max_length=ID_MAX).strip()
        until = _str_arg(args, "until", max_length=ID_MAX + 8).strip()
        raw = args.get("timeout")
        if raw is not None and (not isinstance(raw, int) or isinstance(raw, bool)):
            raise ToolInputError("timeout must be a whole number of seconds")
        # 057 D2: wake whenever met; Core continues a healthy turn
        wake, cont = _bool_arg(args, "wake"), _bool_arg(args, "continue")
        try:
            with self.core.tx():
                wait = waker.arm_tx(
                    task_id, until, raw, by="orchestrator", wake=wake, cont=cont
                )
        except ValueError as exc:
            raise ToolInputError(str(exc)) from None
        seconds = compose_wakes.clamp_timeout(raw)
        said = f"armed: wake on {wait.until}, or in {seconds} s (at {wait.deadline})"
        if raw is not None and seconds != raw:
            low, high = compose_wakes.WAIT_MIN_SECONDS, compose_wakes.WAIT_MAX_SECONDS
            said += (
                f"; the timeout {raw} s was clamped to {seconds} s (the bounds are"
                f" {low} to {high})"
            )
        if wake or cont:
            said += "; " + ("wake: true" if wake else "continue: true")
        if waker.check(task_id):
            said += (
                "; the condition holds already: you will be woken right after this turn"
            )
        return _ok(said)

    # end 031 Task 7


# 091 Task 7
def _str_task_text(args: dict[str, Any], limit: int) -> str:
    from switchboard.orchestrator.tools import ToolInputError, _str_arg

    text = _str_arg(args, "text", max_length=limit)
    if not text.strip():
        raise ToolInputError("text is empty")
    return text


def _reviewers_arg(args: dict[str, Any]) -> tuple[str, ...] | None:
    """open_task's `reviewers`: at most REVIEWERS_MAX GitHub logins; None
    when not given (the repo's default)."""
    from switchboard.orchestrator.tools import ToolInputError

    raw = args.get("reviewers")
    if raw is None:
        return None
    if (
        not isinstance(raw, list)
        or len(raw) > REVIEWERS_MAX
        or not all(isinstance(r, str) and REVIEWER_RE.fullmatch(r) for r in raw)
    ):
        raise ToolInputError(
            f"reviewers must be at most {REVIEWERS_MAX} GitHub logins "
            "(letters, digits and dashes)"
        )
    return tuple(dict.fromkeys(raw)) or None


# end 091 Task 7
