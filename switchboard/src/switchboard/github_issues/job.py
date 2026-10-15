"""The `github_issues` job (P2b Task 8): poll, then derive and pump.

One run is `GitHubIssuesIntake.poll_once` and then `GhIssueOutbox.pump`
(which derives the due comments first). The pump shares GitHub with the poll,
so it stays quiet whenever the poll did: while the login is paused, while the
poll is backing off (a rate limit or an outage), and while its own backoff
runs. The pump's trouble (`RateLimited`, a rejected login, a timeout or any
read failure that is not one op's own 4xx) leaves every op as it was; the
job records when to try again in kv `github_issues.pump`:

- a rate limit waits until GitHub's `retry_at`;
- anything else waits 60 s, doubling to 30 min, and a pump that succeeds
  clears it.

The job runs every `poll_seconds` and `kick()` makes it due on the next tick;
the backoff is what keeps either from hammering a GitHub that is failing.
"""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from switchboard.core.github import GitHubError
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.github_issues.intake import (
    BACKOFF_SECONDS,
    MAX_BACKOFF_SECONDS,
    GitHubIssuesIntake,
)
from switchboard.github_issues.outbox import GhIssueOutbox
from switchboard.prwatch.gh_reads import RateLimited

PUMP_KEY = "github_issues.pump"
ERROR_MAX = 300


@dataclass(frozen=True)
class PumpState:
    until: str | None = None
    failures: int = 0
    error: str | None = None

    @classmethod
    def load(cls, core: Core) -> "PumpState":
        try:
            data = json.loads(core.get_kv(PUMP_KEY) or "{}")
            return cls(
                until=data.get("until"),
                failures=int(data.get("failures") or 0),
                error=data.get("error"),
            )
        except (ValueError, TypeError, AttributeError):
            return cls()

    def save(self, core: Core) -> None:
        core.set_kv(PUMP_KEY, json.dumps(asdict(self), sort_keys=True))

    def waiting(self, now: datetime) -> bool:
        if not self.until:
            return False
        try:
            until = datetime.fromisoformat(self.until)
        except ValueError:
            return False
        return now < (until if until.tzinfo else until.replace(tzinfo=UTC))


async def poll_and_pump(
    core: Core,
    intake: GitHubIssuesIntake,
    outbox: GhIssueOutbox,
    now: datetime,
) -> None:
    status = await intake.poll_once()
    if not status.on or intake.paused():
        return
    if status.backoff_until:
        until = datetime.fromisoformat(status.backoff_until)
        if now < (until if until.tzinfo else until.replace(tzinfo=UTC)):
            return
    api = intake.api_factory()
    if api is None:
        return
    state = PumpState.load(core)
    if state.waiting(now):
        return
    try:
        await outbox.pump(api)
    except RateLimited as exc:
        wait = max(exc.retry_at, now + timedelta(seconds=1))
        PumpState(iso(wait), state.failures, "rate limited by GitHub").save(core)
    except GitHubError as exc:
        n = state.failures + 1
        delay = min(BACKOFF_SECONDS * 2 ** (n - 1), MAX_BACKOFF_SECONDS)
        PumpState(iso(now + timedelta(seconds=delay)), n, str(exc)[:ERROR_MAX]).save(
            core
        )
    else:
        if state.until or state.failures or state.error:
            PumpState().save(core)
