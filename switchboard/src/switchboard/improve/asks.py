"""The asks check (asks Task 2): Improve learns from what agents had to bring
to you. Code only: it never calls a model.

It reads the questions of the last `improve.asks_days` that you answered
yourself (`answered_by` in `approvals.YOUR_ANSWERERS`: the dashboard,
Telegram, the API), never a grant's auto-answer, the orchestrator's or Core's
own, and counts three kinds of pattern:

- `permission`: a run's permission request. One with an "Always allow" offer
  (`approvals.offer_for`, Core's own) is keyed by that offer (repo, role,
  grant kinds) and counts only your allows: one idea per possible grant,
  which offers Make this grant. Any other (the network, web tools, a path
  outside the worktree, a Codex approval, a deny) is keyed by (repo, role,
  Core's kind, the command head, allowed or denied);
- `takeover`: a workflow gate or failure you ended with `manual` or `cancel`,
  or a composed task's cap, budget or idle question you ended with Stop,
  keyed by (repo, question kind, the gate, compose kind or error kind);
- `decision`: a run's decision or approval question, a routine question
  handed to you (`escalated`), a composed task's `ask_operator`, keyed by
  (repo, role, kind); an ask for an agent (builders decide) by the
  agent's capability, as Core stored it.

A pattern seen `improve.asks_min_count` times becomes a `new` finding (source
`asks`, kind `idea`, fingerprint `asks:` + 16 hex of the key's sha256). An
offer a grant in force already covers (a stored grant, a yolo repo, a
full-access repo's build runs), or on a repo no longer registered, is
skipped, and (asks correction 1) a `new` grant idea whose scope became
covered after it was filed is closed as `done` with `evidence.covered_by`. A
re-run merges into a `new` finding (`store._merge_asks_tx`); a
dismissed or done one never comes back.

Titles, summaries and labels are Core's, from counts and its own words. The
agents' words are kept only as up to 3 samples of 200 characters, scrubbed
as the Miner scrubs (`miner.scrub`, `redact`), and commands only as Miner
shapes. A grant idea is stored labelled, so no model ever titles it; every
other idea goes to the cheap labeller (`label.py`, fenced).

`make_grant` is your tap on Make this grant: Core recomputes the offer from
the questions it counted and checks it against the config in force, claims
the finding (`new -> done`, so a second tap makes nothing), makes the grant
as the operator (`grants.create`) and answers every waiting question it
covers (`RunManager.apply_grants`). Agents, the orchestrator and models never
reach it.
"""

import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.compose.ceiling import CAPABILITIES  # builders decide
from switchboard.config import ImproveSettings, repo_full_access
from switchboard.core import approvals, grants
from switchboard.core.models import ROUTINE_KIND, Question
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso
from switchboard.improve import miner, store
from switchboard.runtimes.approval_kind import WEB_TOOLS, classify
from switchboard.tools.pr_watcher_audit import redact

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

log = logging.getLogger(__name__)

SOURCE = "asks"
LAST_KEY = "improve.asks.last"
GRANT_EVENT = "improve.grant"
MAX_IDS, MAX_HEADS, MAX_SAMPLES, SAMPLE_MAX = 20, 5, 3, 200
TITLE_MAX = 80
TAKEOVER_ACTIONS = frozenset({"manual", "cancel"})
COMPOSE_STOPS = frozenset({"cap", "budget", "idle"})
DECISION_KINDS = frozenset({"decision", "approval"})
PATH_KEYS = ("file_path", "notebook_path", "path")
_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,39}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# What a gate or failure is, in Core's words; any other class is spelled out.
CLASS_LABELS = {
    "cycle_cap": "the review-cycle cap",
    "budget": "the budget cap",
    "stuck_repeat": "a repeated blocker",
    "plan": "the plan gate",
    "agent_config": "the agent-config gate",
    "stack_config": "the stack-config gate",
    "hook_config": "the hook check",
    "stalled": "a stall",
    "step_failed": "a failed step",
    "start_failed": "a failed start",
    "cap": "the turn cap",
    "idle": "an idle stop",
}
# A request no grant may cover, by Core's kind (approval_kind.classify).
KIND_PHRASES = {
    "read": "reading code",
    "edit": "edits in its workspace",
    "run": "running code",
    "command": "commands",
    "network": "network use",
    "outside": "reaching outside its workspace",
    "connector_write": "writes to a connected workspace",
}
DECISION_WHAT = {
    ROUTINE_KIND: "questions handed to you",
    "decision": "decision questions",
    "approval": "approval questions",
    "ask": "questions",
}


