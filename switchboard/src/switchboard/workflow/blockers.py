"""Repeated blockers in a delivery (Pair Task 14; spec §6.4 fix 1).

A blocker is anything that sends the build back or asks the operator: a
correction packet (review, validation, agent config), a builder's
`blockers` entry, or a step run's `decision` question. Each is keyed by its
packet id (None for a blocker or a decision) plus its normalised text, and
recorded per workflow in `blocker_keys` with the cycle it first and last
appeared in.

The rule: the first occurrence goes on (a question interrupts once); the same
key in a later cycle stops the delivery with one `stuck_repeat` failure
question, "Stuck on the same issue after N rounds: <sentence>". Its actions
are publish_draft (only with a candidate), manual and cancel: never
one_more_cycle, which would only ask the same thing again.
"""

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from switchboard.core.service import Core
from switchboard.core.store import new_id
from switchboard.workflow import questions

# Pair Task 14

STUCK_TEXT = "Stuck on the same issue after {n} rounds: {sentence}"
STUCK_ACTIONS = questions.STUCK_ACTIONS  # fix round 1: lives with the others
# Fix round 1 (ruling): a validation packet's summary is the same sentence for
# any failure of a check, so it is keyed by its evidence (the failing tests
# and first error lines) and stops only after this many cycles in a row.
VALIDATION_STREAK = 3
STUCK_EVENT = "deliver.stuck_repeat"
MAX_SENTENCE = 300

_SPACE = re.compile(r"\s+")
_DIGITS = re.compile(r"^\d+$")
# A git SHA, short or full: hex only, with at least one digit (so plain words
# such as "deadbeef" or "added" stay).
_SHA = re.compile(r"^(?=[0-9a-f]*\d)[0-9a-f]{7,64}$")
# Fix round 1: durations ("0.03s", "(1.2ms)") and memory addresses
# ("0x7f3a...") change between runs of the same failing check.
_DURATION = re.compile(r"^\(?\d+(\.\d+)?(ms|s)\)?[.,;:]?$")
_ADDR = re.compile(r"^0x[0-9a-f]+[>,.:;)]*$")


def normalise(text: str) -> str:
    """Casefold, collapse whitespace, and drop the tokens that change from
    one round to the next without changing the issue: digits-only tokens
    (counts, line numbers) and SHAs. Tokens are split on whitespace, so a
    token with punctuation ("1:", "L42") stays."""
    tokens = _SPACE.split(text.casefold().strip())
    kept = [
        t
        for t in tokens
        if t
        and not _DIGITS.match(t)
        and not _SHA.match(t)
        and not _DURATION.match(t)
        and not _ADDR.match(t)
    ]
    return " ".join(kept)


