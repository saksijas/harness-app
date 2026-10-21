"""The orchestrator's design-B tools (`ComposeTools`), mixed into
`OrchestratorTools`, whose class body rebinds each handler through its guard
(`note = _guarded(ComposeTools.note)`): the routine-wake refusal, the error
mapping and the `orchestrator.tool` event, as for every other tool.

No module-level import of `orchestrator.tools` here: it imports this module,
so the handlers import its helpers inside their bodies. Each task adds its
group in a fence (`# 031 Task <n>` ... `# end 031 Task <n>`).
"""

import asyncio  # 031 Task 3
import logging  # 031 Task 3 correction
from pathlib import Path  # 031 Task 3
from typing import Any

from switchboard.compose import (
    admit,
    approval,  # 031 Task 3
    notebook,
    records,
)
from switchboard.compose import questions as compose_questions  # 031 Task 3
from switchboard.core import mockups  # 031 Task 3

log = logging.getLogger(__name__)  # 031 Task 3 correction

# 031 Task 3: an agent id, ":" and a path of at most approval.PATH_MAX.
PLAN_REF_MAX = 400
# end 031 Task 3


class ComposeTools:
    """Uses `self.core`, `self.manager`, `self.engine` and `self.wake`
    (OrchestratorTools')."""

    core: Any
    manager: Any
    engine: Any  # 031 Task 3
    wake: Any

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
            commit, blob, data = await asyncio.to_thread(
                approval.read_committed, repo, ref
            )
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
        try:
            with self.core.tx():
                qid = compose_questions.raise_ask_tx(
                    self.core, task_id, question=question, options=options
                )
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