class GrantRefused(ValueError):
    """Make this grant cannot run; the message says why, in plain words."""


class NoFinding(LookupError):
    """No such finding."""


@dataclass
class Cluster:
    key: tuple[str, ...]
    cluster: str  # permission | takeover | decision
    repo: str
    label: str  # Core's words for what was asked, the title's middle
    offer: approvals.Offer | None = None
    verdicts: set[str] = field(default_factory=set)
    count: int = 0
    tasks: set[str] = field(default_factory=set)
    question_ids: list[str] = field(default_factory=list)
    heads: Counter[str] = field(default_factory=Counter)
    samples: list[str] = field(default_factory=list)

    def add(
        self, q: Question, task_id: str, *, head: str = "", sample: str = ""
    ) -> None:
        self.count += 1
        self.tasks.add(task_id)
        self.question_ids.append(q.id)
        if head:
            self.heads[head] += 1
        if sample and sample not in self.samples:
            self.samples.append(sample)


def scrubbed(text: Any) -> str:
    """Agent text as kept: tokens, emails and home paths out (the Miner's
    scrub, then `redact`), long key-like runs `<secret>`, one line, cut."""
    if not isinstance(text, str):
        return ""
    flat = miner.scrub(text)
    for mark, name in miner._PLACEHOLDERS.items():
        flat = flat.replace(mark, name)
    flat = miner._LONG.sub("<secret>", redact(flat))
    flat = " ".join(_CONTROL.sub(" ", flat).split())
    return flat if len(flat) <= SAMPLE_MAX else flat[: SAMPLE_MAX - 1] + "…"


def _role_label(role: str) -> str:
    return grants.ROLE_LABELS.get(role, role)


def _token(value: Any) -> str:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else "other"


def _shape(tool: str, data: dict[str, Any]) -> str:
    """A request as the Miner shapes it: a command's shape, a path's, else the
    tool's name."""
    cmd = data.get("command")
    if tool == "Bash" and isinstance(cmd, str):
        return miner.command_shape(cmd)
    for k in PATH_KEYS:
        if isinstance(data.get(k), str):
            return f"{tool} {miner.path_shape(data[k])}"
    return scrubbed(tool)[:60]


def _head(tool: str, data: dict[str, Any]) -> str:
    cmd = data.get("command")
    if tool == "Bash" and isinstance(cmd, str):
        return miner._command_head(cmd) or "bash"
    return scrubbed(tool)[:60]


def _decision_sample(q: Question) -> str:
    if q.kind == ROUTINE_KIND or q.body.get("compose") == "ask":
        return scrubbed(q.body.get("question"))
    items = q.body.get("questions")
    if isinstance(items, list):
        texts = [i.get("question") for i in items if isinstance(i, dict)]
        return scrubbed(" / ".join(t for t in texts if isinstance(t, str)))
    return scrubbed(q.body.get("question") or q.body.get("description"))


# --- reading -------------------------------------------------------------------


def _offer(manager: "RunManager", q: Question) -> approvals.Offer | None:
    try:
        return approvals.offer_for(manager, q)
    except Exception:  # a run or task gone: no offer, never a crash
        return None


def _covered(core: Core, config: Any, offer: approvals.Offer) -> str | None:
    """What already covers the offer, or None: the grants in force covering
    every kind of it (their ids, `yolo:<repo>` for a yolo repo), or
    `full_access:<repo>` when the repo runs its builds with full access
    (nothing is asked there)."""
    if offer.role == "builder" and repo_full_access(config, offer.repo):
        return f"full_access:{offer.repo}"
    found = [grants.find(core, config, offer.repo, offer.role, k) for k in offer.kinds]
    if not all(found):
        return None
    return ",".join(dict.fromkeys(str(g) for g in found))


