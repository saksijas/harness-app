"""Stack review intake (M4b spec §2, §3, §8.2; plan Task 11).

Every refusal is a `StackRefused` (reason and fix, for the operator) raised
before any row is written. The snapshot is taken synchronously, before the
transaction: `gh pr view` per PR (read-only, Task 4), one fetch into
`refs/switchboard/stack/<ss>/` through the engine's `RemoteAuth` (ruling
S1), then the measurement (Task 5). A head that moved between the read and
the fetch (`Moved`) or a `refs/pull` lagging its branch (`RefLag`) is retried
once (ATTEMPTS), then refused. Everything that follows (the review, its
task and `review_stack` workflow, the snapshot and its PR rows, the first
step) is one `core.tx()`, then the engine is kicked.

Threads: git (repo matching, the remote-config check, the fetch, the
measurement) runs in `asyncio.to_thread`, gh in subprocesses; SQLite is only
touched on the event loop.

M4 / M4L conventions kept:
- admission reuses M4's cached GitHub login check (`intake._check_github`)
  and RepoGuard, and refuses a repo whose .git/config steers remote calls
  (M7, `gitops.remote_config_problem`) before any network call;
- no substitution: a default persona whose runtime cannot run is refused;
- a user message creates, starts or reruns at most once: `message_id` is
  recorded on `stack.created` (create_review_tx) and `workflow.admitted`
  (admit_tx), checked before the network and again inside the transaction,
  and a retry returns the earlier result with `duplicate=True`;
- stack tasks carry a `task_sources` row of the `StackSource` ("stack_review"),
  which the app registers with `intake.register_source` for its life.

Read-only toward GitHub: nothing here pushes, comments or publishes.
"""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path  # M4S Task 4
from typing import TYPE_CHECKING, Any

from switchboard.config import Config, RepoConfig
from switchboard.core import persona_resolve, persona_store
from switchboard.core.github import GitHubError
from switchboard.core.models import Task
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.core.worktrees import WorktreeError
from switchboard.runtimes.env import GITHUB_ENVS  # M4S Task 4
from switchboard.workflow import (  # M5 Task 3: executors
    executors,
    gitops,
    records,
    transitions,
)
from switchboard.workflow import intake as m4_intake
from switchboard.workflow.stack import github_read, snapshot, urls
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack import transitions as stx
from switchboard.workflow.stack.types import (
    PrRef,
    SnapshotRow,
    StackRefused,
    TakenSnapshot,
)
from switchboard.workflow.stack.verdicts import SnapshotFacts, pr_step_input

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

KEYS = ("pr", "stack")  # workflows.personas keys (Task 2's PERSONA_SLOTS)
MODE = "review_stack"  # the persona mode, task mode and workflow kind
ATTEMPTS = 2  # a moved head or a lagging ref is read again once
SOURCE_NAME = "stack_review"
TITLE_LIMIT = m4_intake.TITLE_LIMIT
ERROR_ECHO = 300


@dataclass(frozen=True)
class StackPersonas:
    """Persona ids; None: the review_stack default."""

    pr: str | None = None
    stack: str | None = None


DEFAULT_PERSONAS = StackPersonas()


@dataclass(frozen=True)
class StackAdmission:
    repo: RepoConfig
    slug: str
    refs: tuple[PrRef, ...]
    personas: dict[str, str]
    runtimes: dict[str, str]


@dataclass(frozen=True)
class StackCreated:
    review_id: str
    task_id: str
    workflow_id: str
    snapshot_id: str | None
    started: bool
    # A retried user message: the earlier result, nothing new written.
    duplicate: bool = False


# --- the intake source ------------------------------------------------------------


