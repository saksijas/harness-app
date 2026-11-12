"""CC4: the review pipeline in code (spec 2026-11-10-cc4-review-pipeline-design).

A composed review agent's review gets Core's mechanics, not only its prompt's:
- **Triage** (`triage`, pure, no model): the candidate's changed paths sorted
  into risk buckets, whose checklist items the reviewer must report. Done
  when its run starts (`capture`) and named in its first prompt
  (`prompt_part`).
- **Checked list:** the verdict's `checked` entries (worker_tools); a checked
  entry with `defect: true` becomes a draft finding (`drafts`).
- **Second pass:** drafts send the verdict back once, in the same live turn
  (the tool's answer, as 029's bounce), to refute each finding.
- **Post-filter** (`postfilter`): a finding below confidence 0.5 is dropped,
  an unproven Critical is recorded as Important.
- **Forced third pass:** no findings while items stay unchecked sends it
  back once more; that answer is accepted as it is.

Behind `review.pipeline` (off: nothing here runs). The state is events on
the agent (PASS, RESULT): a restart keeps a pending pass pending, and a turn
that ends on one has the held verdict accepted (`on_review_idle`).
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, replace
from typing import Any

from switchboard import review_postfilter  # 080
from switchboard.compose import notebook

log = logging.getLogger(__name__)

VERSION = "cc4.1"
TRIAGE_EVENT = "compose.review_triage"
PASS = "review_pipeline.pass"
RESULT = "review_pipeline.result"
MIN_CONFIDENCE = 0.5
HELD_MAX = 4000
_HEX40 = re.compile(r"^[0-9a-f]{40}$")

# Core's short versions of the repo checklist's classes (015 W1, W2), in the
# order they are listed to the reviewer.
ITEMS: dict[str, str] = {
    "migration": "A schema or migration change is safe on existing rows, and "
    "readers of the old shape still work.",
    "tx": "Sibling writes happen in one transaction; the authorizing row is "
    "checked inside the same compare-and-set as the write.",
    "identity": "Rows are found by durable linkage (ids), never by timestamp "
    "or 'every live row'; a delete's key holds every part of the identity.",
    "one-check": "One shared check, not two: a gate on one path is on every "
    "equivalent path (launch and retry call the same function).",
    "cache": "A rollback reuses the forward path; a cache is invalidated on "
    "every mutation that changes what it holds.",
    "secrets": "No raw error text or secret reaches the operator or a log; "
    "a permission or sandbox rule fails closed.",
    "refusal": "A refusal names the command that really clears it and writes "
    "nothing; every write path reports exact-existing, missing and "
    "conflicting apart.",
    "rename": "A rename is applied everywhere: grep the old spelling in code, "
    "tests and docs.",
    "escape": "Agent or user text shown in the UI is escaped.",
    "durable-state": "New durable state only when nothing existing derives "
    "the signal; the existing typed helper is reused, not copied.",
    "docs": "The docs match the change; the lifecycle doc changes when a "
    "state, refusal or command changes.",
    "config": "A new setting's default keeps today's behaviour, or the change "
    "says why.",
    "tests": "A new behaviour comes with a test that fails without it, "
    "end-to-end first, changed in the same candidate.",
    "skipped": "The cases the builder skipped are named with a reason; an "
    "accepted gap gets a named follow-up.",
}
# (bucket, substrings of the lower-cased path, items); `code` takes a path
# that no other bucket matched.
BUCKETS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("schema", ("migration", ".sql", "schema"), ("migration", "tx", "identity")),
    ("state", ("/core/", "store", "records", "service", "/db/", "db.py"),
     ("tx", "identity", "one-check", "cache")),
    ("security", ("security", "auth", "egress", "secret", "permission", "token",
                  "sandbox", "guard"), ("secrets", "one-check")),
    ("interface", ("cli", "/web/", "api"), ("refusal", "rename")),
    ("ui", ("web-ui/", ".tsx", ".ts", ".css", ".vue"), ("escape",)),
    ("docs", (".md", "docs/"), ("docs",)),
    ("config", (".yaml", ".yml", ".toml", "config"), ("config",)),
    ("code", (), ("rename", "durable-state")),
)  # fmt: skip
ALWAYS = ("tests", "skipped")

PROMPT_HEAD = "Core's review pipeline (CC4):"
PROMPT = (
    PROMPT_HEAD + " Core sorted this change ({files} files) into the risk "
    "buckets {buckets}. In your verdict, report every item below in `checked`: "
    "status checked, with the method you used and the result (defect true "
    "when the result is a defect), or status not_reached, with the reason. A "
    "checked item with a defect becomes a draft finding. Core then sends your "
    "verdict back once, in this session, to try to refute each finding, and "
    "once more when you report no findings while items are unchecked. Give "
    "each finding plain (a plain-terms summary for product readers), "
    "confidence (0 to 1) and proven."
)
SECOND_PASS = (
    "Second pass (Core): before Core records this verdict, try to refute each "
    "finding below: read the code again, run the check, look for the guard you "
    "may have missed. Then call verdict once more with only the findings that "
    "survive, each with plain (a plain-terms summary first), confidence (0 to "
    "1) and proven (true only when you reproduced it or a test shows it). "
    "Leave out the ones you refuted. Core drops a finding below confidence "
    "0.5 and records an unproven Critical as Important."
)
# 080: the zero-finding ask (control-center second-pass.ts), on pass 3
ZERO_HEAD = "Third pass (Core): you report no findings on a code change."
ZERO_ASK = (
    "A review of a code change that finds nothing may not have looked. Name "
    "the 3 most likely defects in this change and check each one with a tool "
    "(a test, a caller grep, a typecheck, a query). Call verdict again with "
    "each as a finding, or as a checked entry that says how it was ruled out."
)
THIRD_PASS = (
    "Third pass (Core): you report no findings, but these checklist items are "
    "not checked yet: {ids}. Check each one now and call verdict again with a "
    "checked entry for each: checked (method and result) or not_reached (the "
    "reason). Core records the next verdict as it is."
)


def on(config: Any) -> bool:
    return bool(config.settings.review.pipeline)


def extra_on(config: Any) -> bool:  # 080
    return bool(config.settings.review.postfilter)


# --- the pure parts -----------------------------------------------------------


def triage(paths: list[str]) -> dict[str, list[str]]:
    """{buckets, items}: the buckets the paths fall in (BUCKETS order) and
    their items plus ALWAYS (ITEMS order)."""
    hit: set[str] = set()
    for path in paths:
        p = path.lower()
        matched = [b for b, pats, _ in BUCKETS if any(s in p for s in pats)]
        hit.update(matched or ["code"])
    buckets = [b for b, _, _ in BUCKETS if b in hit]
    wanted = {i for b, _, its in BUCKETS if b in hit for i in its} | set(ALWAYS)
    return {"buckets": buckets, "items": [i for i in ITEMS if i in wanted]}


@dataclass(frozen=True)
class Filtered:
    kept: list[dict[str, Any]]
    dropped: list[dict[str, Any]]
    capped: int
    unscored: int
    # 080: nits and duplicates, each {text, reason}
    removed: tuple[dict[str, Any], ...] = ()


# 080 (spec 2026-11-12-080): nits, anchors and duplicates, with
# review.postfilter. A finding's text is "plain — details: text" (worker_tools).
DETAILS = " — details: "
RANK = {"Critical": 2, "Important": 1, "Minor": 0}


def _parts(text: str) -> list[str]:
    return [text, *([text.split(DETAILS, 1)[1]] if DETAILS in text else [])]


def _extra(kept: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict]]:
    removed: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []
    for f in kept:
        text = str(f.get("text") or "")
        # the plain summary (or the text) only, and only a Minor finding
        severe = f.get("severity") != "Minor"
        if review_postfilter.is_nit(text.split(DETAILS, 1)[0], severe=severe):
            removed.append({"text": text, "reason": "nit"})
            continue
        if not f.get("path"):
            at = next(
                (a for p in _parts(text) if (a := review_postfilter.anchor_of(p))),
                None,
            )
            if at is not None:
                f = {**f, "path": at[0], "line": at[1]}
        out.append(f)
    out, twins = review_postfilter.dedupe(
        out,
        title=lambda f: _parts(str(f.get("text") or ""))[-1],
        where=lambda f: f"{f['path']}:{f.get('line') or ''}" if f.get("path") else None,
        rank=lambda f: (RANK.get(f.get("severity"), 0),),
    )
    for twin, _kept in twins:
        removed.append({"text": twin.get("text"), "reason": "duplicate"})
    return out, removed


# end 080


def postfilter(findings: list[dict[str, Any]], extra: bool = False) -> Filtered:
    """D6: below MIN_CONFIDENCE dropped; an unproven Critical as Important; a
    finding with no confidence kept (unscored). `extra` (080): then nits
    dropped, path-less findings anchored, duplicates dropped."""
    kept, dropped, capped, unscored = [], [], 0, 0
    for f in findings:
        conf = f.get("confidence")
        if conf is None:
            unscored += 1
        elif conf < MIN_CONFIDENCE:
            dropped.append(f)
            continue
        if f.get("severity") == "Critical" and f.get("proven") is not True:
            f = {**f, "severity": "Important"}
            capped += 1
        kept.append(f)
    if extra:  # 080
        kept, removed = _extra(kept)
        return Filtered(kept, dropped, capped, unscored, tuple(removed))
    return Filtered(kept, dropped, capped, unscored)


def drafts(
    findings: list[dict[str, Any]], checked: list[dict[str, Any]], already: set[str]
) -> list[dict[str, Any]]:
    """The findings, then one draft per checked defect whose item this round
    has not drafted yet."""
    out = [dict(f) for f in findings]
    for c in checked:
        if c.get("status") != "checked" or not c.get("defect"):
            continue
        if c["item"] not in already:
            out.append({
                "severity": c.get("severity") or "Important",
                "path": c.get("path"), "line": c.get("line"),
                "text": f"{c['item']}: {c.get('result') or ''}".strip(),
            })  # fmt: skip
    return out


def finding_line(f: dict[str, Any]) -> str:
    where = f.get("path") or ""
    if where and f.get("line"):
        where = f"{where}:{f['line']}"
    return f"{f.get('severity')}{f' · {where}' if where else ''} — {f.get('text')}"


# 069 Task 3: one summary format for the pipeline and the loop guard
def summary_of(text: Any, kept: list[dict[str, Any]]) -> str:
    """The verdict's text, then its kept findings as a `Findings:` list."""
    summary = str(text or "").strip()
    if kept:
        listed = "\n".join(f"- {finding_line(f)}" for f in kept)
        summary = f"{summary}\n\nFindings:\n{listed}".strip()
    return summary


