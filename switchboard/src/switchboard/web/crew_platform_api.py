"""088 T8: the Crew desk API, over the platform repo's `crew needs` snapshot.

- `GET /crew-platform/inbox?person=` -> `CrewInboxOut`: the latest stored snapshot
  (`crew_platform_store.latest`), one person's slice grouped as T2, past due,
  open, alarms and decided, minus the asks skipped locally. Your own slice
  carries each card's actions; another person's is read-only (`actions: []`).
  `badge` counts only your slice: T2, past due and alarms. A read never runs
  crew.py.
- `POST /crew-platform/rule` -> 202 `{job_id}` through
  `crew_platform_actions.start_rule` (409 while a ruling for the ask runs, 422
  for Apply default with no default). Retry Slack is the same POST again.
- `POST /crew-platform/rule/bulk {ask_ids}` -> 202 `{job_id}`: Apply default
  for each, in sequence. 422 when any id is T2 (or has no default) in the
  latest snapshot, and then nothing runs.
- `POST /crew-platform/skip {ask_id}` -> 204: hidden until the ask changes.
- `POST /crew-platform/refresh` -> 202 `{job_id}`: one `crew needs` run now.
- `POST /crew-platform/verdict {pr, cls, seen_sha}` -> 202 `{job_id}` (088 T9):
  approves one PR's verdict (`crew_verdicts.approve`); 403 when your login is
  not listed for the class, 409 while one for the PR runs. No bulk form.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from switchboard.channels.crew_cards import GONE, ask_key
from switchboard.core import crew_platform_actions as actions
from switchboard.core import crew_platform_store as store
from switchboard.core import (
    crew_verdicts,  # 088 T9
    job_store,
    sittings,
)
from switchboard.core.crew_platform import NeedItem
from switchboard.core.store import iso
from switchboard.jobs import crew_platform_jobs
from switchboard.web.jobs_api import JobAcceptedOut, accepted

# 088 R2: no rec, forward or reverse (forms the protocol does not have)
Action = Literal["default", "answer", "skip", "verdict"]
GROUPS: dict[str, tuple[str, ...]] = {
    "t2": ("T2",),
    "past_due": ("T1-past", "T1-unreadable"),
    "open": ("T1",),
    "alarms": ("alarm",),
    "decided": ("decided",),
}
BADGE_GROUPS = ("t2", "past_due", "alarms")
T2_IN_BULK = "A T2 ask is answered one at a time."
BULK_KIND = "crew_platform.rule.bulk"
REFRESH_KIND = "crew_platform.refresh"
VERDICT_KIND = "crew_platform.verdict"  # 088 T9


# 088 T10
class CrewVerdictOut(BaseModel):
    """A verdict ask's PR: class and sha from the ask, the rest as the refresh
    job last read it (`gh pr view`); null details when not read."""

    pr: int
    cls: str
    sha: str
    title: str | None = None
    head_sha: str | None = None
    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None


def _verdict(item: NeedItem, prs: dict[int, Any]) -> CrewVerdictOut | None:
    v = crew_verdicts.verdict_of(item)
    if v is None:
        return None
    details = prs.get(v[0])
    return CrewVerdictOut(
        pr=v[0], cls=v[2], sha=v[1], **(details.model_dump() if details else {})
    )


# end 088 T10


class CrewAskOut(BaseModel):
    """A `NeedItem` in the API's snake_case, plus what the card may do."""

    person: str
    issue: str | None = None
    kind: str
    question: str
    default: str | None = None
    by_date: str | None = None
    age_hours: float | None = None
    pr: Any = None
    subject: str | None = None
    ask_id: str | None = None
    title: str | None = None
    url: str | None = None
    actions: list[Action] = Field(default_factory=list)
    verdict: CrewVerdictOut | None = None  # 088 T10


class CrewInboxGroupsOut(BaseModel):
    t2: list[CrewAskOut] = Field(default_factory=list)
    past_due: list[CrewAskOut] = Field(default_factory=list)
    open: list[CrewAskOut] = Field(default_factory=list)
    alarms: list[CrewAskOut] = Field(default_factory=list)
    decided: list[CrewAskOut] = Field(default_factory=list)


class CrewInboxOut(BaseModel):
    as_of: str | None
    refreshing: bool
    stale_since: str | None
    stale_reason: str | None = None  # 088 T11
    next_sitting: str
    unread: list[str]
    people: list[str]
    person: str
    mine: bool
    badge: int
    groups: CrewInboxGroupsOut


