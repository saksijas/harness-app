"""What follows a merged PR (P2 Task 9; 017 item 6; controller ruling R3).

The poller calls `on_merged` once, after the pass that saw the PR merged has
stopped the watch and committed. When the PR changed only files under
`docs/`, each plan it added (`docs/superpowers/plans/*.md`, not `README.md`,
not `*-execution.md`) that is not built yet becomes a draft build delivery.

A plan is built when an execution record (`plans/*-execution.md`) at the merge
commit links to its file name, or an existing task (other than the watched
PR's own delivery) has a brief that mentions its path. The same brief check
makes a second run, after a restart, find the drafts the first run made and
make none. A changed spec (`specs/*.md`) that no plan at the merge commit
mentions is listed as "no plan yet" and gets no delivery.

Core's text only: the request points at the path and pastes no plan text. One
notice per merge (`next:<merge sha7>`) lists the drafts, with a "Start
delivery" button each (`pw:start:<task id>`, answered by Task 4; no start
button exists for drafts today). The module needs the delivery engine, which
the daemon binds (`bind`); without it the hook does nothing.
"""

import asyncio
import logging
import re
import weakref
from datetime import datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from switchboard.compose import admit  # 031 Task 14
from switchboard.config import RepoConfig
from switchboard.core.service import Core
from switchboard.prwatch import gh_reads, notices
from switchboard.prwatch.store import WatchRow
from switchboard.workflow import gitops, intake

if TYPE_CHECKING:
    from switchboard.workflow.engine import DeliveryEngine

log = logging.getLogger(__name__)

PLANS_DIR = "docs/superpowers/plans"
SPECS_DIR = "docs/superpowers/specs"
READ_CAP = 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.md$")
START_LABEL = "Start delivery"

_ENGINES: "weakref.WeakKeyDictionary[Core, DeliveryEngine]" = (
    weakref.WeakKeyDictionary()
)


def bind(core: Core, engine: "DeliveryEngine") -> None:
    """The daemon's delivery engine for `core` (drafts are admitted through it)."""
    _ENGINES[core] = engine


def start_data(task_id: str) -> str:
    """The "Start delivery" button's callback data (Task 4 answers it)."""
    return f"pw:start:{task_id}"


def _direct(path: str, directory: str) -> str | None:
    """The file name when `path` is a `.md` file directly in `directory`."""
    p = PurePosixPath(path)
    if str(p.parent) != directory or not NAME_RE.match(p.name):
        return None
    return p.name


def _repo_for(engine: "DeliveryEngine", core: Core, w: WatchRow) -> RepoConfig:
    if w.task_id is not None:
        return engine.config.repo(core.get_task(w.task_id).repo)
    for repo in engine.config.repos:
        try:
            if intake.slug_for(repo).lower() == w.slug.lower():
                return repo
        except intake.AdmissionRefused:
            continue
    raise LookupError(f"no registered repo is {w.slug}")


def _read_plans(repo: RepoConfig, sha: str, names: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in names:
        text = gitops.show_at(repo, sha, f"{PLANS_DIR}/{name}", READ_CAP)
        if text is not None:
            out[name] = text
    return out


def _links(text: str, name: str) -> bool:
    return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w-])", text) is not None


def _built(core: Core, w: WatchRow, path: str, records: list[str]) -> bool:
    name = PurePosixPath(path).name
    if any(_links(text, name) for text in records):
        return True
    rows = core.conn.execute(
        "SELECT id FROM tasks WHERE instr(body, ?) > 0", (path,)
    ).fetchall()
    return any(r["id"] != w.task_id for r in rows)


def _request(path: str, repo: str, w: WatchRow) -> str:
    return (
        f"Build the plan at {path} in repo {repo}. It was added by PR #{w.number} "
        f"({w.url}), now merged. Read the plan from the repository at that path "
        "and implement it as written."
    )


async def on_merged(core: Core, watch: WatchRow, *, now: datetime) -> list[str]:
    engine = _ENGINES.get(core)
    if engine is None or engine.github is None:
        return []
    if not engine.config.settings.pr_watch.merge_next_enabled:
        return []
    auth, runner = engine.github, engine.gh_runner
    files = await gh_reads.pr_files(auth, watch.slug, watch.number, runner=runner)
    if not files or not all(f.startswith("docs/") for f in files):
        return []
    capped = len(files) >= gh_reads.FILES_CAP
    plans = [f for f in files if (n := _direct(f, PLANS_DIR)) and _plan_name(n)]
    specs = [f for f in files if _direct(f, SPECS_DIR) and not f.endswith("README.md")]
    if not capped and not plans and not specs:
        return []
    sha = await gh_reads.pr_merge_sha(auth, watch.slug, watch.number, runner=runner)
    if sha is None:
        log.warning("PR %s merged but gh reports no merge commit", watch.url)
        return []
    key = f"next:{sha[:7]}"
    if capped:
        text = (
            f"PR #{watch.number} merged, but it changed {len(files)} or more files "
            "(the most gh lists), so I did not look for plans to build.\n"
            f"{watch.url}"
        )
        notices.notify_once(core, watch.id, key, text)
        return []

    repo = _repo_for(engine, core, watch)
    base = watch.base_ref or repo.default_branch
    remote = await engine.remote_auth()
    await asyncio.to_thread(gitops.fetch_target, remote, repo, watch.slug, base)
    names = await asyncio.to_thread(gitops.list_dir_at, repo, sha, PLANS_DIR)
    plan_names = [n for n in names if NAME_RE.match(n)]
    texts = await asyncio.to_thread(_read_plans, repo, sha, plan_names)
    records = [t for n, t in texts.items() if n.endswith("-execution.md")]
    plan_texts = [t for n, t in texts.items() if _plan_name(n)]

    drafts: list[tuple[str, str]] = []  # (task id, title)
    refused: list[str] = []
    for path in plans:
        name = PurePosixPath(path).name
        if name not in texts or _built(core, watch, path, records):
            continue
        title = f"Build {name.removesuffix('.md')}"
        brief = intake.FormSource().capture(
            title=title,
            repo=repo.alias,
            body=_request(path, repo.alias, watch),
            now=now,
        )
        try:
            # 031 Task 14: a composed draft, started by its button
            got = await admit.admit_brief(
                engine, brief, started_by="operator", origin="workflow",
                via="pr_watch", start=False,
            )  # fmt: skip
        except intake.AdmissionRefused as exc:
            refused.append(f"{title} ({exc.reason})")
            continue
        drafts.append((got.task.id, title))

    unplanned = []
    for path in specs:
        name = PurePosixPath(path).name
        if gitops.exists_at(repo, sha, path) and not any(
            _links(t, name) for t in plan_texts
        ):
            unplanned.append(name)

    if not drafts and not unplanned and not refused:
        return []
    lines = [f"PR #{watch.number} merged."]
    if drafts:
        lines.append("Drafted builds (not started):")
        lines += [f"{i}. {title}" for i, (_, title) in enumerate(drafts, 1)]
    lines += [f"Could not draft: {r}" for r in refused]
    if unplanned:
        lines.append("No plan yet: " + ", ".join(unplanned))
    lines.append(watch.url)
    buttons = [
        (START_LABEL if len(drafts) == 1 else f"{START_LABEL} {i}", start_data(tid))
        for i, (tid, _) in enumerate(drafts, 1)
    ]
    notices.notify_once(core, watch.id, key, "\n".join(lines), buttons=buttons)
    return [tid for tid, _ in drafts]


def _plan_name(name: str) -> bool:
    return name != "README.md" and not name.endswith("-execution.md")
