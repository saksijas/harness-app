"""Review-outcome learning (spec 2026-11-04-review-outcome-learning).

What each 055 re-review says about the review before it, recorded when a
review conversation ends (the round is approved, capped or a flagged
approve; again at the merge, which supersedes):

- `review_outcomes`: one row per finding, its outcome (D1): `fixed` (an
  accepted delta), `withdrawn` (accepted after a `disagree`, or swept by an
  approve with no answer: a likely false positive), `stood` (not accepted
  at the end) or `late` (first raised in round >= 2 on a file unchanged
  since round 1: missed earlier, D2); with severity, file kind and the
  reviewer of the round that raised it (runtime, account, 038 fallback).
- `review_conversations`: one row per PR: rounds, how it ended, the last
  reviewer's runtime, the review agents' counted tokens (056's rule).

Late detection is local `git diff --name-only` only (no GitHub call); a
failing diff is `late_basis = 'unknown'`, never late. Only these two tables
are written: nothing here changes a prompt, persona or checklist (D9).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.review_gh import store
from switchboard.review_gh.store import Finding, Round

log = logging.getLogger(__name__)

ENDS = ("approved", "capped", "flagged", "merged")
TEXT_MAX = 300
Git = Callable[[Path, str, str], Awaitable[set[str] | None]]

_TEST = re.compile(
    r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|_test\.[^/]+$|\.(test|spec)\.[^/]+$"
)
_DOCS_EXT = (".md", ".rst", ".txt")
_CONFIG_EXT = (".yaml", ".yml", ".toml", ".json", ".ini", ".cfg", ".lock")


def file_kind(path: str | None) -> str:
    """D5: none | test | docs | config | code."""
    if not path:
        return "none"
    p = path.lower()
    if _TEST.search(p):
        return "test"
    if p.startswith("docs/") or "/docs/" in p or p.endswith(_DOCS_EXT):
        return "docs"
    if p.endswith(_CONFIG_EXT):
        return "config"
    return "code"


def classify(f: Finding, late: bool) -> tuple[str, str]:
    """D1: (outcome, resolution). The builder's last answer decides fixed or
    withdrawn; withdrawn beats late (no defect, so no miss); late beats
    fixed and stood."""
    if f.state != "accepted":
        resolution = "stood"
    elif f.answer_kind == "delta":
        resolution = "fixed"
    else:
        resolution = "withdrawn"
    if late and resolution != "withdrawn":
        return "late", resolution
    return resolution, resolution


async def git_changed(repo: Path, a: str, b: str) -> set[str] | None:
    """The files changed between two commits in the local checkout, or None
    when git cannot tell (a commit not here)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(repo), "diff", "--name-only", a, b,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
    except (OSError, TimeoutError):
        return None
    if proc.returncode != 0:
        return None
    return {line.strip() for line in out.decode().splitlines() if line.strip()}


def _reviewer(core: Core, agent_id: str | None) -> tuple[str, str | None, int]:
    """(runtime, account, fallback) of a review agent (D4)."""
    if not agent_id:
        return "unknown", None, 0
    row = core.conn.execute(
        "SELECT runtime, account FROM compose_agents WHERE agent_id = ?", (agent_id,)
    ).fetchone()
    if row is None:
        return "unknown", None, 0
    run = core.conn.execute(
        "SELECT account FROM runs WHERE task_id = ? AND account IS NOT NULL"
        " ORDER BY rowid DESC LIMIT 1",
        (agent_id,),
    ).fetchone()
    account = run["account"] if run is not None else row["account"]
    from switchboard.compose import review_fallback

    fallback = 1 if review_fallback.mark(core, agent_id) is not None else 0
    return str(row["runtime"]), account, fallback


def _repo_path(core: Core, config: Any, task_id: str) -> Path | None:
    try:
        return Path(config.repo(core.get_task(task_id).repo).path)
    except Exception:
        return None


