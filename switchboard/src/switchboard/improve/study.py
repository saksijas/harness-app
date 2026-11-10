"""The Research Scout (032; spec docs/superpowers/specs/2026-11-10-032-
research-scout-design.md).

Every week a Scout-persona run studies one project or page like Switchboard
and queues rated proposals on the Improve page; on Friday one Upgrade digest
ranks them (`proposals.upgrade_digest`). It researches and proposes only:
nothing here starts work but the study run itself.

- Sources (§2): `queue` (a link from chat, `queue_study`, or the Improve
  page), `weekly_sources` (GitHub discovery through `GhSearch`, and
  follow-ups of projects studied `study_followup_days` ago, by this table or
  a report's `**Source:**` header).
- The run (§5): `run_study` Monday to Thursday (UTC) on spare quota, one at
  a time. A repo study's sandbox holds a hardened shallow clone Core makes
  (`GitCloner`) and copies of Switchboard's docs and screenshots; its run has
  `Read`, `Glob` and `Grep` there and nothing else (no network, no write). A
  web study has `WebFetch` only. Both are Scout runs, so 5a's R15-R17 hold
  (no wake, no MCP, no helpers, the capped model, a hard budget).
- `collect` (§6): the finished or overdue run's final message, as DATA:
  proposals (validated; evidence links made by Core), the spend and the
  study's end in one transaction, then a draft report and the sandbox gone.
"""

import hashlib
import logging
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.improve import scout, store, study_store
from switchboard.jobs import backlog, spare_quota
from switchboard.runtimes.tool_profiles import STUDY_REPO_TOOLS, STUDY_WEB_TOOLS
from switchboard.workflow import prompting

log = logging.getLogger(__name__)

URL_MAX = 300
STUDY_DAYS = (0, 1, 2, 3)  # Monday to Thursday (UTC)
DIGEST_DAY = 4  # Friday
BUDGET_KEY = "improve.study.budget."  # + task id: the usd this study may spend
SOURCES_KEY = "improve.study.sources."  # + ISO week: discovery and follow-ups ran
FOLLOWUP_MAX = 2  # follow-ups queued a week
MAX_PROPOSALS = 8
LINKS_MAX = 5
CLONE_TIMEOUT = 120.0
CLONE_MAX_BYTES = 200_000_000
SCREENS_MAX = 30
SCREENS_REL = "switchboard/web-ui/e2e/screens"
HOW_REL = "HOW-IT-WORKS.md"
PREV_INLINE_MAX = 6000
# owner/repo, as GitHub allows them; anything after is not a repo link
_REPO = re.compile(
    r"^(?:https://)?(?:www\.)?github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$",
    re.I,
)
_SOURCE_LINE = re.compile(
    r"\*\*Source:\*\*\s*(?:https://)?github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)",
    re.I,
)
_EVIDENCE_PATH = re.compile(r"^([A-Za-z0-9._/@+-]{1,300}?)(?:(?::|#L)([0-9]{1,6}))?$")
EFFORTS = ("S", "M", "L")
RISKS = ("low", "medium", "high")
_CTRL_KEEP_NL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


class StudyRefused(Exception):
    """A link the Research Scout will not study (the reason is Core's)."""


class CloneFailed(Exception):
    """The clone did not complete (a short reason; never git's own text)."""


@dataclass(frozen=True)
class Queued:
    id: str
    url: str
    kind: str
    created: bool  # False: the url was already queued or being studied


# --- sources -----------------------------------------------------------------


def normalise(url: Any) -> tuple[str, str]:
    """(the url as stored, its kind). A GitHub repo is `https://github.com/
    <owner>/<repo>` (lower case, no `.git`): a repo study; any other https
    link is a web study. StudyRefused otherwise."""
    if not isinstance(url, str):
        raise StudyRefused("send a link")
    v = url.strip().rstrip(".,;")
    if len(v) > URL_MAX:
        raise StudyRefused(f"the link is over {URL_MAX} characters")
    m = _REPO.match(v)
    if m and v.lower().startswith(("https://", "github.com/", "www.github.com/")):
        return f"https://github.com/{m.group(1)}/{m.group(2)}".lower(), "repo"
    link = scout._link(v)
    if link is None:
        raise StudyRefused("only an https:// link can be studied")
    return link, "web"