# asks correction 1 (vd_9cd22877b6a7/p1)
def _retire_covered_tx(core: Core, config: Any, now: datetime) -> int:
    """A `new` grant idea whose scope something else now covers (Always allow
    on a card, a grant made in Settings, a yolo or full-access repo) is done:
    Make this grant could only be refused. Why is kept as
    `evidence.covered_by`. Returns how many were retired."""
    retired = 0
    for row in store.findings(core.conn, state="new"):
        offer = stored_offer(row)
        if offer is None:
            continue
        try:
            scope = approvals.Offer(
                tuple(str(k) for k in offer["kinds"]), "", str(offer["role"]),
                str(offer["repo"]),
            )  # fmt: skip
        except (KeyError, TypeError):
            continue
        why = _covered(core, config, scope)
        if why is None:
            continue
        if store.set_state_tx(core.conn, row["id"], "done", now=now, expect=("new",)):
            core.conn.execute(
                "UPDATE improve_findings SET evidence_json ="
                " json_set(evidence_json, '$.covered_by', ?) WHERE id = ?",
                (why, row["id"]),
            )
            retired += 1
    return retired


# end asks correction 1


def _run_question(
    manager: "RunManager", q: Question, clusters: dict[tuple[str, ...], Cluster]
) -> None:
    core = manager.core
    run = core.get_run(q.run_id or "")
    repo = core.get_task(run.task_id).repo
    role = manager.grant_role(run)
    who = _role_label(role)
    if q.kind == "permission":
        tool, data = q.body.get("tool"), q.body.get("input")
        if not isinstance(tool, str) or not isinstance(data, dict):
            return
        allowed = bool((q.answer or {}).get("allow"))
        offer = _offer(manager, q)
        shape, sample = _shape(tool, data), scrubbed(data.get("description"))
        if offer is not None and allowed:
            key = ("permission", repo, role, *offer.kinds)
            c = clusters.setdefault(
                key, Cluster(key, "permission", repo, f"{offer.phrase} for {who}",
                             offer=offer),
            )  # fmt: skip
        else:
            cwd = Path(run.worktree) if run.worktree else None
            kind = classify(tool, data, cwd)
            phrase = "web tools" if tool in WEB_TOOLS else KIND_PHRASES.get(kind, kind)
            verdict = "allowed" if allowed else "denied"
            key = ("permission", repo, role, kind, _head(tool, data), verdict)
            c = clusters.setdefault(
                key, Cluster(key, "permission", repo, f"{phrase} for {who}")
            )
        c.verdicts.add("allowed" if allowed else "denied")
        c.add(q, run.task_id, head=shape, sample=sample)
        return
    if q.kind in DECISION_KINDS or (
        q.kind == ROUTINE_KIND and q.body.get("escalated") is True
    ):
        key = ("decision", repo, role, q.kind)
        c = clusters.setdefault(
            key,
            Cluster(key, "decision", repo, f"{DECISION_WHAT[q.kind]} from {who}"),
        )
        c.add(q, run.task_id, sample=_decision_sample(q))


def _workflow_question(
    core: Core, q: Question, clusters: dict[tuple[str, ...], Cluster]
) -> None:
    from switchboard.workflow import questions as wq

    task = wq.task_of(core, q)
    action = (q.answer or {}).get("action")
    compose = q.body.get("compose")
    if compose == "ask":
        # builders decide: by the asking agent's capability, Core's own
        cap = q.body.get("capability")
        cap = cap if cap in CAPABILITIES else ""
        who = f"{cap} agents of composed tasks" if cap else "composed tasks"
        key = ("decision", task.repo, cap, "ask")
        c = clusters.setdefault(
            key, Cluster(key, "decision", task.repo, f"questions from {who}")
        )
        c.add(q, task.id, sample=_decision_sample(q))
        return
    if compose in COMPOSE_STOPS and action == "stop":
        cls = str(compose)
    elif not compose and action in TAKEOVER_ACTIONS:
        cls = _token(q.body.get("gate") or q.body.get("error_kind"))
    else:
        return
    key = ("takeover", task.repo, q.kind, cls)
    what = CLASS_LABELS.get(cls, f"a {cls.replace('_', ' ')} stop")
    c = clusters.setdefault(key, Cluster(key, "takeover", task.repo, what))
    c.verdicts.add(str(action))
    c.add(q, task.id)


