"""The orchestrator's design-B tools (`ComposeTools`), mixed into
`OrchestratorTools`, whose class body rebinds each handler through its guard
(`note = _guarded(ComposeTools.note)`): the routine-wake refusal, the error
mapping and the `orchestrator.tool` event, as for every other tool.

No module-level import of `orchestrator.tools` here: it imports this module,
so the handlers import its helpers inside their bodies. Each task adds its
group in a fence (`# 031 Task <n>` ... `# end 031 Task <n>`).
"""

from typing import Any

from switchboard.compose import admit, notebook, records


class ComposeTools:
    """Uses `self.core`, `self.manager` and `self.wake` (OrchestratorTools')."""

    core: Any
    manager: Any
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