def queue(core: Core, url: Any, *, source: str = "chat") -> Queued:
    """Queue a study of `url` (one transaction). A refusal writes nothing."""
    norm, kind = normalise(url)
    with core.tx():
        sid, created = study_store.queue_tx(
            core.conn, url=norm, kind=kind, source=source, now=core.clock()
        )
    return Queued(sid, norm, kind, created)


def _roots(config: Any) -> list[Path]:
    return scout._roots(config)


def _first(config: Any, rel: str) -> Path | None:
    for root in _roots(config):
        p = root / rel
        if p.exists():
            return p
    return None


def reported(config: Any) -> dict[str, tuple[str, str]]:
    """url -> (the report's date, its repo-relative path), from each report's
    `**Source:** github.com/<owner>/<repo>` header (its first 12 lines) and
    the date its file name starts with. The hand-written reports count."""
    folder = _first(config, scout.REPORT_DIR)
    out: dict[str, tuple[str, str]] = {}
    if folder is None:
        return out
    for path in sorted(folder.glob("*.md")):
        day = path.name[:10]
        try:
            datetime.strptime(day, "%Y-%m-%d")
            head = path.read_text(encoding="utf-8", errors="replace").splitlines()[:12]
        except (ValueError, OSError):
            continue
        for line in head:
            m = _SOURCE_LINE.search(line)
            if m:
                name = m.group(2).rstrip(".").removesuffix(".git")
                url = f"https://github.com/{m.group(1)}/{name}".lower()
                rel = f"{scout.REPORT_DIR}/{path.name}"
                if url not in out or out[url][0] < day:
                    out[url] = (day, rel)
                break
    return out


def _own(config: Any) -> set[str]:
    """Switchboard's own repos' GitHub urls: never discovered."""
    out = set()
    for r in config.repos:
        slug = getattr(r, "github", None)
        if isinstance(slug, str) and slug:
            out.add(f"https://github.com/{slug}".lower())
    return out


async def discover(
    core: Core, config: Any, search: Callable[[str], Awaitable[list[str]]]
) -> int:
    """GitHub discovery (§2): each query's repos, most stars first, until
    `study_discover_max` new ones are queued. Skips anything ever queued,
    reported or Switchboard's own. How many it queued."""
    cfg = config.settings.improve
    skip = study_store.known_urls(core.conn) | set(reported(config)) | _own(config)
    added = 0
    for q in cfg.study_queries:
        if added >= cfg.study_discover_max:
            break
        try:
            found = await search(q)
        except Exception:
            log.warning("study: discovery query failed", exc_info=True)
            continue
        for url in found:
            if added >= cfg.study_discover_max:
                break
            try:
                norm, kind = normalise(url)
            except StudyRefused:
                continue
            if kind != "repo" or norm in skip:
                continue
            with core.tx():
                _, created = study_store.queue_tx(
                    core.conn, url=norm, kind=kind, source="discovery",
                    now=core.clock(),
                )  # fmt: skip
            skip.add(norm)
            added += created
    return added


def follow_ups(core: Core, config: Any, now: datetime) -> int:
    """Follow-ups (§2): a project last studied `study_followup_days` ago or
    more (by this table, or a report header) is queued again with its old
    report. At most FOLLOWUP_MAX a week, oldest first."""
    days = config.settings.improve.study_followup_days
    last: dict[str, tuple[str, str | None]] = {
        u: (d, rel) for u, (d, rel) in reported(config).items()
    }
    for url, at in study_store.last_studied(core.conn).items():
        if url not in last or last[url][0] < at[:10]:
            row = core.conn.execute(
                "SELECT report FROM improve_studies WHERE url = ? AND studied_at = ?",
                (url, at),
            ).fetchone()
            last[url] = (at[:10], row["report"] if row else None)
    cutoff = (now - timedelta(days=days)).date().isoformat()
    added = 0
    for url, (day, rel) in sorted(last.items(), key=lambda kv: kv[1][0]):
        if added >= FOLLOWUP_MAX:
            break
        if day > cutoff or study_store.open_row(core.conn, url) is not None:
            continue
        if not url.startswith("https://github.com/"):
            continue
        with core.tx():
            _, created = study_store.queue_tx(
                core.conn, url=url, kind="repo", source="followup", now=now,
                prev_report=rel,
            )  # fmt: skip
        added += created
    return added


