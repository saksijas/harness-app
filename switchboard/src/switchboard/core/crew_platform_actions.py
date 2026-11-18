"""Ruling on a platform crew ask as a job (088 T7). Telegram's buttons and the
web API both call `start_rule`; the job runs the bridge's `rule` (088 R2:
crew re-reads the ask, writes the Linear comment and posts the line),
records the result as a `crew_platform.ruled` event, then refreshes the
snapshot. Ways it can fail, written down first: a second press for an ask
whose rule job still runs (RuleBusy); Apply default on a T2 ask or an ask
with no default (NoDefault); crew refusing the ruling (the result carries
its reason, nothing is hidden); crew down (the job fails with its reason)."""

import json
from typing import Any, Literal

from pydantic import BaseModel

from switchboard.core import job_store

KIND = "crew_platform.rule"


class RuleBusy(Exception):
    """A rule job for this ask is still running."""


class NoDefault(Exception):
    """Apply default asked of an ask that has none (a T2 ask never does)."""


class RuleIn(BaseModel):
    ask_id: str
    answer: str = ""
    # 088 R2: `(Name, in writing)` either way; `default` applies the ask's own
    # default as crew re-reads it (no rec, forward, reverse or supersedes:
    # forms the protocol does not have)
    how: Literal["in-writing", "default"]


def _platform(manager: Any) -> Any:
    existing = getattr(manager, "crew_platform", None)
    if existing is not None:
        return existing
    from switchboard.jobs import crew_platform_jobs

    return crew_platform_jobs.build_platform(manager.config)


def start_rule(manager: Any, body: RuleIn) -> job_store.Job:
    from switchboard.core import crew_platform_store
    from switchboard.jobs import crew_platform_jobs

    core, config = manager.core, manager.config
    open_ = job_store.find_open(core, KIND, body.ask_id)
    if open_ is not None:
        live = core._job_tasks.get(open_.id)
        if live is not None and not live.done():
            raise RuleBusy(f"a ruling for {body.ask_id} is already running")
    doc, _as_of, _stale = crew_platform_store.latest(core)
    item = next(
        (
            i for i in (doc.items if doc else [])
            if (i.ask_id or i.issue or i.subject) == body.ask_id
        ),
        None,
    )  # fmt: skip
    default = body.how == "default"
    if default:  # a fast refusal; the bridge checks again on its re-read
        if item is not None and item.kind == "T2":
            raise NoDefault("A T2 ask has no default")
        if item is None or not item.default:
            raise NoDefault("That ask has no default")
    # 088 R2: the subject picks one ask of a comment that holds several
    subject = item.subject if item is not None else None
    platform = _platform(manager)

    async def run() -> dict[str, Any]:
        try:
            result = await platform.rule(
                body.ask_id, body.answer, default=default, subject=subject
            )
        except Exception as exc:
            with core.tx():
                core._event(
                    "crew_platform", body.ask_id, "crew_platform.ruled",
                    ask_id=body.ask_id, how=body.how, ok=False, error=str(exc),
                )  # fmt: skip
            raise
        out = result.model_dump()
        with core.tx():
            core._event(
                "crew_platform", body.ask_id, "crew_platform.ruled",
                ask_id=body.ask_id, how=body.how, ok=result.reason is None,
                result=json.loads(json.dumps(out)),
            )  # fmt: skip
        await crew_platform_jobs.refresh_now(
            core,
            config,
            platform,
            getattr(manager, "gh_runner", None),  # 088 T9
        )
        return out

    return core.start_job(KIND, body.ask_id, run)
