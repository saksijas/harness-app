"""The `improve_prefs` tick (033, spec §3.2, §5, §6): what Switchboard learned
from the operator's actions, one rung at a time.

- `refresh`: Core's Patterns lines (keyed, updated in place) and the Inbox
  (the operator's plan comments and escalation answers; a picked option is
  an agent's words, so `untrusted`).
- `propose_changes`: a repeated correction pattern becomes one `prefs`
  finding of kind `prompt` (unmeasured: the operator's second confirmation,
  and its PR carries an Eval delta).
- `auto_start`: with `improve.auto_start` on, one `new` proposal of an
  earned category, through `proposals.start_finding(by="core")`.

Memory text never reaches a decision here: the auto-start reads the derived
ladder and the finding's own row only.

Ways it could fail, written down before the code:
1. a refresh duplicates a line or brings back one the operator removed
   (prefs_store retires the key);
2. a guarded comment becomes a memory line or a proposed rule;
3. the same pattern is proposed twice, or a dismissed one comes back (a
   cluster sharing a question with any earlier `prefs` finding is skipped);
4. an auto-start bypasses the claim, the plan gate or a refusal of
   ladder.may_auto_start; two ticks start two proposals over the cap.
"""

import logging
import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from switchboard.core.service import Core
from switchboard.improve import ladder, prefs_guard, prefs_store, rerank, signals, store
from switchboard.improve.signals import Signal

log = logging.getLogger(__name__)

MIN_DECISIONS = 3  # a kind's Patterns line
LAST = 10  # decisions a Patterns line counts
FIX_LINE_MIN = 2  # follow-up fixes before a file gets a Patterns line
FIX_PROPOSE_MIN = 3  # ... and before it becomes a proposed checklist line
FIX_LINES_MAX = 5
CLUSTER_MIN = 3  # similar plan comments before a proposed planner rule
CLUSTER_DAYS = 60
JACCARD = 0.5
WORD = re.compile(r"[a-z][a-z0-9_'-]{3,}")
INBOX_PREFIX = {"plan_comment": "Plan comment", "ask_answer": "Escalation answer"}
EVAL_LINE = (
    "This changes a prompt or a review checklist under the eval set's "
    "gate_paths, so its PR carries an Eval delta block (`switchboard eval cite "
    "RUN`, AGENTS.md); it may widen no permission and skip no gate."
)


def _sources(kind: str, refs: list[str]) -> list[dict[str, str]]:
    return [{"kind": kind, "ref": r} for r in refs[-LAST:]]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def refresh(
    core: Core,
    settings: Any,
    sigs: list[Signal],
    fixes: dict[str, list[str]],
    now: datetime,
) -> int:
    """Write Core's lines in one transaction. Returns how many it wrote or
    updated (a line that did not change is not counted)."""
    cap = settings.prefs_max_chars
    lines: list[tuple[str, str, str, str, list[dict[str, str]]]] = []
    by_kind: dict[str, list[Signal]] = {}
    for s in sigs:
        if s.kind in rerank.ACCEPTS + rerank.REJECTS and not s.auto:
            by_kind.setdefault(s.category, []).append(s)
    for kind, ss in sorted(by_kind.items()):
        last = ss[-LAST:]
        if len(last) < MIN_DECISIONS:
            continue
        n = Counter(s.kind for s in last)
        text = (
            f"Proposals of kind {kind}: you started {n['started']}, dismissed "
            f"{n['dismissed']} and skipped {n['skipped']} (the last {len(last)})."
        )
        refs = [s.ref["ref"] for s in last]
        lines.append(
            (
                f"patterns.kind:{kind}",
                "patterns",
                text,
                "core",
                _sources("finding", refs),
            )
        )
    by_pr: dict[str, list[Signal]] = {}
    for s in sigs:
        if s.kind in signals.PR_OUTCOMES:
            by_pr.setdefault(s.category, []).append(s)
    for kind, ss in sorted(by_pr.items()):
        last = ss[-LAST:]
        n = Counter(s.kind for s in last)
        what = "tasks" if kind == signals.OTHER else f"{kind} proposals"
        text = (
            f"PRs from {what}: {n['merged_clean']} merged as-is, "
            f"{n['merged_changed']} after changes, {n['closed']} closed "
            f"(the last {len(last)})."
        )
        lines.append(
            (
                f"patterns.pr:{kind}",
                "patterns",
                text,
                "core",
                _sources("task", [s.ref["ref"] for s in last]),
            )
        )
    for path, tasks in sorted(fixes.items(), key=lambda kv: -len(kv[1]))[
        :FIX_LINES_MAX
    ]:
        if len(tasks) < FIX_LINE_MIN:
            continue
        text = (
            f"{path[:200]} needed follow-up fixes after {_plural(len(tasks), 'merge')}."
        )
        lines.append(
            (f"patterns.fix:{path}", "patterns", text, "core", _sources("task", tasks))
        )
    for s in sigs:
        if s.kind not in signals.WORDS or not s.text:
            continue
        text = f"{INBOX_PREFIX[s.kind]}: {s.text}"[: prefs_store.LINE_MAX]
        provenance = "operator" if s.trusted else "untrusted"
        lines.append(
            (f"inbox.q:{s.ref['ref']}", "inbox", text, provenance, [dict(s.ref)])
        )
    wrote = 0
    with core.tx():
        for key, section, text, provenance, sources in lines:
            before = core.conn.total_changes
            got = prefs_store.upsert_core_tx(
                core.conn,
                key=key,
                section=section,
                text=text,
                provenance=provenance,
                sources=sources,
                cap=cap,
                now=now,
            )
            if got is not None and core.conn.total_changes != before:
                wrote += 1
    return wrote