class StackSource:
    """M4's IntakeSource for stack reviews. The brief is Switchboard-made
    (the canonical PR URLs, bottom first); nothing from GitHub is in it. A
    stack review never delivers (PublishStep refuses it), so `on_delivered`
    has nothing to do."""

    name = SOURCE_NAME
    # M4S Task 4 (spec §7.4, S18): the stack is read with Core's gh login
    # (gh_config_dir, GH_CONFIG_DIR per command); the GitHub names are
    # scrubbed from every worker.
    secret_envs: tuple[str, ...] = GITHUB_ENVS

    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        d = config.settings.gh_config_dir
        return () if d is None else (d,)

    # end M4S Task 4

    def capture(
        self, *, title: str, repo: str, refs: Sequence[PrRef], at: str
    ) -> m4_intake.Brief:
        return m4_intake.Brief(
            source=SOURCE_NAME,  # type: ignore[arg-type]  # M4's Literal
            external_ref=None,
            title=title[:TITLE_LIMIT],
            request=pr_list_text(refs),
            transcript=(),
            repo=repo,
            captured_at=at,
        )

    async def on_delivered(self, task: Task, receipt: dict) -> None:
        """Nothing: a stack review is never delivered."""


def pr_list_text(refs: Sequence[PrRef]) -> str:
    return "Pull requests, bottom first:\n" + "\n".join(f"- {r.url}" for r in refs)


# --- personas ---------------------------------------------------------------------


def resolve_personas_static(
    core: Core, chosen: StackPersonas
) -> tuple[dict[str, str], dict[str, str]]:
    """Role and archive checks only (drafts, the CLI). The default is
    resolved without availability, so an unavailable default is refused
    later, never swapped for a persona on another runtime."""
    ids: dict[str, str] = {}
    runtimes: dict[str, str] = {}
    for key in KEYS:
        pid = getattr(chosen, key)
        if pid is None:
            p = persona_resolve.default_persona(core, MODE)
            if p is None:
                raise StackRefused(
                    "persona",
                    "no persona can review stacks",
                    "restore the Stack Reviewer on the Personas page, or create a "
                    "persona with role review_stack",
                )
        else:
            try:
                p = persona_store.get_persona(core, pid)
            except NotFound:
                raise StackRefused(
                    "persona",
                    f"{key} persona {pid!r} does not exist",
                    "pick one from the persona list",
                ) from None
            if p.role != MODE:
                raise StackRefused(
                    "persona",
                    f"{key} persona {p.name} has role {p.role}; a stack review needs "
                    "role review_stack",
                    "pick a stack reviewer persona",
                )
            if p.archived:
                raise StackRefused(
                    "persona",
                    f"{key} persona {p.name} is archived",
                    "restore it on the Personas page, or pick an active stack "
                    "reviewer persona",
                )
        ids[key], runtimes[key] = p.id, p.runtime
    return ids, runtimes


def resolve_personas(
    engine: "DeliveryEngine", chosen: StackPersonas
) -> tuple[dict[str, str], dict[str, str]]:
    ids, runtimes = resolve_personas_static(engine.core, chosen)
    for key in KEYS:
        if reason := engine.manager.unavailable_reason(runtimes[key]):
            name = persona_store.get_persona(engine.core, ids[key]).name
            raise StackRefused(
                "persona",
                f"{key} persona {name}: {reason}",
                f"add a {runtimes[key]} account to accounts.yaml and log it in "
                "(`switchboard account login ALIAS`), or pick a stack reviewer "
                "persona on another runtime",
            )
    return ids, runtimes


# --- admission --------------------------------------------------------------------


def _from_m4(kind: str, exc: m4_intake.AdmissionRefused) -> StackRefused:
    return StackRefused(kind, exc.reason, exc.fix)


async def check_stack_admission(
    engine: "DeliveryEngine",
    items: Sequence[str],
    *,
    repo_alias: str | None,
    personas: StackPersonas,
) -> StackAdmission:
    """Every check that needs no PR data, in order; no writes. The only
    network call is M4's cached `gh api user`."""
    cfg = engine.config.settings.stack_review
    refs = urls.parse_pr_list(items, max_prs=cfg.max_prs)
    repo, slug = await urls.find_repo(engine.config, refs, alias=repo_alias)
    if problem := await engine.manager.repo_guard.problem(repo):
        raise _from_m4(
            "repo_guard",
            m4_intake._refused(
                problem, "run the commands above as root, then try again"
            ),
        )
    # M7 (drift Task 11): name the fix before any network call; the fetch
    # itself refuses it too (gitops._remote).
    if problem := await asyncio.to_thread(gitops.remote_config_problem, repo):
        raise _from_m4(
            "repo_guard", m4_intake._refused(problem, "check the repository")
        )
    ids, runtimes = resolve_personas(engine, personas)
    try:
        await m4_intake._check_github(engine)  # M4 decision 15: cached 60 s
    except m4_intake.AdmissionRefused as exc:
        raise _from_m4("github_off", exc) from None
    return StackAdmission(repo, slug, tuple(refs), ids, runtimes)


