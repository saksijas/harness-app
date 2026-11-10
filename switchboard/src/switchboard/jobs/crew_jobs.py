"""054 Task 3: Switchboard's two crew jobs (spec 2026-11-03-054 §1, §2), on
the jobs runner and registered only while `crew.enabled` is on.

- `scorecard_report` (every 15 minutes): once per UTC day from 22:30 UTC,
  half an hour before crew's learner, today's scorecard metrics go to crew
  in one call (054 v1.2: `crew metric put --batch --day <today>`, JSON lines
  on stdin). crew down: the day is not marked and the next pass tries
  again. A batch crew refuses (one bad line refuses all) is logged and the
  day is still marked (a refusal does not change on a retry). A day not
  sent by midnight is not sent later.
- `register_rules` (054 v1.2, at start and then on each `knobs_sync` until
  it works once): `crew rules register switchboard --repo <slug> --manifest
  docs/protocol/protocol.yaml`, so crew's learner may propose edits to the
  rule files the manifest lists, as `crew:proposal` PRs in that repo.
- `knobs_sync` (every 10 minutes): `knobs.sync`, register every knob and
  read crew's values back.
- `protocol_proposals` (every 30 minutes): crew's rule-proposal PRs labelled
  and judged by 008's evals (`protocol.review_proposals`); nothing without a
  GitHub login (`gh_config_dir`).
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard.core import knobs, scorecard
from switchboard.core.service import Core

log = logging.getLogger(__name__)

REPORT_EVERY = timedelta(minutes=15)
SYNC_EVERY = timedelta(minutes=10)
PROPOSALS_EVERY = timedelta(minutes=30)
REPORT_FROM = (22, 30)  # UTC; crew's learner runs from 23:00 UTC
REPORTED = "scorecard.reported_day"


async def report_scorecard(
    core: Core, now: datetime, settings: Any
) -> list[str] | None:
    """None when nothing was due; else the problems (empty: all sent)."""
    from switchboard.core.crew import Crew, CrewRefusal, CrewUnavailable

    if not settings.crew.enabled:
        return None
    at = now.astimezone(UTC)
    day = at.date().isoformat()
    if (at.hour, at.minute) < REPORT_FROM or core.get_kv(REPORTED) == day:
        return None
    sent = scorecard.metrics(scorecard.compute(core, at.date()))
    # 056 Task 5: spend per role and tokens per merged PR by role (D13)
    from switchboard.core import spend

    sent |= spend.role_metrics(core, at.date())
    # end 056 Task 5
    # review-outcome learning Task 2: review outcomes and 029's admissions
    from switchboard.review_gh import learn

    sent |= learn.metrics(core, at.date())
    # end review-outcome learning Task 2
    crew = Crew(settings.crew)
    problems: list[str] = []
    stored = 0
    try:
        stored = await crew.metric_put_batch(dict(sorted(sent.items())), day)
    except CrewUnavailable as exc:
        log.warning("scorecard not reported (tried again): %s", exc)
        return [f"crew unavailable: {exc}"]
    except CrewRefusal as exc:
        log.warning("crew refused the scorecard batch: %s", exc)
        problems.append(f"crew refused the batch ({exc.code}: {exc})")
    with core.tx():
        core.set_kv_tx(REPORTED, day)
        core._event(
            "crew", "scorecard", "scorecard.reported", day=day,
            metrics=stored, refused=len(sent) - stored,
        )  # fmt: skip
    return problems


async def register_rules(config: Any) -> str | None:
    """`crew rules register` for Switchboard's manifest (054 v1.2). Returns
    a problem, or None when registered (or nothing to register)."""
    from switchboard.core import protocol
    from switchboard.core.crew import Crew, CrewRefusal, CrewUnavailable

    if not config.settings.crew.enabled:
        return None
    target = protocol.rules_repo(config)
    if target is None:
        return None
    slug, manifest = target
    try:
        await Crew(config.settings.crew).rules_register(protocol.CLIENT, slug, manifest)
    except (CrewUnavailable, CrewRefusal) as exc:
        log.warning("crew rules register failed (tried again): %s", exc)
        return f"crew rules register failed: {exc}"
    return None


async def sync_knobs(core: Core, now: datetime, settings: Any) -> None:
    if settings.crew.enabled:
        await knobs.sync(core, settings)


async def review_proposals(
    core: Core, config: Any, *, gh_runner: Any, evals: Any = None
) -> list[str] | None:
    from switchboard.core import protocol
    from switchboard.core.github import github_auth

    auth = github_auth(config)
    if not config.settings.crew.enabled or auth is None:
        return None
    return await protocol.review_proposals(
        core, config, auth=auth, runner=gh_runner,
        evals=evals or protocol.CliEvalRunner(config),
    )  # fmt: skip


def register(
    runner: Any, config: Any, *, gh_runner: Any = None, evals: Any = None
) -> Any:
    """The three jobs on `runner`, only while crew is on (D1). Returns the
    start hook (054 v1.2: `crew rules register`, awaited once at start; until
    it works, each knob sync tries again), or None while crew is off."""
    from switchboard.core.github import run_cmd
    from switchboard.jobs.runner import Job

    if not config.settings.crew.enabled:
        return None
    rules_done = {"ok": False}

    async def start() -> str | None:
        problem = await register_rules(config)
        rules_done["ok"] = problem is None
        return problem

    async def report(core: Core, now: datetime) -> None:
        await report_scorecard(core, now, config.settings)

    async def sync(core: Core, now: datetime) -> None:
        if not rules_done["ok"]:
            await start()
        await sync_knobs(core, now, config.settings)

    async def proposals(core: Core, now: datetime) -> None:
        for p in (
            await review_proposals(
                core, config, gh_runner=gh_runner or run_cmd, evals=evals
            )
            or []
        ):
            log.warning("protocol proposals: %s", p)

    runner.register(Job("scorecard_report", REPORT_EVERY, report))
    runner.register(Job("knobs_sync", SYNC_EVERY, sync))
    runner.register(Job("protocol_proposals", PROPOSALS_EVERY, proposals))
    return start