# --- Rung 3 --------------------------------------------------------------------


def _words(text: str) -> frozenset[str]:
    return frozenset(WORD.findall(text.lower()))


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def clusters(comments: list[Signal], now: datetime) -> list[list[Signal]]:
    """Plan comments of the last CLUSTER_DAYS, grouped greedily (oldest first)
    by word overlap with the group's first comment; groups of CLUSTER_MIN or
    more. A comment the guard refuses is never part of one."""
    since = now - timedelta(days=CLUSTER_DAYS)
    groups: list[list[Signal]] = []
    for s in comments:
        if s.kind != "plan_comment" or not s.trusted or not s.text:
            continue
        if not s.at or datetime.fromisoformat(s.at) < since:
            continue
        if prefs_guard.widens(s.text) is not None:
            continue
        words = _words(s.text)
        for g in groups:
            if jaccard(_words(g[0].text or ""), words) >= JACCARD:
                g.append(s)
                break
        else:
            groups.append([s])
    return [g for g in groups if len(g) >= CLUSTER_MIN]


def _proposed_questions(core: Core) -> set[str]:
    """The question ids every earlier plan-comment proposal cited."""
    out: set[str] = set()
    for r in core.conn.execute(
        "SELECT evidence_json FROM improve_findings WHERE source = 'prefs'"
    ):
        ev = signals._json(r["evidence_json"]) or {}
        out |= {str(q) for q in ev.get("questions") or []}
    return out


def propose_changes(
    core: Core, sigs: list[Signal], fixes: dict[str, list[str]], now: datetime
) -> list[str]:
    """Rung 3: one `prefs` finding (kind `prompt`) per repeated correction
    pattern. Returns the new findings' ids."""
    made: list[tuple[str, str, str, str, dict[str, Any]]] = []
    seen = _proposed_questions(core)
    for g in clusters(sigs, now):
        latest = " ".join((g[-1].text or "").split())
        refs = [s.ref["ref"] for s in g]
        if seen & set(refs):
            continue  # this pattern was proposed (and maybe dismissed) before
        detail = "\n".join(
            [
                "The operator made this plan comment "
                f"{len(g)} times (questions {', '.join(refs)}):",
                *[f"- {' '.join((s.text or '').split())[:300]}" for s in g],
                "",
                "Proposed change: add it as a rule to the planner's prompt.",
                EVAL_LINE,
            ]
        )
        made.append(
            (
                f"prefs:plan:{refs[0]}",
                f"Planner rule: {latest[:60]}",
                latest[:200],
                detail,
                {"pattern": "plan_comment", "questions": refs},
            )
        )
    for path, tasks in sorted(fixes.items()):
        if len(tasks) < FIX_PROPOSE_MIN:
            continue
        detail = "\n".join(
            [
                f"{path[:200]} needed follow-up fixes after {len(tasks)} merges "
                f"(tasks {', '.join(tasks)}).",
                "",
                "Proposed change: a review checklist line that names what the "
                "follow-ups fixed in this file.",
                EVAL_LINE,
            ]
        )
        made.append(
            (
                f"prefs:fix:{path}",
                f"Review checklist: {path[:60]}",
                f"{path[:150]} keeps needing follow-up fixes",
                detail,
                {"pattern": "follow_up_fix", "tasks": tasks, "path": path},
            )
        )
    out = []
    with core.tx():
        for fingerprint, title, summary, detail, evidence in made:
            fid, created = store.upsert_finding_tx(
                core.conn,
                source="prefs",
                kind="prompt",
                fingerprint=fingerprint,
                title=title,
                summary=summary,
                detail_md=detail,
                evidence=evidence,
                now=now,
            )
            if created:
                out.append(fid)
    return out