# --- the snapshot -----------------------------------------------------------------


async def take_snapshot(
    engine: "DeliveryEngine", adm: StackAdmission, snap_id: str
) -> TakenSnapshot:
    """Read, fetch and measure the stack (bounded by
    `stack_review.snapshot_timeout_seconds`). Writes no rows; the fetched
    refs under refs/switchboard/stack/<snap_id>/ stay (U21)."""
    limit = engine.config.settings.stack_review.snapshot_timeout_seconds
    try:
        async with asyncio.timeout(limit):
            return await _attempts(engine, adm, snap_id)
    except TimeoutError:
        raise StackRefused(
            "github_error",
            f"reading the stack took longer than {limit} s",
            "try again; if it keeps happening, check `switchboard doctor`",
        ) from None


async def _attempts(
    engine: "DeliveryEngine", adm: StackAdmission, snap_id: str
) -> TakenSnapshot:
    cfg = engine.config.settings.stack_review
    numbers = [r.number for r in adm.refs]
    for attempt in range(1, ATTEMPTS + 1):
        last = attempt == ATTEMPTS
        try:
            metas = await github_read.pr_views(
                engine.github, adm.slug, numbers, runner=engine.gh_runner
            )
        except (GitHubError, OSError) as exc:  # gh's stderr is never in exc
            raise StackRefused(
                "github_error",
                f"could not read the pull requests: {str(exc)[:ERROR_ECHO]}",
                "check `switchboard doctor` and try again",
            ) from None
        if (problem := snapshot.order_problems(metas)) is not None:
            raise problem
        try:
            fetched = await github_read.fetch_stack_async(
                engine, adm.repo, adm.slug, snap_id, metas
            )
            heads = {
                m.number: fetched.get(github_read.pull_ref(snap_id, m.number), "")
                for m in metas
            }
            tips = [
                fetched.get(github_read.base_ref_name(snap_id, k), "")
                for k in range(1, len(metas) + 1)
            ]
            return await asyncio.to_thread(
                snapshot.measure_stack,
                adm.repo,
                adm.slug,
                snap_id,
                metas,
                heads,
                tips,
                trusted=fetched.get(github_read.trusted_ref(snap_id), ""),  # C1
                max_commits=cfg.max_commits_per_pr,
                max_files=cfg.max_files_per_pr,
            )
        except snapshot.Moved as exc:
            if last:
                raise StackRefused(
                    "moved_while_reading",
                    f"PR #{exc.number} changed while Switchboard was reading it "
                    f"({ATTEMPTS} attempts)",
                    "wait until nobody is pushing to the stack, then try again",
                ) from None
        except snapshot.RefLag as exc:
            if last:
                raise StackRefused(
                    "ref_lag",
                    f"GitHub has not caught up with PR #{exc.prev}'s branch yet "
                    f"(PR #{exc.number} is based on it)",
                    "try again in a minute",
                ) from None
        except (WorktreeError, OSError, ValueError) as exc:
            # ValueError: git printed something that is not a SHA.
            raise StackRefused(
                "git_error",
                f"git could not read the stack: {str(exc)[:ERROR_ECHO]}",
                "check `switchboard doctor` and the repository, then try again",
            ) from None
    raise AssertionError("unreachable")


# --- one user message, one action -------------------------------------------------


