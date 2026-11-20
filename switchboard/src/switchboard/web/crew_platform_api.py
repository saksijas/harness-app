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
- (088 T17) `GET /crew-platform/loops` -> `[CrewLoopOut]`: this host's loops
  (crew's policy and every loop Switchboard ran), from the database and
  crew's stored `loops` read (`crew_view`). `GET /crew-platform/fleet` ->
  `CrewFleetOut`: crew's stored `status --fleet` read. `GET
  /crew-platform/ticks?limit=50` -> the newest `crew.tick` lines, each with
  the loop it names (089); `&loop=<fleet name>` keeps one loop's lines. A
  read never runs crew.
- (088 T17) `POST /crew-platform/loops/{name}/start` -> 202 `{loop_id}`: a
  loop held off (crew has no command that lifts a person's own `off`)
  launched through `crew_loops.request_launch` with crew's own
  `launch_prompt`. 404 for a loop the policy does not have; 409 while the
  host is not `running` or while the loop is live.

Mounted inside `api_router`: the login and same-origin guards apply.
"""

import re
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from switchboard.channels.crew_cards import GONE, ask_key
from switchboard.core import (  # 088 T17
    crew_host,
    crew_loops,
    crew_verdicts,  # 088 T9
    crew_view,
    job_store,
    sittings,
)
from switchboard.core import crew_platform_actions as actions
from switchboard.core import crew_platform_store as store
from switchboard.core.crew_platform import CrewPlatformError, NeedItem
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
    # ask cards: the description (cut), link, author login and files (cut)
    body: str | None = None
    url: str | None = None
    author: str | None = None
    files: list[crew_verdicts.VerdictFile] = Field(default_factory=list)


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
    options: list[str] = Field(default_factory=list)  # ask cards


# ask cards: an ask may end its question with crew's separator and a list,
# `Which cache? · options: Redis | Memcached | none` (crew's parser keeps the
# tail in the question). The card gets the question without it and the list;
# the stored item is untouched, so ask ids and rulings still match.
_OPTIONS = re.compile(r"\s·\s*options:\s*(?P<list>[^·]+)$", re.IGNORECASE)
OPTIONS_MAX = 8


def split_options(question: str) -> tuple[str, list[str]]:
    """(the question, its options); fewer than two options is no list."""
    m = _OPTIONS.search(question)
    if not m:
        return question, []
    options = list(dict.fromkeys(o.strip() for o in m["list"].split("|") if o.strip()))
    if len(options) < 2:
        return question, []
    return question[: m.start()].rstrip(), options[:OPTIONS_MAX]


# end ask cards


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


# 088 T17: the crew view
LIVE = ("requested", "starting", "busy", "idle", "waiting")
LoopStatus = Literal[
    "none", "requested", "starting", "busy", "idle", "waiting", "exited", "stopped"
]


class CrewLoopOut(BaseModel):
    """A loop of this host. `role`, `ceiling` and `code` are crew's (its last
    `loops` read: `loop_role`, `rotate_at`, the record's stop code), else
    null; `status` is Switchboard's (`none`: never run here)."""

    id: str | None
    name: str
    role: str
    status: LoopStatus
    park_condition: str | None
    code: str | None
    account: str | None
    account_usage_pct: int | None
    context_tokens: int | None
    ceiling: int | None
    job: str | None  # crew's roster read of the loop's work
    last_line: str | None
    next_step: str | None  # the newest tick line naming the loop
    run_id: str | None
    startable: bool  # in the policy, not live, and the host is running


class CrewFleetLoopOut(BaseModel):
    name: str
    role: str
    state: str
    since: str | None = None
    host: str | None = None
    work: str | None = None
    last: str | None = None
    last_at: str | None = None


class CrewFleetPersonOut(BaseModel):
    person: str
    loops: list[CrewFleetLoopOut]


class CrewFleetOut(BaseModel):
    as_of: str | None
    refreshing: bool
    stale_since: str | None
    stale_reason: str | None
    people: list[CrewFleetPersonOut]
    lines: list[str]  # crew's own `status --fleet` text


class CrewTickOut(BaseModel):
    at: str
    tick: str | None
    step: str | None
    line: str
    loop: str | None = None  # 089: the loop the line names (its fleet name)


class CrewLoopStartOut(BaseModel):
    loop_id: str
    name: str


def _park(code: str | None) -> str | None:
    head = "parked:"
    return code[len(head) :].strip() if code and code.startswith(head) else None


def crew_loops_out(manager: Any) -> list[CrewLoopOut]:
    """The loops rows (also the orchestrator's `crew_loops`). Reads only."""
    from switchboard.web.workspace_api import last_line

    core = manager.core
    config = manager.config
    person = config.settings.crew_platform.person or ""
    policy = crew_view.policy_loops(config) if person else {}
    keys = crew_view.loop_keys(core, config)  # 089: shared with the tick log
    newest: dict[str, Any] = {}
    status: dict[str, str] = {r["id"]: r["status"] for r in crew_loops.list_rows(core)}
    for row in core.conn.execute(
        "SELECT * FROM crew_loops ORDER BY started_at IS NULL,"
        " started_at DESC, rowid DESC"
    ).fetchall():
        newest.setdefault(row["name"], row)
    names = list(keys)
    info = crew_view.loops_info(core)
    fleet_doc, _at, _stale, _why = crew_view.fleet(core)
    work = {
        lp.name.casefold(): lp.work
        for p in (fleet_doc.people if fleet_doc else [])
        for lp in p.loops
    }
    steps = crew_view.next_steps(core, {n: keys[n] for n in names})
    running = crew_host.state(core) == "running"
    out = []
    for name in names:
        row = newest.get(name)
        li = info.loops.get(keys[name]) if info else None
        rec = li.record if li else None
        st = status.get(row["id"], "none") if row is not None else "none"
        code = rec.code if rec is not None and rec.stopped_at else None
        if code is None and rec is None and row is not None and st == "stopped":
            code = row["code"]
        run_id = row["run_id"] if row is not None else None
        out.append(
            CrewLoopOut(
                id=row["id"] if row is not None else None,
                name=name,
                role=li.role if li else crew_loops.role_of(name),
                status=st,  # type: ignore[arg-type]
                park_condition=_park(code),
                code=code,
                account=row["account"] if row is not None else None,
                account_usage_pct=crew_view.usage_pct(
                    core, row["account"] if row is not None else None
                ),
                context_tokens=row["context_tokens"] if row is not None else None,
                ceiling=li.ceiling if li else None,
                job=work.get(name.casefold()),
                last_line=(last_line(core, run_id) or None) if run_id else None,
                next_step=steps.get(name),
                run_id=run_id,
                startable=running and name in policy_names(policy, person)
                and st not in LIVE,
            )
        )  # fmt: skip
    return out


def policy_names(policy: dict[str, str], person: str) -> set[str]:
    return {crew_view.fleet_name(person, k) for k in policy}


def crew_fleet_out(core: Any) -> CrewFleetOut:
    doc, as_of, stale, why = crew_view.fleet(core)
    people = [
        CrewFleetPersonOut(
            person=p.person,
            loops=[CrewFleetLoopOut(**lp.model_dump()) for lp in p.loops],
        )
        for p in (doc.people if doc else [])
    ]
    return CrewFleetOut(
        as_of=as_of, refreshing=crew_view.refreshing(core), stale_since=stale,
        stale_reason=why if stale else None, people=people,
        lines=doc.lines if doc else [],
    )  # fmt: skip


# end 088 T17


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
            question, options = split_options(item.question)  # ask cards
            groups[group].append(
                CrewAskOut(
                    **{**item.model_dump(), "question": question},
                    actions=_actions(item, access) if who == me else [],
                    verdict=_verdict(item, prs),  # 088 T10
                    options=options,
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

    # 088 T17: the crew view's reads, and Start for a held loop
    @router.get("/crew-platform/loops")
    async def loops() -> list[CrewLoopOut]:
        return crew_loops_out(manager)

    @router.get("/crew-platform/fleet")
    async def fleet() -> CrewFleetOut:
        return crew_fleet_out(core)

    @router.get("/crew-platform/ticks")
    async def ticks(
        limit: int = Query(50, ge=1, le=500), loop: str | None = None
    ) -> list[CrewTickOut]:
        # 089: each line names its loop; `loop` keeps only that loop's lines
        keys = crew_view.loop_keys(core, manager.config)
        return [CrewTickOut(**t) for t in crew_view.ticks(core, limit, keys, loop)]

    @router.post(
        "/crew-platform/loops/{name}/start",
        status_code=202,
        responses={404: {}, 409: {}, 502: {}},
    )
    async def start_loop(name: str) -> CrewLoopStartOut:
        on()
        config = manager.config
        person = settings().person or ""
        policy = crew_view.policy_loops(config)
        key = crew_view.local_key(person, name)
        if name not in policy_names(policy, person) or key not in policy:
            raise HTTPException(404, f"{name} is not one of your crew's loops.")

        def refuse() -> None:
            host = crew_host.state(core)
            if host != "running":
                raise HTTPException(
                    409, f"Your crew is {host}: resume it before starting a loop."
                )
            if any(
                r["name"] == name and r["status"] in LIVE
                for r in crew_loops.list_rows(core)
            ):
                raise HTTPException(409, f"{name} is already running.")

        refuse()
        try:
            prompt = await actions._platform(manager).launch_prompt(
                key, person, policy[key]
            )
        except CrewPlatformError as exc:
            raise HTTPException(502, f"crew: {exc.reason}") from exc
        refuse()  # again: a tick or a second click may have launched it
        loop_id = crew_loops.request_launch(
            core, name, prompt, crew_loops.account_for(config.settings, name), None
        )
        core.record_event(
            crew_view.SUBJECT, name, "crew.loop.start", loop_id=loop_id,
            by="operator", via="web",
        )  # fmt: skip
        return CrewLoopStartOut(loop_id=loop_id, name=name)

    # end 088 T17

    return router