# end 069 Task 3


def _bare(f: dict[str, Any]) -> dict[str, Any]:
    """A finding with 055's keys only."""
    return {k: f.get(k) for k in ("severity", "path", "line", "text")}


# --- triage at run start and the prompt (D3) ------------------------------------


def changed_paths(repo: Any, head: str) -> tuple[str | None, list[str]]:
    """(base, paths) of `head` since it left the default branch. Blocking git;
    WorktreeError or ValueError when it cannot be read."""
    from switchboard.core import worktrees
    from switchboard.workflow import gitops

    tip = worktrees.branch_head(repo, repo.default_branch)
    if not tip:
        return None, []
    base = gitops.merge_base(repo, head, tip)
    return base, gitops.changed_paths(repo, base, head)


async def capture(core: Any, config: Any, agent_id: str) -> None:
    """Record TRIAGE_EVENT for a review agent while the pipeline is on. A git
    error triages no paths (ALWAYS only). Never raises."""
    from switchboard.compose import records

    try:
        if not on(config):
            return
        agent = records.agent(core, agent_id)
        head = str(agent.checkout_ref or "")
        if agent.capability != "review" or not _HEX40.fullmatch(head):
            return
        repo = config.repo(core.get_task(agent.task_id).repo)
        try:
            base, paths = await asyncio.to_thread(changed_paths, repo, head)
        except Exception:
            log.warning("review triage of %s read no diff", agent_id)
            base, paths = None, []
        got = triage(paths)
        core.record_event(
            "task", agent_id, TRIAGE_EVENT, version=VERSION, base=base, head=head,
            files=len(paths), **got,
        )  # fmt: skip
    except Exception:
        log.exception("review triage for agent %s not recorded", agent_id)