def review_for_message(core: Core, message_id: str) -> str | None:
    """The stack review created, started or rerun from user message
    `message_id` (its `stack.created` or a snapshot workflow's
    `workflow.admitted` event names it), else None. For the orchestrator's
    duplicate guard (Task 13), like M4's `intake.delivery_for_message`."""
    row = core.conn.execute(
        "SELECT subject_id FROM events WHERE subject_type = 'stack_review'"
        " AND kind = 'stack.created' AND json_extract(data_json, '$.message_id') = ?"
        " ORDER BY id LIMIT 1",
        (message_id,),
    ).fetchone()
    if row is not None:
        return str(row[0])
    row = core.conn.execute(
        "SELECT s.review_id FROM stack_snapshots s JOIN events e"
        " ON e.subject_type = 'workflow' AND e.subject_id = s.workflow_id"
        " WHERE e.kind = 'workflow.admitted'"
        " AND json_extract(e.data_json, '$.message_id') = ?"
        " ORDER BY e.id LIMIT 1",
        (message_id,),
    ).fetchone()
    return str(row[0]) if row is not None else None


def _admitted_for_message(
    core: Core, review_id: str, message_id: str
) -> SnapshotRow | None:
    """The snapshot of `review_id` whose workflow message `message_id`
    admitted (a start or a rerun from it), else None."""
    row = core.conn.execute(
        "SELECT s.id FROM stack_snapshots s JOIN events e"
        " ON e.subject_type = 'workflow' AND e.subject_id = s.workflow_id"
        " WHERE s.review_id = ? AND e.kind = 'workflow.admitted'"
        " AND json_extract(e.data_json, '$.message_id') = ?"
        " ORDER BY e.id LIMIT 1",
        (review_id, message_id),
    ).fetchone()
    return srec.get_snapshot(core, row[0]) if row is not None else None


def _of_snapshot(ss: SnapshotRow, *, duplicate: bool) -> StackCreated:
    return StackCreated(
        ss.review_id, ss.task_id, ss.workflow_id, ss.id, True, duplicate
    )


def _existing(core: Core, review_id: str) -> StackCreated:
    """A review as it is now (for a duplicate create)."""
    latest = srec.latest_snapshot(core, review_id)
    if latest is not None:
        return _of_snapshot(latest, duplicate=True)
    rv = srec.get_review(core, review_id)
    task_id = rv.draft_task_id or ""
    wf = records.workflow_for_task(core, task_id)
    return StackCreated(review_id, task_id, wf.id if wf else "", None, False, True)


def _duplicate_create(core: Core, message_id: str | None) -> StackCreated | None:
    if not message_id:
        return None
    review_id = review_for_message(core, message_id)
    return _existing(core, review_id) if review_id is not None else None


def _duplicate_admit(
    core: Core, review_id: str, message_id: str | None
) -> StackCreated | None:
    if not message_id:
        return None
    ss = _admitted_for_message(core, review_id, message_id)
    return _of_snapshot(ss, duplicate=True) if ss is not None else None


# --- writes (inside one core.tx()) -----------------------------------------------


def _title(adm: StackAdmission) -> str:
    nums = ", ".join(f"#{r.number}" for r in adm.refs)
    return f"Stack review: {adm.slug} {nums}"[:TITLE_LIMIT]


def _new_task_and_workflow_tx(core: Core, adm: StackAdmission) -> tuple[str, str]:
    """The `review_stack` task (draft), its draft workflow and its brief."""
    task_id = new_id("t")
    title = _title(adm)
    core._insert_task(
        task_id,
        title,
        adm.repo.alias,
        body=pr_list_text(adm.refs),
        linear_id=None,
        runtime=adm.runtimes["pr"],
        queued=False,
        mode=MODE,
        persona_id=adm.personas["pr"],
        workflow=MODE,
        origin="workflow",  # repolish Task 24
    )
    wf_id = transitions.create_workflow_tx(
        core,
        task_id=task_id,
        personas=dict(adm.personas),
        cycle_cap=0,
        branch="",
        base_ref="",
        repo_slug=adm.slug,
        kind=MODE,
    )
    brief = StackSource().capture(
        title=title, repo=adm.repo.alias, refs=adm.refs, at=core.now()
    )
    core.conn.execute(
        "INSERT INTO task_sources (task_id, source, external_ref, brief_json,"
        " created_at) VALUES (?, ?, NULL, ?, ?)",
        (task_id, SOURCE_NAME, json.dumps(brief.to_json(), sort_keys=True), core.now()),
    )
    return task_id, wf_id