def _pr_url(core: Core, task_id: str, slug: str, number: int) -> str:
    try:
        from switchboard.compose import records

        url = records.get(core, task_id).pr_url
        if url:
            return str(url)
    except Exception:
        pass
    return f"https://github.com/{slug}/pull/{number}"


def review_tokens(core: Core, task_id: str) -> int:
    """The counted tokens (056) of the task's review agents, all time."""
    from switchboard.core import spend

    ids = [
        r["agent_id"]
        for r in core.conn.execute(
            "SELECT agent_id FROM compose_agents WHERE task_id = ?"
            " AND capability = 'review'",
            (task_id,),
        )
    ]
    return sum(r.tokens for r in spend.task_rows(core, ids))


async def _late(
    rounds: dict[int, Round], findings: list[Finding], repo: Path | None, git: Git
) -> dict[int, tuple[bool, str]]:
    """Per finding: (late, basis) with basis git | unknown | n/a."""
    first = rounds.get(1)
    changed: dict[int, set[str] | None] = {}
    out: dict[int, tuple[bool, str]] = {}
    for f in findings:
        if f.round < 2 or not f.path:
            out[f.n] = (False, "n/a")
            continue
        rnd = rounds.get(f.round)
        if f.round not in changed:
            changed[f.round] = (
                await git(repo, first.reviewed_sha, rnd.reviewed_sha)
                if first is not None and rnd is not None and repo is not None
                else None
            )
        files = changed[f.round]
        out[f.n] = (False, "unknown") if files is None else (f.path not in files, "git")
    return out


async def record(
    core: Core, config: Any, slug: str, number: int, ended: str,
    *, git: Git | None = None,
) -> int:  # fmt: skip
    """Record the PR's conversation and its findings' outcomes (upsert);
    the number of finding rows written, 0 without a conversation."""
    if ended not in ENDS:
        raise ValueError(f"ended must be one of {ENDS}")
    last = store.latest_round(core.conn, slug, number)
    if last is None:
        return 0
    task_id = last.task_id
    rounds = {r.round: r for r in store.rounds_for_task(core.conn, task_id)
              if r.slug == slug and r.number == number}  # fmt: skip
    findings = store.findings(core.conn, slug, number)
    lates = await _late(
        rounds, findings, _repo_path(core, config, task_id), git or git_changed
    )
    url = _pr_url(core, task_id, slug, number)
    now = iso(core.clock())
    who: dict[str | None, tuple[str, str | None, int]] = {}
    with core.tx():
        for f in findings:
            agent = rounds[f.round].reviewer_agent if f.round in rounds else None
            if agent not in who:
                who[agent] = _reviewer(core, agent)
            runtime, account, fallback = who[agent]
            late, basis = lates[f.n]
            outcome, resolution = classify(f, late)
            core.conn.execute(
                "INSERT OR REPLACE INTO review_outcomes (slug, number, n, task_id,"
                " outcome, resolution, late, late_basis, severity, file_kind,"
                " source, path, text, round, reviewer_agent, reviewer_runtime,"
                " reviewer_account, fallback, ended, pr_url, recorded_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?)",
                (slug, number, f.n, f.task_id, outcome, resolution, int(late),
                 basis, f.severity, file_kind(f.path), f.source, f.path,
                 f.text[:TEXT_MAX], f.round, agent, runtime, account, fallback,
                 ended, url, now),
            )  # fmt: skip
        runtime = _reviewer(core, last.reviewer_agent)[0]
        core.conn.execute(
            "INSERT OR REPLACE INTO review_conversations (slug, number, task_id,"
            " rounds, ended, reviewer_runtime, review_tokens, merged, pr_url,"
            " recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (slug, number, task_id, max(rounds) if rounds else last.round, ended,
             runtime, review_tokens(core, task_id), int(ended == "merged"), url,
             now),
        )  # fmt: skip
    return len(findings)


