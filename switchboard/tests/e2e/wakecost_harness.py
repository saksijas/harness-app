"""057: a ComposeWorld with every wake-cost switch at its default (spec
2026-11-04-057). 031's worlds turn them off (tests/e2e/legacy_wakes.py)."""

from datetime import timedelta
from pathlib import Path
from typing import Any

from switchboard.compose import records
from tests.e2e.compose_harness import ComposeWorld

SONNET = "claude-sonnet-5-5"


class WakeCostWorld(ComposeWorld):
    def __init__(self, tmp_path: Path, monkeypatch: Any, **compose: Any) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.edit_settings(compose={"enabled": True, **compose})
        self.edit_settings(orchestrator_wake_model=SONNET)

    def wake_events(self, t: str | None = None) -> list[dict]:
        return [
            e
            for e in self.events(kind="compose.wake")
            if t is None or e["subject_id"] == t
        ]

    def model_wakes(self, t: str | None = None) -> list[dict]:
        """The task wakes the brain got (for task `t`)."""
        return [
            x
            for x in self.brain_wakes()
            if x["reason"] and (t is None or t in x["task_ids"])
        ]

    def pinned_agent(self, t: str) -> str:
        """A new build agent of `t` on the least busy Claude account (so a
        limit there has no other account to move to; see
        compose_harness.no_account_to_move)."""
        live = self.rows(
            "SELECT account, COUNT(*) AS n FROM runs WHERE status IN"
            " ('starting', 'running', 'waiting', 'idle') GROUP BY account"
        )
        busy = {r["account"]: r["n"] for r in live}
        aliases = [a.alias for a in self.config.accounts if a.provider == "claude"]
        alias = min(aliases, key=lambda a: (busy.get(a, 0), a))
        return self.spawn(t, account=alias)

    def hit_limit(self, agent: str, after: timedelta) -> str:
        """The agent's run hits its account's usage limit with a reset
        `after` from now; its run id."""
        run = self.call(self.core.get_run, self.agent(agent).run_id)
        reset = int((self.clock.now + after).timestamp())
        self.call(self.manager.failed, run.id, "rate_limit", f"usage limit|{reset}")
        self.settle()
        return run.id

    def state_of(self, agent: str) -> str:
        return self.call(records.agent, self.core, agent).state
