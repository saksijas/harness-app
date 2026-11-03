"""054 Task 3: Switchboard's two crew jobs (spec 2026-11-03-054 §1, §2), on
the jobs runner and registered only while `crew.enabled` is on.

- `scorecard_report` (every 15 minutes): once per UTC day from 22:30 UTC,
  half an hour before crew's learner, today's scorecard metrics go to crew
  (`crew metric put switchboard.<name> <value> --day <today>`). crew down:
  the day is not marked and the next pass tries again. A metric crew refuses
  is logged and the day is still marked (a refusal does not change on a
  retry). A day not sent by midnight is not sent later.
- `knobs_sync` (every 10 minutes): `knobs.sync`, register every knob and
  read crew's values back.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard.core import knobs, scorecard
from switchboard.core.service import Core

log = logging.getLogger(__name__)

REPORT_EVERY = timedelta(minutes=15)
SYNC_EVERY = timedelta(minutes=10)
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
    crew = Crew(settings.crew)
    problems: list[str] = []
    for name, v in sorted(sent.items()):
        try:
            await crew.metric_put(name, v, day)
        except CrewUnavailable as exc:
            log.warning("scorecard not reported (tried again): %s", exc)
            return [f"crew unavailable: {exc}"]
        except CrewRefusal as exc:
            log.warning("crew refused metric %s: %s", name, exc)
            problems.append(f"{name}: crew refused it ({exc.code}: {exc})")
    with core.tx():
        core.set_kv_tx(REPORTED, day)
        core._event(
            "crew", "scorecard", "scorecard.reported", day=day,
            metrics=len(sent) - len(problems), refused=len(problems),
        )  # fmt: skip
    return problems


async def sync_knobs(core: Core, now: datetime, settings: Any) -> None:
    if settings.crew.enabled:
        await knobs.sync(core, settings)


def register(runner: Any, config: Any) -> None:
    """Both jobs on `runner`, only while crew is on (D1)."""
    from switchboard.jobs.runner import Job

    if not config.settings.crew.enabled:
        return

    async def report(core: Core, now: datetime) -> None:
        await report_scorecard(core, now, config.settings)

    async def sync(core: Core, now: datetime) -> None:
        await sync_knobs(core, now, config.settings)

    runner.register(Job("scorecard_report", REPORT_EVERY, report))
    runner.register(Job("knobs_sync", SYNC_EVERY, sync))