class CrewBulkIn(BaseModel):
    ask_ids: list[str] = Field(min_length=1, max_length=100)


class CrewSkipIn(BaseModel):
    ask_id: str


# 088 T9
class CrewVerdictIn(BaseModel):
    pr: int = Field(gt=0)
    cls: str = Field(min_length=1, max_length=40)
    seen_sha: str = Field(pattern=r"^[0-9a-fA-F]{4,40}$")


# end 088 T9


def _actions(item: NeedItem, access: tuple[dict, str | None]) -> list[Action]:
    """The card's actions in your own slice. A verdict wait (an item with a
    `pr`) gets only `verdict`, and only when your login may approve it."""
    # 088 T9
    if item.pr is not None:
        verdict = crew_verdicts.verdict_of(item)
        ok = verdict is not None and crew_verdicts.can_approve(
            access[0], verdict[2], access[1]
        )
        return ["verdict"] if ok else []
    # end 088 T9
    if ask_key(item) is None or item.kind in ("alarm", "decided"):  # 088 R2
        return []
    out: list[Action] = []
    if item.kind != "T2" and item.default:
        out.append("default")
    return [*out, "answer", "skip"]


def _group(kind: str) -> str | None:
    return next((g for g, kinds in GROUPS.items() if kind in kinds), None)


def _visible(core: Any, items: list[NeedItem]) -> list[NeedItem]:
    skipped = store.skipped(core)
    return [
        i for i in items
        if (key := ask_key(i)) is None or (key, store.skip_marker(i)) not in skipped
    ]  # fmt: skip


def _find(core: Any, ask_id: str) -> NeedItem | None:
    doc, _as_of, _stale = store.latest(core)
    return next((i for i in (doc.items if doc else []) if ask_key(i) == ask_id), None)