async def weekly_sources(
    core: Core,
    config: Any,
    search: Callable[[str], Awaitable[list[str]]] | None,
    *,
    now: datetime,
) -> bool:
    """Discovery and follow-ups once an ISO week (the first study tick of
    the week). True when they ran now."""
    key = SOURCES_KEY + store.week_of(now)
    if core.get_kv(key) is not None:
        return False
    core.set_kv(key, iso(now))  # before the awaits: once a week, even on errors
    follow_ups(core, config, now)
    if search is not None:
        await discover(core, config, search)
    return True


class GhSearch:
    """GitHub discovery through the daemon's gh login (read only). Without
    `gh_config_dir` discovery is off (an empty answer)."""

    def __init__(self, config: Any) -> None:
        self.config = config

    async def __call__(self, query: str) -> list[str]:
        from switchboard.core.github import gh_json, github_auth

        auth = github_auth(self.config)
        if auth is None:
            return []
        q = quote(query[:200], safe="")
        got = await gh_json(
            auth,
            ["api", f"search/repositories?q={q}&sort=stars&order=desc&per_page=10",
             "--jq", "[.items[].html_url]"],
        )  # fmt: skip
        return [u for u in got if isinstance(u, str)] if isinstance(got, list) else []


# --- the sandbox ---------------------------------------------------------------


def clone_argv(url: str, dest: Path) -> list[str]:
    """The clone (§5.2): https only, shallow, no hooks, no symlinks, no tags,
    no credential helper, no submodules."""
    return [
        "git",
        *("-c", "core.hooksPath=/dev/null"),
        *("-c", "core.symlinks=false"),
        *("-c", "core.fsmonitor=false"),
        *("-c", "protocol.allow=never"),
        *("-c", "protocol.https.allow=always"),
        *("-c", "credential.helper="),
        *("-c", "submodule.recurse=false"),
        *("clone", "--depth", "1", "--single-branch", "--no-tags", "--quiet"),
        *("--", url, str(dest)),
    ]


def clone_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }


class GitCloner:
    """The real clone, run by Core (never the agent). The fake in tests
    stands at this boundary."""

    async def clone(self, url: str, dest: Path) -> str:
        from switchboard.core.github import run_cmd

        home = dest.parent / ".home"
        home.mkdir(parents=True, exist_ok=True)
        env = clone_env(home)
        res = await run_cmd(clone_argv(url, dest), env, CLONE_TIMEOUT)
        if res.timed_out:
            raise CloneFailed("the clone timed out")
        if res.code != 0:
            raise CloneFailed(f"the clone failed (exit {res.code})")
        head = await run_cmd(["git", "-C", str(dest), "rev-parse", "HEAD"], env, 30.0)
        sha = head.out.strip()
        if head.code != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise CloneFailed("the clone has no commit")
        return sha


def sandbox_path(config: Any, study_id: str) -> Path:
    """Outside every worktree, where a worker user can read it."""
    return Path(config.settings.worktree_root) / "_studies" / study_id