def _first_step(taken: TakenSnapshot) -> tuple[str, dict[str, Any]]:
    """`stack_gate` when any PR adds or changes agent config (the operator
    allows it first, spec §5), else the bottom PR's `review_pr`."""
    if taken.agent_config_paths:
        return "stack_gate", {
            "snapshot_id": taken.id,
            "count": len(taken.prs),
            "paths": [
                {"pr": p.number, "paths": list(p.agent_config_paths)}
                for p in taken.prs
                if p.agent_config_paths
            ],
        }
    return "review_pr", pr_step_input(SnapshotFacts.from_taken(taken), 1)


def _admit_snapshot_tx(
    core: Core,
    *,
    review_id: str,
    seq: int,
    task_id: str,
    wf_id: str,
    taken: TakenSnapshot,
    max_body: int,
    by: str,
    via: str,
    message_id: str | None,
    # M5 Task 3: the executor choice (None: python, "default")
    choice: executors.ExecutorChoice | None = None,
    # end M5 Task 3
) -> str:
    ss = stx.insert_snapshot_tx(
        core,
        review_id=review_id,
        seq=seq,
        task_id=task_id,
        wf_id=wf_id,
        taken=taken,
        max_body=max_body,
    )
    first, first_input = _first_step(taken)
    transitions.admit_tx(
        core,
        wf_id,
        by=by,
        via=via,
        start_sha=taken.combined_base_sha,
        message_id=message_id,
        first_step=first,
        first_input=first_input,
        # M5 Task 3
        executor=choice.executor if choice else "python",
        executor_version=choice.version if choice else None,
        executor_reason=choice.reason if choice else "default",
        # end M5 Task 3
    )
    return ss


def _draft_tx(
    core: Core, adm: StackAdmission, *, by: str, via: str, message_id: str | None
) -> StackCreated:
    review_id = stx.create_review_tx(
        core,
        repo=adm.repo.alias,
        slug=adm.slug,
        refs=adm.refs,
        personas=dict(adm.personas),
        by=by,
        via=via,
        message_id=message_id,
    )
    task_id, wf_id = _new_task_and_workflow_tx(core, adm)
    stx.set_draft_task_tx(core, review_id, task_id)
    return StackCreated(review_id, task_id, wf_id, None, False)


# P2 Task 8
def draft_in_tx(core: Core, adm: StackAdmission, *, by: str, via: str) -> StackCreated:
    """Inside the caller's `core.tx()`: the draft `create_draft` makes, so a
    caller can write more in the same transaction. `adm` is admission input
    the caller built outside (repo lookup runs git; personas read the db)."""
    if not core.conn.in_transaction:
        raise AssertionError("draft_in_tx needs core.tx()")
    return _draft_tx(core, adm, by=by, via=via, message_id=None)


# end P2 Task 8


# --- the entry points ---------------------------------------------------------------


def create_draft(
    core: Core,
    config: Config,
    items: Sequence[str],
    *,
    repo_alias: str | None,
    personas: StackPersonas,
    by: str,
    via: str,
) -> StackCreated:
    """No network, blocking (the CLI): URLs, the repo, the personas' roles.
    Starting re-checks everything. Not for the event loop (`repo_for` runs
    git); async callers use `create_stack_review(start=False)`."""
    refs = urls.parse_pr_list(items, max_prs=config.settings.stack_review.max_prs)
    repo, slug = urls.repo_for(config, refs, alias=repo_alias)
    ids, runtimes = resolve_personas_static(core, personas)
    adm = StackAdmission(repo, slug, tuple(refs), ids, runtimes)
    with core.tx():
        return _draft_tx(core, adm, by=by, via=via, message_id=None)