def crew_platform_router(manager: Any) -> APIRouter:
    router = APIRouter()
    core = manager.core

    def settings() -> Any:
        return manager.config.settings.crew_platform

    def on() -> None:
        if not settings().enabled:
            raise HTTPException(
                409, "crew_platform is off (crew_platform.enabled: false)."
            )

    @router.get("/crew-platform/inbox")
    async def inbox(person: str | None = None) -> CrewInboxOut:
        me = settings().person or ""
        who = person or me
        doc, as_of, stale = store.latest(core)
        items = _visible(core, doc.items if doc else [])
        access = crew_verdicts.access(core)  # 088 T9
        prs = crew_verdicts.pr_details(core)  # 088 T10
        groups: dict[str, list[CrewAskOut]] = {g: [] for g in GROUPS}
        badge = 0
        for item in items:
            group = _group(item.kind)
            if group is None:
                continue
            if item.person == me and group in BADGE_GROUPS:
                badge += 1
            if item.person != who:
                continue
            groups[group].append(
                CrewAskOut(
                    **item.model_dump(),
                    actions=_actions(item, access) if who == me else [],
                    verdict=_verdict(item, prs),  # 088 T10
                )
            )
        people = sorted({i.person for i in (doc.items if doc else [])} | {me} - {""})
        return CrewInboxOut(
            as_of=as_of,
            refreshing=crew_platform_jobs.refreshing(core),
            stale_since=stale,
            stale_reason=store.stale_reason(core) if stale else None,  # 088 T11
            next_sitting=iso(sittings.next_sitting(core.clock())),
            unread=doc.unread if doc else [],
            people=people,
            person=who,
            mine=who == me,
            badge=badge,
            groups=CrewInboxGroupsOut(**groups),
        )

    @router.post(
        "/crew-platform/rule",
        status_code=202,
        responses={409: {}, 422: {}},
    )
    async def rule(body: actions.RuleIn) -> JobAcceptedOut:
        on()
        try:
            job = actions.start_rule(manager, body)
        except actions.RuleBusy as exc:
            raise HTTPException(409, str(exc)) from exc
        except actions.NoDefault as exc:
            raise HTTPException(422, str(exc)) from exc
        return accepted(job)  # type: ignore[return-value]

    @router.post(
        "/crew-platform/rule/bulk",
        status_code=202,
        responses={409: {}, 422: {}},
    )
    async def rule_bulk(body: CrewBulkIn) -> JobAcceptedOut:
        on()
        ask_ids = list(dict.fromkeys(body.ask_ids))
        found = {a: _find(core, a) for a in ask_ids}
        if any(i is not None and i.kind == "T2" for i in found.values()):
            raise HTTPException(422, T2_IN_BULK)
        missing = [a for a, i in found.items() if i is None or not i.default]
        if missing:
            raise HTTPException(422, f"No default to apply: {', '.join(missing)}")
        # The defaults are the ones the request saw: each rule job refreshes the
        # snapshot, and a later read must not change what this bulk applies.
        defaults = {a: i.default for a, i in found.items() if i is not None}

        async def run() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for ask_id in ask_ids:  # in sequence: one `crew rule` at a time
                one = actions.RuleIn(
                    ask_id=ask_id, answer=defaults[ask_id] or "", how="in-writing"
                )
                try:
                    job = actions.start_rule(manager, one)
                except (actions.RuleBusy, actions.NoDefault) as exc:
                    out.append(
                        {"ask_id": ask_id, "status": "refused", "error": str(exc)}
                    )
                    continue
                task = core._job_tasks.get(job.id)
                if task is not None:
                    await task
                done = job_store.get(core, job.id)
                out.append(
                    {
                        "ask_id": ask_id,
                        "status": done.status if done else "failed",
                        "error": done.error if done else None,
                        "result": done.result if done else None,
                    }
                )
            return out

        return accepted(  # type: ignore[return-value]
            core.start_job(BULK_KIND, ",".join(ask_ids), run)
        )

    @router.post("/crew-platform/skip", status_code=204, responses={404: {}})
    async def skip(body: CrewSkipIn) -> Response:
        item = _find(core, body.ask_id)
        if item is None:
            raise HTTPException(404, GONE)
        store.skip(core, body.ask_id, store.skip_marker(item))
        with core.tx():
            core._event(
                "crew_platform", body.ask_id, "crew_platform.skipped",
                ask_id=body.ask_id, until_changed=True,
            )  # fmt: skip
        return Response(status_code=204)

    @router.post("/crew-platform/refresh", status_code=202, responses={409: {}})
    async def refresh() -> JobAcceptedOut:
        on()
        platform = actions._platform(manager)

        async def run() -> None:
            await crew_platform_jobs.refresh_now(
                core, manager.config, platform, getattr(manager, "gh_runner", None)
            )  # 088 T9

        return accepted(  # type: ignore[return-value]
            core.start_job(REFRESH_KIND, "now", run)
        )

    # 088 T9: one PR at a time, from the web only (never bulk, never Telegram)
    @router.post(
        "/crew-platform/verdict",
        status_code=202,
        responses={403: {}, 409: {}},
    )
    async def verdict(body: CrewVerdictIn) -> JobAcceptedOut:
        on()
        classes, login = crew_verdicts.access(core)
        if not crew_verdicts.can_approve(classes, body.cls, login):
            raise HTTPException(
                403,
                f"Your GitHub login ({login or 'not read yet'}) is not listed "
                f"for {body.cls} in .github/verdict-classes.json.",
            )
        # 088 R2: the review body names you as crew does (whoami), never config
        person = crew_verdicts.name(core)
        if person is None:
            raise HTTPException(
                409, "Your name is not read yet (Slack auth.test): refresh the desk."
            )
        config = manager.config
        cp = settings()
        repo = next((r for r in config.repos if r.alias == cp.repo), None)
        if repo is None or not repo.github:
            raise HTTPException(409, f"Repo {cp.repo} has no `github:` (owner/name).")
        subject = f"pr:{body.pr}"
        open_ = job_store.find_open(core, VERDICT_KIND, subject)
        if open_ is not None:
            live = core._job_tasks.get(open_.id)
            if live is not None and not live.done():
                raise HTTPException(409, f"An approval of #{body.pr} is running.")
        runner = getattr(manager, "gh_runner", None) or crew_verdicts.run_cmd

        async def run() -> dict[str, Any]:
            result = await crew_verdicts.approve(
                repo.github, body.pr, body.cls, body.seen_sha,
                gh_env=crew_verdicts.gh_env(cp), runner=runner,
                gh=crew_verdicts._gh(config), person=person,
            )  # fmt: skip
            with core.tx():
                core._event(
                    "crew_platform", subject, "crew_platform.verdict",
                    pr=body.pr, cls=body.cls, seen_sha=body.seen_sha,
                    ok=result.ok, reason=result.reason, head=result.head,
                )  # fmt: skip
            if result.ok:  # as a ruling does: the desk drops the ask sooner
                await crew_platform_jobs.refresh_now(
                    core, config, actions._platform(manager), runner
                )
            return result.model_dump()

        return accepted(  # type: ignore[return-value]
            core.start_job(VERDICT_KIND, subject, run)
        )

    # end 088 T9

    return router