def _size(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                continue
    return total


async def prepare(config: Any, row: Any, cloner: Any) -> str | None:
    """The study's sandbox, fresh: a repo study's clone (`project/`, no
    `.git`) and copies of Switchboard's docs and screenshots, a follow-up's
    old report. The cloned commit, or None for a web study. CloneFailed."""
    box = sandbox_path(config, row["id"])
    shutil.rmtree(box, ignore_errors=True)
    box.mkdir(parents=True)
    if row["kind"] != "repo":
        return None
    project = box / "project"
    sha = str(await cloner.clone(row["url"], project))
    if _size(project) > CLONE_MAX_BYTES:
        raise CloneFailed(f"the project is over {CLONE_MAX_BYTES // 1_000_000} MB")
    shutil.rmtree(project / ".git", ignore_errors=True)
    mine = box / "switchboard"
    (mine / "screens").mkdir(parents=True)
    for rel, name in ((HOW_REL, "HOW-IT-WORKS.md"), (scout.ROADMAP_REL, "README.md")):
        src = _first(config, rel)
        if src is not None and src.is_file():
            shutil.copyfile(src, mine / name)
    screens = _first(config, SCREENS_REL)
    if screens is not None:
        for png in sorted(screens.glob("*.png"))[:SCREENS_MAX]:
            if png.is_file() and not png.is_symlink():
                shutil.copyfile(png, mine / "screens" / png.name)
    prev = row["prev_report"] and _first(config, row["prev_report"])
    if prev and prev.is_file():
        shutil.copyfile(prev, box / "previous-report.md")
    return sha


def remove_sandbox(config: Any, study_id: str) -> None:
    shutil.rmtree(sandbox_path(config, study_id), ignore_errors=True)


def build_prompt(config: Any, row: Any) -> str:
    own = (Path(__file__).parent / "prompts" / "study-v1.md").read_text("utf-8")
    titles = "\n".join(f"- {t}" for t in scout._roadmap_titles(config)) or "(none)"
    if row["kind"] == "repo":
        target = f"This is a repo study of `{row['url']}`: its copy is in `project/`."
    else:
        target = f"This is a web study of this page: {row['url']}"
    parts = [own, "---", target]
    if row["prev_report"]:
        parts.append(
            "This is a follow-up: the project was studied before. Say what is new "
            "since then (releases, new ideas) and propose only what is new."
        )
        if row["kind"] == "repo":
            parts.append("The previous report is `previous-report.md`.")
        else:
            prev = _first(config, row["prev_report"])
            text = prev.read_text("utf-8", errors="replace") if prev else ""
            parts.append(
                prompting.fence("previous_report_untrusted", text[:PREV_INLINE_MAX])
            )
    parts.append(f"## Roadmap items already planned\n\n{titles}")
    return "\n\n".join(parts) + "\n"


def _label(row: Any) -> str:
    url = str(row["url"])
    if row["kind"] == "repo":
        return url.removeprefix("https://github.com/")
    return scout._plain(url.removeprefix("https://"), 60)


# --- the run -----------------------------------------------------------------


def study_day(now: datetime) -> bool:
    from datetime import UTC

    return now.astimezone(UTC).weekday() in STUDY_DAYS


def workspace_for_task(core: Core, config: Any, task_id: str) -> Path | None:
    """The sandbox of the study being studied by task `task_id`, or None."""
    row = study_store.for_task(core.conn, task_id)
    if row is None or row["state"] != "studying":
        return None
    return sandbox_path(config, row["id"])


def tools_for_task(core: Core, task_id: str) -> tuple[str, ...] | None:
    """The study profile of task `task_id` (any state), or None."""
    row = study_store.for_task(core.conn, task_id)
    if row is None:
        return None
    return STUDY_REPO_TOOLS if row["kind"] == "repo" else STUDY_WEB_TOOLS


def _task_usage(core: Core, task_id: str) -> float:
    row = core.conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM run_usage WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return float(row[0])


def pending_usage(core: Core) -> float:
    """Live dollars of the study being studied (0 when none): the spare-quota
    gate adds this to the week's recorded spend, as a pending Scout's."""
    row = study_store.studying(core.conn)
    if row is None or not row["task_id"]:
        return 0.0
    return _task_usage(core, row["task_id"])


def run_budget(core: Core, task_id: str) -> float | None:
    """The SDK hard budget of a session of study task `task_id` (None: not a
    study): what `run_study` allowed it, less what it already spent."""
    if study_store.for_task(core.conn, task_id) is None:
        return None
    allowed = float(core.get_kv(BUDGET_KEY + task_id) or 0)
    return max(0.0, round(allowed - _task_usage(core, task_id), 4))


async def run_study(
    core: Core,
    engine: Any,
    settings: Any,
    *,
    now: datetime,
    account: str | None,
    cloner: Any,
) -> str | None:
    """Start the oldest queued study if allowed (§3, §4): the task id, or
    None (and why in the log). The caller's gate (`schedule.may_spend`)
    approved `account`."""
    cfg = settings.improve
    if not (cfg.enabled and cfg.study_enabled) or not study_day(now):
        return None
    if study_store.studying(core.conn) is not None or scout._pending(core):
        return None
    row = study_store.next_queued(core.conn)
    if row is None:
        return None
    remaining = cfg.max_usd_per_week - store.week_spend(core.conn, store.week_of(now))
    if remaining <= 0:
        log.debug("study: skipped, weekly cap (the queue carries over)")
        return None
    config = engine.config
    if spare_quota.delivery_waiting(core) or not config.repos:
        return None
    if not engine.manager.global_slot_free():
        return None
    persona = scout._scout_persona(core)
    if persona is None or account is None:
        return None
    try:
        sha = await prepare(config, row, cloner)
    except (CloneFailed, OSError) as exc:
        reason = str(exc) if isinstance(exc, CloneFailed) else "the sandbox failed"
        log.warning("study %s: %s", row["id"], reason)
        remove_sandbox(config, row["id"])
        with core.tx():
            study_store.finish_tx(
                core.conn, row["id"], "failed", now=now, reason=reason,
                expect=("queued",),
            )  # fmt: skip
        return None
    repo = cfg.repo or config.repos[0].alias
    task = core.create_task(
        f"Study: {_label(row)}",
        repo,
        body=build_prompt(config, row),
        runtime="claude",
        mode="plan",
        persona_id=persona.id,
    )
    core.set_kv(backlog.PIN_KEY + task.id, account)  # never moves accounts
    core.set_kv(BUDGET_KEY + task.id, f"{min(cfg.study_max_usd, remaining):.4f}")
    with core.tx():
        won = study_store.claim_tx(
            core.conn, row["id"], task_id=task.id, sha=sha, now=now
        )
    if not won:
        core.set_task_status(task.id, "cancelled")
        remove_sandbox(config, row["id"])
        return None
    try:
        await engine.manager.start_task(task.id, account=account)
    except Exception:
        log.exception("study: starting task %s failed", task.id)
        with core.tx():
            study_store.finish_tx(
                core.conn, row["id"], "failed", now=now,
                reason="the run did not start", expect=("studying",),
            )  # fmt: skip
        core.set_task_status(task.id, "cancelled")
        remove_sandbox(config, row["id"])
        return None
    return task.id


# --- the answer ------------------------------------------------------------------


@dataclass(frozen=True)
class Proposal:
    title: str
    kind: str
    rating: int
    value: str
    effort: str
    risk: str
    fit: str
    why: str
    links: tuple[str, ...]
    lands: str
    brief: str
    full: str  # the whole normalised title (fingerprint)


def _text(value: Any, limit: int) -> str:
    """Untrusted multi-line text: no control characters but newlines, no
    angle brackets, cut."""
    s = _CTRL_KEEP_NL.sub(" ", str(value if value is not None else ""))
    s = s.replace("<", "\u2039").replace(">", "\u203a").strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _evidence(items: Any, row: Any, sha: str | None, sandbox: Path) -> tuple[str, ...]:
    """Core-made links (§6): a repo study's paths inside the clone, as
    GitHub links at the cloned commit; a web study's https links."""
    if not isinstance(items, list):
        return ()
    out: list[str] = []
    project = (sandbox / "project").resolve()
    for item in items:
        if len(out) >= LINKS_MAX:
            break
        if not isinstance(item, str):
            continue
        if row["kind"] != "repo" or not sha:
            link = scout._link(item)
            if link and link not in out:
                out.append(link)
            continue
        m = _EVIDENCE_PATH.match(item.strip().removeprefix("project/"))
        if m is None or ".." in Path(m.group(1)).parts or m.group(1).startswith("/"):
            continue
        path = (project / m.group(1)).resolve()
        if not path.is_relative_to(project) or not path.is_file():
            continue
        rel = path.relative_to(project).as_posix()
        link = f"{row['url']}/blob/{sha}/{quote(rel)}"
        if m.group(2):
            link += f"#L{int(m.group(2))}"
        if link not in out:
            out.append(link)
    return tuple(out)


def _proposal(obj: Any, row: Any, sha: str | None, sandbox: Path) -> Proposal | None:
    if not isinstance(obj, dict):
        return None
    title = scout._plain(obj.get("title"), scout.TITLE_MAX)
    rating = obj.get("rating")
    effort = obj.get("effort")
    risk = str(obj.get("risk") or "").lower()
    if (
        not title
        or isinstance(rating, bool)
        or not isinstance(rating, int)
        or not 1 <= rating <= 5
        or effort not in EFFORTS
        or risk not in RISKS
    ):
        return None
    kind = obj.get("kind")
    return Proposal(
        title=title,
        kind=kind if kind in scout.KINDS else "idea",
        rating=rating,
        value=scout._plain(obj.get("value"), 200),
        effort=str(effort),
        risk=risk,
        fit=scout._plain(obj.get("fit"), 40) or "new",
        why=scout._plain(obj.get("why"), 600),
        links=_evidence(obj.get("evidence"), row, sha, sandbox),
        lands=scout._plain(obj.get("lands"), 200),
        brief=_text(obj.get("brief"), 4000),
        full=" ".join(scout._plain(obj.get("title"), 10_000).lower().split()),
    )


def parse(answer: str, row: Any, sandbox: Path) -> list[Proposal]:
    """The proposals of a study's answer: its JSON list (salvaged when cut);
    an invalid one is dropped. Never bullets."""
    data = scout._json_lists(answer)
    if data is None:
        data = scout._salvage(answer)
    sha = row["sha"]
    out = [p for p in (_proposal(o, row, sha, sandbox) for o in data or []) if p]
    return out[:MAX_PROPOSALS]


def fingerprint(row: Any, p: Proposal) -> str:
    key = f"{row['url']}|{p.full or p.title.lower()}"
    return "study:" + hashlib.sha256(key.encode()).hexdigest()[:32]


def _store_tx(core: Core, row: Any, found: list[Proposal], now: datetime) -> int:
    added = 0
    for p in found:
        proposal = {
            "rating": p.rating, "value": p.value, "effort": p.effort,
            "risk": p.risk, "fit": p.fit, "why": p.why, "links": list(p.links),
            "lands": p.lands, "brief": p.brief,
        }  # fmt: skip
        _, created = store.upsert_finding_tx(
            core.conn, source="scout", kind=p.kind, fingerprint=fingerprint(row, p),
            title=p.title, summary=p.why[: scout.SUMMARY_MAX], detail_md="",
            evidence={"proposal": proposal,
                      "study": {"id": row["id"], "url": row["url"]}},
            now=now,
        )  # fmt: skip
        added += created
    return added


def _slug(row: Any) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", _label(row).lower()).strip("-")
    return s[:50] or "page"


def _overdue(core: Core, settings: Any, row: Any, now: datetime) -> str | None:
    started = row["started_at"]
    if started and now - datetime.fromisoformat(started) > timedelta(
        minutes=settings.improve.study_max_minutes
    ):
        return "time"
    allowed = float(core.get_kv(BUDGET_KEY + row["task_id"]) or 0)
    if allowed and _task_usage(core, row["task_id"]) >= allowed:
        return "budget"
    return None


async def collect(core: Core, engine: Any, *, now: datetime) -> int | None:
    """Ingest the finished (or overdue) study: the number of new proposals,
    or None while nothing is ready. The study's end, its spend and its
    proposals are one transaction (collected once: the end is a
    compare-and-set from `studying`)."""
    row = study_store.studying(core.conn)
    if row is None:
        return None
    config = engine.config
    task_id = row["task_id"]
    task_runs = core.list_runs(task_id=task_id)
    run = next((r for r in task_runs if r.status in ("idle", "done")), None)
    failed = bool(task_runs) and all(
        r.status in ("failed", "stopped") for r in task_runs
    )
    if run is None and not failed:
        why = _overdue(core, config.settings, row, now)
        if why is None:
            return None
        log.warning("study %s: stopped, over its %s", row["id"], why)
        for r in task_runs:
            await engine.manager.stop(r.id)
        run = task_runs[-1] if task_runs else None
    answer = scout._final_message(core, run.id) if run else None
    sandbox = sandbox_path(config, row["id"])
    found = parse(answer, row, sandbox) if answer else []
    cut = bool(answer) and answer.count("```") % 2 == 1
    report = scout.report_of(answer) if answer and not cut else ""
    day = now.date().isoformat()
    path = f"{scout.REPORT_DIR}/{day}-{_slug(row)}-study.md" if report else None
    ok = bool(found or report)
    with core.tx():
        if not study_store.finish_tx(
            core.conn, row["id"], "studied" if ok else "failed", now=now,
            reason=None if ok else "no proposals or report in the answer",
            report=path, expect=("studying",),
        ):  # fmt: skip
            return None
        store.record_spend_tx(
            core.conn, source="study", model="study",
            usd=_task_usage(core, task_id), now=now,
        )  # fmt: skip
        added = _store_tx(core, row, found, now)
    if run is not None:
        await engine.manager.stop(run.id)  # a plan run waits for input; end it
    core.set_task_status(task_id, "done" if ok else "cancelled")
    remove_sandbox(config, row["id"])
    if path:
        header = (
            f"# {_label(row)} study\n\n**Studied:** {day}. "
            f"**Source:** {row['url'].removeprefix('https://')}"
            + (f" (commit {row['sha'][:12]})" if row["sha"] else "")
            + ". Written by the Research Scout (032) from untrusted text.\n\n"
        )
        await scout._draft_report(
            core, engine, header + report, now, path=path,
            title=f"Add Research Scout study: {_label(row)}"[:120],
            key=f"{scout.DRAFT_KEY}study.{row['id']}",
        )  # fmt: skip
    return added