# --- Rung 4 --------------------------------------------------------------------


def _week_start(now: datetime) -> str:
    from switchboard.core.store import iso

    day = now - timedelta(days=now.weekday())
    return iso(day.replace(hour=0, minute=0, second=0, microsecond=0))


def started_this_week(core: Core, now: datetime) -> int:
    """Proposals Core started this ISO week (their task's `started_by`)."""
    row = core.conn.execute(
        "SELECT COUNT(*) FROM improve_findings f JOIN tasks t ON t.id = f.task_id"
        " WHERE t.started_by = 'core' AND t.created_at >= ?",
        (_week_start(now),),
    ).fetchone()
    return int(row[0])


async def auto_start(
    core: Core, engine: Any, config: Any, sigs: list[Signal], now: datetime
) -> str | None:
    """Rung 4: start at most one `new` proposal of an earned category, the
    best ranked first. Returns the task id, or None."""
    from switchboard.config import repo_auto_approve_plan
    from switchboard.improve import asks, proposals

    s = config.settings.improve
    if not s.auto_start:
        return None
    decided = ladder.decisions(sigs)
    rates = rerank.kind_rates(sigs)
    try:
        repo = proposals._repo(engine)
    except proposals.FindingError:
        return None
    auto_approves = repo_auto_approve_plan(config, repo)
    week = started_this_week(core, now)
    for row in rerank.ranked(store.proposals(core.conn, state="new"), rates):
        earned = ladder.earned(
            decided.get(row["kind"], []),
            window=s.auto_start_window,
            needed=s.auto_start_needed,
        )
        why = ladder.may_auto_start(
            s,
            finding=row,
            category_earned=earned,
            repo_auto_approves=auto_approves,
            started_this_week=week,
            grant_offer=asks.stored_offer(row) is not None,
        )
        if why is not None:
            log.debug("auto-start: %s not started: %s", row["id"], why)
            continue
        try:
            task_id = await proposals.start_finding(core, engine, row["id"], by="core")
        except Exception:
            log.exception("auto-start of %s failed", row["id"])
            return None
        _notify(core, row, task_id)
        return task_id
    return None


def _notify(core: Core, row: Any, task_id: str) -> None:
    from switchboard import attention_store
    from switchboard.attention import Event
    from switchboard.prwatch import notices

    title = " ".join(str(row["title"]).split())[:80]
    text = (
        f"Auto-started: {title} (kind {row['kind']} earned it). Its plan waits "
        "for your approval, and you merge the PR."
    )
    with core.tx():
        core._event("finding", row["id"], signals.AUTO_EVENT, task_id=task_id)
        mid = core._record_message_tx("core_to_user", "web", text, kind="notice")
        attention_store.record_tx(
            core,
            Event(signals.AUTO_EVENT, f"auto:{row['id']}", task_id, core.clock()),
            message_id=mid,
        )
    notices.post(core, mid)


async def run(core: Core, engine: Any, config: Any, now: datetime) -> None:
    """One tick: each rung on its own, one failure never skips the rest."""
    s = config.settings.improve
    sigs = signals.collect(core.conn, now)
    fixes: dict[str, list[str]] = {}
    try:
        prs = await signals.merged_prs(
            core.conn,
            lambda t: _repo_path(core, config, t),
            now - timedelta(days=CLUSTER_DAYS),
        )
        fixes = signals.fix_files(prs)
    except Exception:
        log.exception("prefs: follow-up fixes failed")
    if s.prefs_enabled:
        try:
            refresh(core, s, sigs, fixes, now)
        except Exception:
            log.exception("prefs: refresh failed")
    try:
        propose_changes(core, sigs, fixes, now)
    except Exception:
        log.exception("prefs: proposing changes failed")
    try:
        await auto_start(core, engine, config, sigs, now)
    except Exception:
        log.exception("prefs: auto-start failed")


def _repo_path(core: Core, config: Any, task_id: str) -> Any:
    from switchboard.review_gh.learn import _repo_path

    return _repo_path(core, config, task_id)