async def create_stack_review(
    engine: "DeliveryEngine",
    items: Sequence[str],
    *,
    repo: str | None = None,
    personas: StackPersonas = DEFAULT_PERSONAS,
    by: str,
    via: str,
    start: bool,
    message_id: str | None = None,
) -> StackCreated:
    """Admission, then (with `start`) the snapshot, then one transaction;
    kicks the engine when started. A retried `message_id` returns the
    earlier review (`duplicate=True`) without reading GitHub again."""
    core = engine.core
    if (dup := _duplicate_create(core, message_id)) is not None:
        return dup
    adm = await check_stack_admission(engine, items, repo_alias=repo, personas=personas)
    if not start:
        with core.tx():
            if (dup := _duplicate_create(core, message_id)) is not None:
                return dup
            return _draft_tx(core, adm, by=by, via=via, message_id=message_id)
    taken = await take_snapshot(engine, adm, new_id("ss"))
    max_body = engine.config.settings.stack_review.max_body_excerpt
    choice = executors.choose_for_admission(engine, "review_stack")  # M5 Task 3
    with core.tx():
        if (dup := _duplicate_create(core, message_id)) is not None:
            return dup  # a parallel call from the same message won
        review_id = stx.create_review_tx(
            core,
            repo=adm.repo.alias,
            slug=adm.slug,
            refs=adm.refs,
            personas=dict(adm.personas),
            by=by,
            via=via,
            message_id=message_id,
        )
        task_id, wf_id = _new_task_and_workflow_tx(core, adm)
        ss = _admit_snapshot_tx(
            core,
            review_id=review_id,
            seq=1,
            task_id=task_id,
            wf_id=wf_id,
            taken=taken,
            max_body=max_body,
            by=by,
            via=via,
            message_id=message_id,
            choice=choice,  # M5 Task 3
        )
    engine.kick(wf_id)
    return StackCreated(review_id, task_id, wf_id, ss, True)


def _review(core: Core, review_id: str):
    try:
        return srec.get_review(core, review_id)
    except NotFound:
        raise StackRefused(
            "not_found",
            f"stack review {review_id!r} does not exist",
            "open the stack review list and pick one",
        ) from None


def _items(rv) -> list[str]:
    return [str(p["url"]) for p in rv.prs]


# M4b final fix 7: a start or rerun reuses the stored PR list, so a list in
# the wrong order, or with a PR that is no longer open, can never succeed.
# The refusal names the way out: a new stack review, in the suggested order
# (or without the closed PR), which the dashboard offers prefilled.
DEAD_ENDS = ("wrong_order", "not_open")


def _way_out(rv, exc: StackRefused) -> StackRefused:
    if exc.kind not in DEAD_ENDS:
        return exc
    if exc.kind == "wrong_order" and exc.suggestion:
        order = tuple(exc.suggestion)
    elif exc.kind == "not_open" and exc.pr is not None:
        order = tuple(n for n in (int(p["number"]) for p in rv.prs) if n != exc.pr)
    else:
        return exc
    if not order:
        return StackRefused(
            exc.kind, exc.reason, "no open PR of this stack is left to review"
        )
    nums = ", ".join(f"#{n}" for n in order)
    return StackRefused(
        exc.kind, exc.reason, f"create a new stack review with {nums}", suggestion=order
    )


def _refused_start_tx(core: Core, review_id: str, exc: StackRefused) -> None:
    """Spec §11: `stack.refused` on the review when a draft's start is
    refused (kind and suggested order only; no PR-author text)."""
    core._event(
        "stack_review",
        review_id,
        "stack.refused",
        kind=exc.kind,
        suggested_order=list(exc.suggestion) if exc.suggestion else None,
    )