def collect(
    manager: "RunManager", settings: ImproveSettings, now: datetime
) -> list[Cluster]:
    """Every pattern of the window, oldest question first within each."""
    core = manager.core
    since = iso(now - timedelta(days=settings.asks_days))
    yours = sorted(approvals.YOUR_ANSWERERS)
    marks = ",".join("?" * len(yours))
    clusters: dict[tuple[str, ...], Cluster] = {}
    tables = (
        ("questions", Question.from_row),
        ("workflow_questions", Question.from_workflow_row),
    )
    for table, build in tables:
        rows = core.conn.execute(
            f"SELECT * FROM {table} WHERE status = 'answered' AND answered_at >= ?"
            f" AND answered_by IN ({marks}) ORDER BY answered_at, rowid",
            (since, *yours),
        ).fetchall()
        for row in rows:
            q = build(row)
            try:
                if q.run_id is not None:
                    _run_question(manager, q, clusters)
                else:
                    _workflow_question(core, q, clusters)
            except NotFound:
                continue  # its run, task or workflow is gone
    return list(clusters.values())


# --- findings ------------------------------------------------------------------


def fingerprint(key: tuple[str, ...]) -> str:
    return "asks:" + hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]


def _cut(text: str) -> str:
    return text if len(text) <= TITLE_MAX else text[: TITLE_MAX - 1] + "…"


def title_of(c: Cluster) -> str:
    n = c.count
    if c.cluster == "permission":
        verb = "allowed" if c.verdicts == {"allowed"} else "denied"
        return _cut(f"You {verb} {c.label} on {c.repo} {n} times")
    if c.cluster == "takeover":
        how = {
            frozenset({"manual"}): f"You finished {n} tasks by hand",
            frozenset({"cancel"}): f"You cancelled {n} tasks",
            frozenset({"stop"}): f"You stopped {n} tasks",
        }.get(frozenset(c.verdicts), f"You took over or cancelled {n} tasks")
        return _cut(f"{how} on {c.repo} at {c.label}")
    return _cut(f"You answered {n} {c.label} on {c.repo}")


def _summary(c: Cluster, days: int) -> str:
    tasks = len(c.tasks)
    return (
        f"Seen {c.count} times on {tasks} task{'s' if tasks != 1 else ''} in the"
        f" last {days} days."
        + (f" Make this grant: {c.offer.label}." if c.offer else "")
    )


def _detail(c: Cluster, days: int, heads: list[dict[str, Any]]) -> str:
    lines = [_summary(c, days)]
    if heads:
        lines += ["", "Requests (scrubbed):"]
        lines += [f"- {h['shape']} (x{h['n']})" for h in heads]
    if c.samples:
        lines += ["", "What the agents wrote (their words, scrubbed):"]
        lines += [f"- {s}" for s in c.samples[-MAX_SAMPLES:]]
    return "\n".join(lines)


def evidence_of(c: Cluster, title: str) -> dict[str, Any]:
    heads = [{"shape": s, "n": n} for s, n in c.heads.most_common(MAX_HEADS)]
    ev: dict[str, Any] = {
        "cluster": c.cluster,
        "count": c.count,
        "tasks": len(c.tasks),
        "question_ids": c.question_ids[-MAX_IDS:],
        "heads": heads,
        "samples": c.samples[-MAX_SAMPLES:],
        "label": title,
    }
    if c.offer is not None:
        ev["offer"] = {
            "repo": c.offer.repo,
            "role": c.offer.role,
            "kinds": list(c.offer.kinds),
            "label": c.offer.label,
        }
        ev["labelled"] = True  # Core's title: never sent to the labeller
    return ev


def run_asks(
    core: Core, manager: "RunManager", settings: ImproveSettings, now: datetime
) -> int:
    """The asks check: every pattern of the window counted, each one at the
    threshold filed (or merged). Returns how many findings are new."""
    config = manager.config
    aliases = {r.alias for r in config.repos}
    created = patterns = 0
    with core.tx():
        for c in collect(manager, settings, now):
            if c.count < settings.asks_min_count or c.repo not in aliases:
                continue
            if c.offer is not None and _covered(core, config, c.offer):
                continue  # a filed one is retired below (asks correction 1)
            patterns += 1
            title = title_of(c)
            ev = evidence_of(c, title)
            _, new = store.upsert_finding_tx(
                core.conn, source=SOURCE, kind="idea", fingerprint=fingerprint(c.key),
                title=title, summary=_summary(c, settings.asks_days),
                detail_md=_detail(c, settings.asks_days, ev["heads"]),
                evidence=ev, now=now,
            )  # fmt: skip
            created += new
        retired = _retire_covered_tx(core, config, now)  # asks correction 1
    core.set_kv(LAST_KEY, f"ok: {patterns} patterns, {created} new, {retired} covered")
    return created


