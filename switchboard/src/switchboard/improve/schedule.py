"""The improvement jobs on Phase 1's job runner (P5a Task 9, decision I3).

Three jobs check often and run a helper only when its `*_every_days` is due:

- `improve_miner`: mining is code and always runs when due; then the cheap
  labelling of new findings and the weekly digest.
- `improve_scout`: `scout.collect` on EVERY tick (Scout's budget and timeout
  are enforced there), then a start when due.
- `improve_ux`: screenshots and axe are code and always run when due; the
  model judging inside is gated.
- asks Task 2: `improve_asks` (unless `improve.asks_enabled` is off): the
  asks check is code and always runs when due; its ideas are labelled by the
  miner job's `label_new`.
- 032 Task 3: `improve_study` (unless `improve.study_enabled` is off): the
  Research Scout. Every tick: collect a finished study, the week's sources
  (discovery, follow-ups) once, Friday's Upgrade digest, then a study start
  Monday to Thursday behind the same gate.
- 033 Task 3: `improve_prefs`: the signals, the preferences memory's Core
  lines (unless `improve.prefs_enabled` is off), proposed prompt and
  checklist changes, and the auto-start of an earned category (only with
  `improve.auto_start` on). Code only: no model is called.

Every model step goes through one gate, `may_spend`: false outside the
spare-quota window, while a delivery waits, or when it would cross the weekly
cap (recorded spend plus a running Scout's cost so far). A run's usage reaches
Core only when a turn ends, so a running Scout counts at turn end; what bounds
it meanwhile is the SDK hard limit on its session (`scout.run_budget`, P5a
final R16), plus `improve.scout_max_minutes`. A step the gate skipped
is not marked done, so the next tick in a later window retries it. A fourth
job syncs the bucket list when the file changes (mtime) and every 10 minutes.

A helper is "done" when kv `improve.<job>.done` holds the time it last ran to
completion; the runner's own `last_run` stamp only paces the checks.

`recover_starting` is the startup hook (ruling R10): a finding a crash left in
`starting` goes back to `new`, or (P5a final) to `started`/`done` when its
delivery is live or delivered.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.config import ImproveSettings
from switchboard.core.model_call import ModelClient
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.improve import (  # asks Task 2: asks
    asks,
    bucket,
    label,
    miner,
    prefs,  # 033 Task 3
    proposals,
    scout,
    spare,
    store,
    study,  # 032 Task 3
    study_store,  # 032 Task 3
    ux,
)
from switchboard.jobs import spare_quota
from switchboard.jobs.runner import Job, JobRunner

log = logging.getLogger(__name__)

CHECK_EVERY = timedelta(hours=1)
SCOUT_EVERY = timedelta(minutes=10)  # collect must see a Scout's budget and timeout
BUCKET_EVERY = timedelta(seconds=30)  # polls the mtime
BUCKET_SYNC_EVERY = timedelta(minutes=10)
DONE = "improve.{}.done"
BUCKET_SIG = "improve.schedule.bucket_sig"  # P5a final: not under bucket.KEY
BUCKET_SYNCED = "improve.schedule.bucket_synced"  # P5a final
UX_PENDING = "improve.ux.model_pending"  # kv: the model step awaits a window
SCOUT_EST_USD = 1.0  # one Scout run, for the gate (its own budget is the rest)
STUDY_EST_USD = 2.0  # 032 Task 3: one study, for the gate (its budget bounds it)
UX_PREFLIGHT_USD = 0.10  # a retry waits for a window a UX judging could fit in


def may_spend(
    core: Core,
    settings: ImproveSettings,
    account: str | None,
    est_usd: float,
    *,
    now: datetime,
) -> tuple[bool, str]:
    """(True, "ok") when a model step costing about `est_usd` may run on
    `account`, else (False, the reason)."""
    reason = spare.spare_reason(core, settings, account, now, est_usd)
    return (True, "ok") if reason is None else (False, reason)


def due(core: Core, name: str, days: int, now: datetime) -> bool:
    stamp = core.get_kv(DONE.format(name))
    if stamp is None:
        return True
    try:
        return now - datetime.fromisoformat(stamp) >= timedelta(days=days)
    except ValueError:
        return True


def _mark_done(core: Core, name: str, now: datetime) -> None:
    core.set_kv(DONE.format(name), iso(now))


def recover_starting(core: Core) -> int:
    """Findings a crash left in `starting` (R10). Only that state moves: the
    guard is the store's `expect=`. Returns how many moved.
    P5a final: by the linked delivery, so a restart never makes a second one:
    live -> `started`, delivered -> `done`, none or dead (`proposals._dead`:
    a draft is reused by the next start) -> `new`."""
    n = 0
    moved: dict[str, int] = {}
    with core.tx():
        for row in store.findings(core.conn, state="starting"):
            wf = proposals._delivery(core, row)
            if proposals._dead(wf):
                to = "new"
            elif wf.status == "delivered":
                to = "done"
            else:
                to = "started"
            ok = store.set_state_tx(
                core.conn, row["id"], to, now=core.clock(), expect=("starting",)
            )
            n += ok
            moved[to] = moved.get(to, 0) + ok
    if n:
        log.warning("improve: finding(s) a crash left starting recovered: %s", moved)
    return n


class UnwiredUxJudge:
    """The UX model step has no real client yet: `core/model_call.py` makes
    tool-less text calls, with no image input. With no account the step is
    skipped ("no account") and the code-made axe findings stand."""

    def account(self) -> str | None:
        return None

    async def judge(self, prompt: str, *, images: Any, model: str) -> Any:
        raise ux.Unavailable("no image-capable model client")


class ImproveJobs:
    """The jobs' shared state. The model clients and transcript roots are
    attributes read at run time, so a test world swaps in its fakes."""

    def __init__(self, core: Core, engine: Any, config: Any) -> None:
        self.core, self.engine, self.config = core, engine, config
        self._running: set[str] = set()
        self.label_client: Any = ModelClient(core, config)
        self.ux_judge: Any = UnwiredUxJudge()
        self.capturer: Any = None  # ux.NodeCapturer when None
        self.miner_roots: Callable[[], list[Path]] = lambda: miner.default_roots(
            self.config
        )
        # 032 Task 3: the Research Scout's boundaries (a test world swaps them)
        self.study_cloner: Any = study.GitCloner()
        self.study_search: Any = study.GhSearch(config)
        # end 032 Task 3

    @property
    def settings(self) -> ImproveSettings:
        return self.config.settings.improve  # type: ignore[no-any-return]

    def register(self, runner: JobRunner) -> None:
        if not self.settings.enabled:
            return
        jobs: list[tuple[str, timedelta, Callable[..., Any]]] = [
            ("improve_miner", CHECK_EVERY, self.run_miner),
            ("improve_scout", SCOUT_EVERY, self.run_scout),
            ("improve_ux", CHECK_EVERY, self.run_ux),
            ("improve_bucket", BUCKET_EVERY, self.run_bucket),
        ]
        # asks Task 2
        if self.settings.asks_enabled:
            jobs.append(("improve_asks", CHECK_EVERY, self.run_asks))
        # end asks Task 2
        # 032 Task 3
        if self.settings.study_enabled:
            jobs.append(("improve_study", SCOUT_EVERY, self.run_study))
        # end 032 Task 3
        jobs.append(("improve_prefs", CHECK_EVERY, self.run_prefs))  # 033 Task 3
        for name, every, run in jobs:
            runner.register(Job(name, every, self._guarded(name, run)))

    def _guarded(self, name: str, run: Callable[..., Any]) -> Callable[..., Any]:
        """One run of a job at a time, however it is called (the runner's tick,
        a direct call): a call that finds its name running returns at once."""

        async def guarded(core: Core, now: datetime) -> None:
            if name in self._running:
                log.debug("%s is still running; skipped", name)
                return
            self._running.add(name)
            try:
                await run(core, now)
            finally:
                self._running.discard(name)

        return guarded

    # --- Miner ---------------------------------------------------------------

    async def run_miner(self, core: Core, now: datetime) -> None:
        s = self.settings
        # Each step on its own: one failure never skips the rest.
        if due(core, "miner", s.miner_every_days, now):
            try:
                await miner.run_miner(
                    core, self.config.settings, self.miner_roots(), now=now
                )
                _mark_done(core, "miner", now)
            except Exception:
                log.exception("improve miner: mining failed")
        try:
            # Every tick, window or not: it waits (writes nothing) when the
            # gate is closed, so a step skipped in one window is retried.
            await label.label_new(core, self.label_client, s, now=now)
        except Exception:
            log.exception("improve miner: labelling failed")
        try:
            proposals.weekly_digest(core)
        except Exception:
            log.exception("improve miner: weekly digest failed")

    # asks Task 2 ---------------------------------------------------------------

    async def run_asks(self, core: Core, now: datetime) -> None:
        """Code only, so it always runs when due; its ideas are labelled by
        `run_miner`'s `label_new` (every tick, behind the gate)."""
        manager = getattr(self.engine, "manager", None)
        if manager is None or not due(core, "asks", self.settings.asks_every_days, now):
            return
        asks.run_asks(core, manager, self.settings, now)
        _mark_done(core, "asks", now)

    # end asks Task 2

    # --- Scout ---------------------------------------------------------------

    async def run_scout(self, core: Core, now: datetime) -> None:
        await scout.collect(core, self.engine, now=now)  # every tick
        s = self.settings
        if not due(core, "scout", s.scout_every_days, now):
            return
        if core.get_kv(scout.PENDING_KEY) is not None:
            return
        if study_store.studying(core.conn) is not None:  # 032 Task 3: one at a time
            return
        # The one shared gate, on the account Scout would run on.
        account = spare_quota.open_account(
            core, now, "claude", self.config.settings.usage_skip_percent
        )
        ok, why = may_spend(core, s, account, SCOUT_EST_USD, now=now)
        if not ok:
            log.debug("scout: skipped, %s", why)
            return
        task_id = await scout.run_scout(
            core, self.engine, self.config.settings, now=now, account=account
        )
        if task_id is not None:  # refused by Scout itself: retried next tick
            _mark_done(core, "scout", now)

    # 032 Task 3: the Research Scout ---------------------------------------------

    async def run_study(self, core: Core, now: datetime) -> None:
        """Each step on its own: one failure never skips the rest."""
        try:
            await study.collect(core, self.engine, now=now)
        except Exception:
            log.exception("study: collecting failed")
        try:
            await study.weekly_sources(core, self.config, self.study_search, now=now)
        except Exception:
            log.exception("study: discovery or follow-ups failed")
        try:
            proposals.upgrade_digest(core, now)
        except Exception:
            log.exception("study: the Upgrade digest failed")
        if not study.study_day(now) or study_store.next_queued(core.conn) is None:
            return
        if study_store.studying(core.conn) is not None:
            return
        account = spare_quota.open_account(
            core, now, "claude", self.config.settings.usage_skip_percent
        )
        ok, why = may_spend(core, self.settings, account, STUDY_EST_USD, now=now)
        if not ok:
            log.debug("study: skipped, %s", why)
            return
        await study.run_study(
            core, self.engine, self.config.settings, now=now, account=account,
            cloner=self.study_cloner,
        )  # fmt: skip

    # end 032 Task 3

    # 033 Task 3: what Switchboard learned, then earned (sb/improve/prefs.py)

    async def run_prefs(self, core: Core, now: datetime) -> None:
        await prefs.run(core, self.engine, self.config, now)

    # end 033 Task 3

    # --- UX ------------------------------------------------------------------

    async def run_ux(self, core: Core, now: datetime) -> None:
        s = self.settings
        if not due(core, "ux", s.ux_every_days, now):
            # Only the model step is missing: take screenshots again only when
            # a window it fits in is open.
            if core.get_kv(UX_PENDING) is None:
                return
            ok, _ = may_spend(
                core, s, self.ux_judge.account(), UX_PREFLIGHT_USD, now=now
            )
            if not ok:
                return
        await ux.run_ux(core, s, now=now, judge=self.ux_judge, capturer=self.capturer)
        _mark_done(core, "ux", now)  # the code steps are done either way
        skipped = "model skipped" in (core.get_kv(ux.LAST_KEY) or "")
        core.set_kv(UX_PENDING, "1" if skipped else None)

    # --- bucket list -----------------------------------------------------------

    async def run_bucket(self, core: Core, now: datetime) -> None:
        path = bucket.signature(bucket.bucket_path(self.config))
        sig = repr(path)
        stamp = core.get_kv(BUCKET_SYNCED)
        stale = True
        if stamp is not None:
            try:
                stale = now - datetime.fromisoformat(stamp) >= BUCKET_SYNC_EVERY
            except ValueError:
                stale = True
        if not stale and core.get_kv(BUCKET_SIG) == sig:
            return
        bucket.sync(core, self.config, bucket.bucket_path(self.config))
        core.set_kv(BUCKET_SIG, sig)
        core.set_kv(BUCKET_SYNCED, iso(now))