def latest(core: Any, agent_id: str) -> dict[str, Any] | None:
    """The agent's last TRIAGE_EVENT, or None (review_docs.latest's way)."""
    found = None
    for event in core.events_for("task", agent_id):
        if event.get("kind") == TRIAGE_EVENT:
            found = event
    return found


def prompt_part(core: Any, agent: Any) -> str | None:
    """The first prompt's Core section, when the agent was triaged."""
    if agent.capability != "review" or (tri := latest(core, agent.agent_id)) is None:
        return None
    items = [i for i in tri.get("items") or [] if i in ITEMS]
    buckets = ", ".join(b for b in tri.get("buckets") or [] if isinstance(b, str))
    head = PROMPT.format(files=int(tri.get("files") or 0), buckets=buckets or "none")
    return "\n".join([head, *(f"- {i}: {ITEMS[i]}" for i in items)])


# --- the passes (D5-D8) ---------------------------------------------------------


@dataclass(frozen=True)
class Gate:
    """`bounce`: the tool's answer, nothing recorded as the verdict. Else the
    `body` to record and, when the pipeline ran, the `summary` for it."""

    body: dict[str, Any]
    bounce: str | None = None
    summary: str | None = None


def _round(core: Any, agent_id: str) -> list[dict[str, Any]]:
    """The PASS events of the agent's open round (after its newest RESULT)."""
    rows = core.conn.execute(
        "SELECT kind, data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind IN (?, ?) ORDER BY id",
        (agent_id, PASS, RESULT),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out = [] if r["kind"] == RESULT else [*out, json.loads(r["data_json"])]
    return out


def on_verdict(manager: Any, core: Any, agent: Any, body: dict[str, Any]) -> Gate:
    """Core's pipeline on a review agent's verdict. Never raises."""
    if not on(manager.config) or agent.capability != "review":
        return Gate(body)
    if "accept" in body or "followups" in body:  # a 055 recheck of deltas
        return Gate(body)
    from switchboard.compose import admission_check

    try:
        if admission_check.bounce_pending(core, agent.agent_id):  # 029's answer
            # never sent back again, but its findings are still post-filtered
            if not body.get("findings"):
                return Gate(body)
            extra = extra_on(manager.config)  # 080
            filt = postfilter(body["findings"], extra)
            return _accept(core, agent, body, filt, 1, [], extra=extra)
        return _gate(core, agent, body, extra_on(manager.config))
    except Exception:
        log.exception("the review pipeline of %s failed", agent.agent_id)
        return Gate(body)


def _code(tri: dict[str, Any] | None) -> bool:
    """080: a triaged change with a bucket other than docs."""
    return tri is not None and any(b != "docs" for b in tri.get("buckets") or [])


def _gate(core: Any, agent: Any, body: dict[str, Any], extra: bool = False) -> Gate:
    tri = latest(core, agent.agent_id)
    zero = extra and _code(tri)  # 080: zero findings on code get pass 3 too
    items = list(tri["items"]) if tri else list(ALWAYS)
    rnd = _round(core, agent.agent_id)
    checked = list(body.get("checked") or [])
    seen = [c for p in rnd for c in p["held"].get("checked") or []] + checked
    reported = {c["item"] for c in seen if c.get("status") == "checked"}
    unreached = [i for i in items if i not in reported]
    already = {i for p in rnd for i in p.get("defect_items") or []}
    found = drafts(list(body.get("findings") or []), checked, already)
    asked = [p["pass"] for p in rnd]
    if not rnd:
        if found:
            return _send(core, agent, 2, body, found, unreached)
        if unreached or zero:
            return _send(core, agent, 3, body, found, unreached, zero=zero)
        return _accept(core, agent, body, postfilter([], extra), 1, [], extra=extra)
    filt = postfilter(found, extra)
    if asked[-1] == 2 and not filt.kept and (unreached or zero) and 3 not in asked:
        return _send(core, agent, 3, body, found, unreached, zero=zero)
    return _accept(core, agent, body, filt, len(rnd) + 1, unreached, extra=extra)


def _send(
    core: Any, agent: Any, pass_: int, body: dict[str, Any],
    found: list[dict[str, Any]], unreached: list[str], *, zero: bool = False,
) -> Gate:  # fmt: skip
    held = {
        "kind": body.get("kind"), "text": str(body.get("text") or "")[:HELD_MAX],
        "findings": body.get("findings") or [], "checked": body.get("checked") or [],
    }  # fmt: skip
    defects = [c["item"] for c in held["checked"] if c.get("defect")]
    if pass_ == 2:
        text = "\n".join(
            [SECOND_PASS, "", *(f"{n}. {finding_line(f)}" for n, f in
                                enumerate(found, 1))]
        )  # fmt: skip
        if unreached:
            text += "\n\nNot yet in checked: " + ", ".join(unreached)
        line = f"{agent.agent_id} review: second pass ({len(found)} draft findings)"
    elif zero:  # 080
        text = "\n\n".join(
            [ZERO_HEAD, ZERO_ASK]
            + ([THIRD_PASS.format(ids=", ".join(unreached))] if unreached else [])
        )
        line = (
            f"{agent.agent_id} review: third pass (no findings on code, "
            f"{len(unreached)} items unchecked)"
        )
    else:
        text = THIRD_PASS.format(ids=", ".join(unreached))
        line = f"{agent.agent_id} review: third pass ({len(unreached)} items unchecked)"
    with core.tx():
        core._event(
            "task", agent.agent_id, PASS, task_id=agent.task_id, version=VERSION,
            drafts=found, unreached=unreached, defect_items=defects, held=held,
            **{"pass": pass_},
        )  # fmt: skip
        notebook.core_line_tx(core, agent.task_id, line)
    return Gate(body, bounce=text)


def _result_line(
    agent_id: str, kind: Any, filt: Filtered, passes: int, unreached: list[str]
) -> str:
    line = (
        f"{agent_id} review pipeline: {passes} pass{'es' if passes != 1 else ''}, "
        f"{len(filt.kept)} kept, {len(filt.dropped)} dropped (confidence below "
        f"0.5), {filt.capped} capped at Important"
    )
    if filt.dropped and not filt.kept and kind == "changes":
        line += ", the verdict stays changes"
    if filt.removed:  # 080
        nits = sum(1 for r in filt.removed if r["reason"] == "nit")
        dupes = len(filt.removed) - nits
        line += f", {nits} nit{'s' if nits != 1 else ''} and {dupes} duplicate"
        line += f"{'s' if dupes != 1 else ''} dropped"
    if unreached:
        line += ", not reached: " + ", ".join(unreached)
    return line


def _accept(
    core: Any, agent: Any, body: dict[str, Any], filt: Filtered, passes: int,
    unreached: list[str], *, unanswered: bool = False, admits: list | None = None,
    guard: Any = None, reviewed: str | None = None,  # 076 Task 2
    extra: bool = False,  # 080
) -> Gate:  # fmt: skip
    """The RESULT and its Core line in one transaction; `unanswered` (D8):
    with the verdict line and summary too, as handle_tool writes them, and
    029's flagged outcome when the held approve `admits` a failure."""
    kept = [_bare(f) for f in filt.kept]
    out = {k: v for k, v in body.items() if k != "checked"}
    out["findings"] = kept
    summary = summary_of(body.get("text"), kept)  # 069 Task 3
    if guard is not None and guard.declined:  # 069 Task 3
        summary = f"{summary}\n\n{guard.note()}"
    with core.tx():
        if guard is not None:  # 069 Task 3: the loop guard's records
            from switchboard.compose import review_guard

            review_guard.record_tx(core, agent, guard)
        core._event(
            "task", agent.agent_id, RESULT, task_id=agent.task_id, version=VERSION,
            passes=passes, kept=len(kept), capped=filt.capped,
            unscored=filt.unscored, unreached=unreached, unanswered=unanswered,
            dropped=[{"text": f.get("text"), "confidence": f.get("confidence")}
                     for f in filt.dropped],
            **({"removed": list(filt.removed)} if extra else {}),  # 080
        )  # fmt: skip
        notebook.core_line_tx(
            core, agent.task_id,
            _result_line(agent.agent_id, body.get("kind"), filt, passes, unreached),
        )  # fmt: skip
        if unanswered:
            from switchboard.compose import admission_check

            lines = [a.line for a in admits or []]
            if admits:
                admission_check.flag_held_tx(core, agent, admits)
            kind = str(body.get("kind") or "")
            line = admission_check.review_line(agent.agent_id, kind, lines)
            notebook.core_line_tx(core, agent.task_id, line)
            # 076 Task 2: the held verdict's head, as handle_tool records it
            from switchboard.compose import review_gate
            from switchboard.review_gh import flow as review_flow

            process = bool(review_flow.process_pass(core, agent.task_id, out))
            ok = review_gate.passes(kind, flagged=bool(admits), process=process)
            review_gate.record_tx(core, agent, kind, reviewed, ok)
            # end 076 Task 2
            if summary:
                notebook.summary_tx(core, agent.task_id, agent.agent_id, summary)
    return Gate(out, summary=summary)


async def on_review_idle(manager: Any, core: Any, agent: Any) -> None:
    """D8: the reviewer's turn ended on a pending pass: its held verdict is
    accepted, post-filtered, then recorded as a verdict is. Never raises."""
    if not on(manager.config) or agent.capability != "review":
        return
    try:
        rnd = _round(core, agent.agent_id)
        if not rnd:
            return
        last = rnd[-1]
        held = dict(last["held"])
        extra = extra_on(manager.config)  # 080
        filt = postfilter(list(last.get("drafts") or []), extra)
        # 069 Task 3: the loop guard on the held verdict Core records now
        from switchboard.compose import review_guard

        guard = await review_guard.judge(manager, core, agent, filt.kept)
        if guard is not None:
            filt = replace(filt, kept=list(guard.kept))
        # end 069 Task 3
        # 029 on the held verdict as the reviewer leaves it (no live turn to
        # bounce): an approve that admits a failure is flagged, never clean
        from switchboard.compose import admission_check

        admits = admission_check.held_admissions(
            manager, core, agent, {**held, "findings": filt.kept}
        )
        from switchboard.compose import review_gate  # 076 Task 2

        reviewed = review_gate.head_of(core, manager.config, agent)
        gate = _accept(core, agent, held, filt, len(rnd), list(last["unreached"]),
                       unanswered=True, admits=admits, guard=guard,
                       reviewed=reviewed, extra=extra)  # fmt: skip
        from switchboard.review_gh import flow as review_flow

        lines = [a.line for a in admits]
        await review_flow.on_verdict(core, agent, gate.body, admits=lines)
    except Exception:
        log.exception("the pending review pass of %s was not recorded", agent.agent_id)