# --- Make this grant -------------------------------------------------------------


def _row(core: Core, finding_id: str) -> Any:
    row = core.conn.execute(
        "SELECT * FROM improve_findings WHERE id = ?", (finding_id,)
    ).fetchone()
    if row is None:
        raise NoFinding(f"no finding {finding_id!r}")
    return row


def stored_offer(row: Any) -> dict[str, Any] | None:
    """The offer Core stored on an asks finding, or None."""
    if row["source"] != SOURCE:
        return None
    try:
        offer = json.loads(row["evidence_json"] or "{}").get("offer")
    except (ValueError, AttributeError):
        return None
    return offer if isinstance(offer, dict) else None


def check_offer(manager: "RunManager", row: Any) -> approvals.Offer:
    """The finding's grant, recomputed now from the questions Core counted
    and checked against the config in force; GrantRefused otherwise."""
    core, config = manager.core, manager.config
    offer = stored_offer(row)
    if offer is None:
        raise GrantRefused("this idea offers no grant: start it or dismiss it")
    if row["state"] != "new":
        raise GrantRefused(f"this idea is {row['state']}, so it makes no grant now")
    want = (offer.get("repo"), offer.get("role"), tuple(offer.get("kinds") or ()))
    ids = json.loads(row["evidence_json"]).get("question_ids") or []
    found = None
    for qid in ids:
        try:
            q = core.get_question(str(qid))
        except NotFound:
            continue
        got = _offer(manager, q)
        if got is not None and (got.repo, got.role, got.kinds) == want:
            found = got
            break
    if found is None:
        raise GrantRefused("Core no longer finds this grant in the requests it counted")
    if found.repo not in {r.alias for r in config.repos}:
        raise GrantRefused(f"the repo {found.repo} is no longer registered")
    if found.role not in grants.ROLES:
        raise GrantRefused(f"no grant may name the role {found.role}")
    if found.kinds not in {kinds for kinds, _ in approvals.OFFERS.values()}:
        raise GrantRefused("no grant may cover these requests")
    if _covered(core, config, found):
        raise GrantRefused("a grant in force already covers these requests")
    return found


async def make_grant(
    manager: "RunManager", finding_id: str
) -> tuple[grants.Grant, list[str]]:
    """Make this grant: the operator's grant of the finding's offer, then
    every waiting question it covers answered. Returns (the grant, the
    answered question ids). NoFinding, or GrantRefused with nothing made."""
    core = manager.core
    offer = check_offer(manager, _row(core, finding_id))
    # No await from the check to the grant: the claim is the only gate.
    with core.tx():
        won = store.set_state_tx(
            core.conn, finding_id, "done", now=core.clock(), expect=("new",)
        )
    if not won:
        raise GrantRefused("this idea was just changed: reload the page")
    try:
        grant = grants.create(
            core, repo=offer.repo, roles=[offer.role], kinds=list(offer.kinds),
            by="operator", reason=f"Improve idea {finding_id}",
            repos=tuple(r.alias for r in manager.config.repos),
        )  # fmt: skip
    except grants.GrantError as exc:
        with core.tx():
            store.set_state_tx(
                core.conn, finding_id, "new", now=core.clock(), expect=("done",)
            )
        raise GrantRefused(str(exc)) from exc
    with core.tx():
        core.conn.execute(
            "UPDATE improve_findings SET evidence_json ="
            " json_set(evidence_json, '$.grant_id', ?) WHERE id = ?",
            (grant.id, finding_id),
        )
    answered = await manager.apply_grants()
    core.record_event(
        "improve", finding_id, GRANT_EVENT,
        finding_id=finding_id, grant_id=grant.id, answered=answered,
    )  # fmt: skip
    return grant, answered