async def start_stack_review(
    engine: "DeliveryEngine",
    review_id: str,
    *,
    by: str,
    via: str,
    message_id: str | None = None,
) -> StackCreated:
    """A draft's snapshot, then its own workflow `draft -> active` and
    `draft_task_id` cleared (CAS) in one transaction. A refusal leaves the
    draft unchanged; a second start is `not_draft`."""
    core = engine.core
    rv = _review(core, review_id)
    if (dup := _duplicate_admit(core, review_id, message_id)) is not None:
        return dup
    if rv.draft_task_id is None:
        raise StackRefused(
            "not_draft",
            "this stack review has already started",
            "use Rerun for a new snapshot",
        )
    task_id = rv.draft_task_id
    try:
        adm = await check_stack_admission(
            engine,
            _items(rv),
            repo_alias=rv.repo,
            personas=StackPersonas(**{k: rv.personas.get(k) for k in KEYS}),
        )
        taken = await take_snapshot(engine, adm, new_id("ss"))
    except StackRefused as exc:
        out = _way_out(rv, exc)  # M4b final fix 7
        with core.tx():
            _refused_start_tx(core, review_id, out)
        raise out from None
    max_body = engine.config.settings.stack_review.max_body_excerpt
    choice = executors.choose_for_admission(engine, "review_stack")  # M5 Task 3
    with core.tx():
        if (dup := _duplicate_admit(core, review_id, message_id)) is not None:
            return dup
        wf = records.workflow_for_task(core, task_id)
        if wf is None or not stx.clear_draft_task_tx(core, review_id, task_id):
            raise StackRefused(
                "not_draft",
                "this stack review has already started",
                "use Rerun for a new snapshot",
            )
        ss = _admit_snapshot_tx(
            core,
            review_id=review_id,
            seq=1,
            task_id=task_id,
            wf_id=wf.id,
            taken=taken,
            max_body=max_body,
            by=by,
            via=via,
            message_id=message_id,
            choice=choice,  # M5 Task 3
        )
    engine.kick(wf.id)
    return StackCreated(review_id, task_id, wf.id, ss, True)


async def rerun_stack_review(
    engine: "DeliveryEngine",
    review_id: str,
    *,
    by: str,
    via: str,
    message_id: str | None = None,
) -> StackCreated:
    """A new snapshot (seq + 1) with a new task and workflow; the previous
    snapshot is superseded and kept. Refused while the latest review runs
    (`running`); of two concurrent reruns exactly one wins."""
    core = engine.core
    rv = _review(core, review_id)
    if (dup := _duplicate_admit(core, review_id, message_id)) is not None:
        return dup
    latest = srec.latest_snapshot(core, review_id)
    if rv.draft_task_id is not None or latest is None:
        raise StackRefused(
            "not_draft", "this stack review has not started yet", "start it first"
        )
    if records.get_workflow(core, latest.workflow_id).status not in records.TERMINAL:
        raise StackRefused(
            "running",
            "a review of this stack is running",
            "wait for it to finish, or cancel its task first",
        )
    try:
        adm = await check_stack_admission(
            engine,
            _items(rv),
            repo_alias=rv.repo,
            personas=StackPersonas(**{k: rv.personas.get(k) for k in KEYS}),
        )
        taken = await take_snapshot(engine, adm, new_id("ss"))
    except StackRefused as exc:
        raise _way_out(rv, exc) from None  # M4b final fix 7
    max_body = engine.config.settings.stack_review.max_body_excerpt
    choice = executors.choose_for_admission(engine, "review_stack")  # M5 Task 3
    with core.tx():
        if (dup := _duplicate_admit(core, review_id, message_id)) is not None:
            return dup
        now_latest = srec.latest_snapshot(core, review_id)
        if now_latest is None or now_latest.id != latest.id:
            raise StackRefused(
                "running",
                "another rerun of this stack has just started",
                "open the stack review page",
            )
        task_id, wf_id = _new_task_and_workflow_tx(core, adm)
        ss = _admit_snapshot_tx(
            core,
            review_id=review_id,
            seq=latest.seq + 1,
            task_id=task_id,
            wf_id=wf_id,
            taken=taken,
            max_body=max_body,
            by=by,
            via=via,
            message_id=message_id,
            choice=choice,  # M5 Task 3
        )
        stx.supersede_snapshot_tx(core, latest.id, ss)
    engine.kick(wf_id)
    return StackCreated(review_id, task_id, wf_id, ss, True)