def blocker_key(packet_ref: str | None, text: str) -> str:
    body = f"{packet_ref or ''}\n{normalise(text)}"
    return hashlib.sha256(body.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Seen:
    key: str
    first_cycle: int
    repeat: bool
    rounds: int = 1  # fix round 1: cycles seen (in a row, for a streak key)


def _in_tx(core: Core) -> None:
    if not core.conn.in_transaction:
        raise AssertionError("needs core.tx()")


def record_tx(
    core: Core,
    wf_id: str,
    cycle: int,
    items: list[tuple[str | None, str]],
    *,
    streak: bool = False,
) -> list[Seen]:
    """Inside core.tx(): record each (packet ref, text) of `cycle`. `repeat`
    is True when the key was first seen in an earlier cycle; the same key
    twice in one cycle (a decision, then the builder's blocker) is not.

    `streak` (validation packets, fix round 1): the key counts cycles in a
    row: a gap resets it (`first_cycle` moves to this cycle, `seen` to 1),
    and `repeat` is True only from VALIDATION_STREAK cycles in a row."""
    _in_tx(core)
    out: list[Seen] = []
    for ref, text in items:
        key = blocker_key(ref, text)
        row = core.conn.execute(
            "SELECT first_cycle, last_cycle, seen FROM blocker_keys"
            " WHERE workflow_id = ? AND key = ?",
            (wf_id, key),
        ).fetchone()
        if row is None:
            core.conn.execute(
                "INSERT INTO blocker_keys(workflow_id, key, packet_ref, sentence,"
                " first_cycle, last_cycle, seen) VALUES (?,?,?,?,?,?,1)",
                (wf_id, key, ref, sentence(text), cycle, cycle),
            )
            out.append(Seen(key, cycle, False, 1))
            continue
        first, last, seen = (
            int(row["first_cycle"]),
            int(row["last_cycle"]),
            int(row["seen"]),
        )
        if cycle > last:
            if streak and cycle != last + 1:
                first, seen = cycle, 1
            else:
                seen += 1
            core.conn.execute(
                "UPDATE blocker_keys SET first_cycle = ?, last_cycle = ?, seen = ?"
                " WHERE workflow_id = ? AND key = ?",
                (first, cycle, seen, wf_id, key),
            )
        repeat = seen >= VALIDATION_STREAK if streak else first < cycle
        out.append(Seen(key, first, repeat, seen))
    return out


def rounds(core: Core, wf_id: str, key: str) -> int:
    """How many cycles the key appeared in."""
    row = core.conn.execute(
        "SELECT seen FROM blocker_keys WHERE workflow_id = ? AND key = ?",
        (wf_id, key),
    ).fetchone()
    return int(row["seen"]) if row else 1


def sentence(text: str) -> str:
    """The one line the operator reads."""
    line = _SPACE.sub(" ", text).strip()
    if len(line) > MAX_SENTENCE:
        line = line[: MAX_SENTENCE - 1].rstrip() + "…"
    return line


def stuck_text(n: int, text: str) -> str:
    return STUCK_TEXT.format(n=n, sentence=sentence(text))


def attention_key(wf_id: str, key: str) -> str:
    """The attention item key of a blocker: the blocker key, scoped to its
    workflow (`attention_items.key` is unique across the daemon)."""
    return f"blocker:{wf_id}:{key}"


def gate_tx(core: Core, kind: str, key: str, task_id: str | None) -> None:
    """Inside core.tx(): the attention item for a blocker (one per key: the
    same key again returns the first item, so it is never pushed twice)."""
    from switchboard import attention, attention_store

    attention_store.record_tx(
        core,
        attention.Event(
            kind=kind,
            key=key,
            task_id=task_id,
            at=core.clock(),
            blocking=True,
        ),
    )


def stuck_body(
    core: Core,
    wf_id: str,
    qid: str,
    seen: Seen,
    text: str,
    *,
    packets: list[dict] | None = None,
    source: str = "blockers",
) -> dict[str, Any]:
    """The `stuck_repeat` failure question's body. `publish_draft` is offered
    only when there is a candidate to publish (as the cap question's)."""
    from switchboard.workflow import records
    from switchboard.workflow.core_steps import allowed_by  # imports engine

    n = rounds(core, wf_id, seen.key)
    unresolved = list(packets or [])
    body: dict[str, Any] = {
        "error_kind": "stuck_repeat",
        "detail": stuck_text(n, text),
        "sentence": sentence(text),
        "rounds": n,
        "blocker_key": seen.key,
        "first_cycle": seen.first_cycle,
        "packets": [
            {
                "id": p.get("ref"),
                "summary_plain": p.get("summary_plain"),
                "file": p.get("file"),
                "line_start": p.get("line_start"),
                "severity": p.get("severity"),
            }
            for p in unresolved
        ],
        "actions": [],
        "plan": {},
    }
    latest = records.latest_candidate(core, wf_id)
    if latest is not None:
        body["agent_config_paths"] = list(latest.agent_config_paths)
        body["plan"]["publish_draft"] = {
            "next": "publish",
            "purpose": "initial",
            "input": {
                "candidate_id": latest.id,
                "not_approved": True,
                "unresolved": unresolved,
                "unresolved_source": source,
                "cap_question": qid,
                "agent_config_paths": list(latest.agent_config_paths),
                "agent_config_allowed_by": allowed_by(core, latest),
            },
        }
    body["actions"] = [
        a for a in STUCK_ACTIONS if a != "publish_draft" or latest is not None
    ]
    return body


def raise_stuck_tx(
    core: Core,
    *,
    wf_id: str,
    task_id: str,
    step_id: str | None,
    seen: Seen,
    text: str,
    packets: list[dict] | None = None,
    source: str = "blockers",
) -> str:
    """Inside core.tx(): the one `stuck_repeat` failure question and its
    attention item (`deliver.stuck_repeat`, keyed by the blocker). Returns
    the question id. The caller has closed the step."""
    from switchboard.workflow import questions

    qid = new_id("q")
    body = stuck_body(core, wf_id, qid, seen, text, packets=packets, source=source)
    questions.raise_tx(
        core, wf_id=wf_id, step_id=step_id, kind="failure", body=body, question_id=qid
    )
    core._event(
        "workflow",
        wf_id,
        STUCK_EVENT,
        question_id=qid,
        blocker_key=seen.key,
        rounds=body["rounds"],
        first_cycle=seen.first_cycle,
    )
    gate_tx(core, STUCK_EVENT, f"stuck:{wf_id}:{seen.key}", task_id)
    return qid


def known_key(core: Core, wf_id: str, seen: list[Seen]) -> str:
    """The blocker key whose attention item already exists (a decision on
    the same issue), else the first: one item per issue, never two pushes."""
    for s in seen:
        row = core.conn.execute(
            "SELECT 1 FROM attention_items WHERE key = ?",
            (attention_key(wf_id, s.key),),
        ).fetchone()
        if row is not None:
            return s.key
    return seen[0].key


def first_repeat(seen: list[Seen]) -> int | None:
    """The index of the first repeated key, or None (spec §6.4 fix 1, F4:
    any repeat stops, not only a correction made of repeats)."""
    return next((i for i, s in enumerate(seen) if s.repeat), None)


def packet_text(p: dict) -> str:
    return str(p.get("summary_plain") or p.get("evidence") or "")


def validation_text(p: dict) -> str:
    """A validation packet's key text: its evidence (the failing check's
    exit line and output tail), not its fixed summary (fix round 1)."""
    return str(p.get("evidence") or p.get("summary_plain") or "")


def decision_text(body: dict[str, Any]) -> str:
    """The question text of an AskUserQuestion body (every question, in
    order); falls back to the body as given."""
    qs = body.get("questions")
    if isinstance(qs, list):
        parts = [str(q.get("question", "")) for q in qs if isinstance(q, dict)]
        if any(parts):
            return " ".join(p for p in parts if p)
    return str(body.get("question") or body.get("text") or "")


def deny_answer(body: dict[str, Any], text: str) -> dict[str, Any]:
    """The answer a repeated decision gets: denied with the stuck text (the
    Claude runtime denies the tool with it; others read it as the answer)."""
    qs = body.get("questions")
    answers: dict[str, str] = {}
    if isinstance(qs, list):
        for q in qs:
            if isinstance(q, dict) and isinstance(q.get("question"), str):
                answers[q["question"]] = text
    return {"answers": answers, "deny": text}


# end Pair Task 14