async def record_quietly(
    core: Core, config: Any, slug: str, number: int, ended: str
) -> None:
    """`record` for the review flow and the PR watcher: never raises."""
    try:
        await record(core, config, slug, number, ended)
    except Exception:
        log.exception("review outcomes of %s#%s not recorded", slug, number)


# --- Task 2: the nightly metrics (spec D6) ----------------------------------


def _rate(part: int, whole: int) -> float:
    return round(part / whole, 4)


def _grouped(rows: list[Any], key: str) -> dict[str | None, list[Any]]:
    """None: all rows; each runtime: its rows."""
    out: dict[str | None, list[Any]] = {None: list(rows)}
    for r in rows:
        out.setdefault(str(r[key]), []).append(r)
    return out


def metrics(core: Core, day: Any) -> dict[str, float]:
    """For 054's nightly batch: the review conversations recorded on the UTC
    `day` (findings, false-positive and miss rate, rounds per PR, review
    tokens per merged PR), each in total and per reviewer runtime, and that
    day's 029 admission bounces and outcomes per role (and runtime). A rate
    with nothing to divide is left out."""
    from switchboard.core.scorecard import _on, metric_name

    out: dict[str, float] = {}
    found = [r for r in core.conn.execute("SELECT * FROM review_outcomes")
             if _on(r["recorded_at"], day)]  # fmt: skip
    for rt, rs in _grouped(found, "reviewer_runtime").items():
        if not rs:
            continue
        sfx = "" if rt is None else f".{rt}"
        n = len(rs)
        out[metric_name(f"review.findings{sfx}")] = n
        withdrawn = sum(1 for r in rs if r["outcome"] == "withdrawn")
        late = sum(1 for r in rs if r["outcome"] == "late")
        out[metric_name(f"review.fp_rate{sfx}")] = _rate(withdrawn, n)
        out[metric_name(f"review.miss_rate{sfx}")] = _rate(late, n)
    convs = [r for r in core.conn.execute("SELECT * FROM review_conversations")
             if _on(r["recorded_at"], day)]  # fmt: skip
    for rt, rs in _grouped(convs, "reviewer_runtime").items():
        if not rs:
            continue
        sfx = "" if rt is None else f".{rt}"
        out[metric_name(f"review.rounds_per_pr{sfx}")] = round(
            sum(r["rounds"] for r in rs) / len(rs), 2
        )
        merged = [r for r in rs if r["merged"]]
        if merged:
            out[metric_name(f"review.tokens_per_merged_pr{sfx}")] = round(
                sum(r["review_tokens"] for r in merged) / len(merged), 1
            )
    _admissions(core, day, out)
    return out


def _admissions(core: Core, day: Any, out: dict[str, float]) -> None:
    import json

    from switchboard.compose.admission_check import BOUNCED, OUTCOME
    from switchboard.core.scorecard import _on, metric_name

    runtimes: dict[str, str] = {}
    for r in core.conn.execute(
        "SELECT subject_id, kind, at, data_json FROM events WHERE kind IN (?, ?)",
        (BOUNCED, OUTCOME),
    ):
        if not _on(r["at"], day):
            continue
        try:
            data = json.loads(r["data_json"])
        except ValueError:
            continue
        role = str(data.get("role") or "unknown")
        name = (
            f"review.admission.bounced.{role}"
            if r["kind"] == BOUNCED
            else f"review.admission.outcome.{role}.{data.get('outcome') or 'unknown'}"
        )
        agent = r["subject_id"]
        if agent not in runtimes:
            row = core.conn.execute(
                "SELECT runtime FROM compose_agents WHERE agent_id = ?", (agent,)
            ).fetchone()
            runtimes[agent] = str(row["runtime"]) if row else "unknown"
        for key in (name, f"{name}.{runtimes[agent]}"):
            k = metric_name(key)
            out[k] = out.get(k, 0) + 1
