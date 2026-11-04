"""Labelling Miner findings with a cheap model (P5a Task 4, decision I7).

The Miner files each pattern as a `new` finding of kind `idea` with a counted
title. `label_new` sends up to 20 of them (`BATCH`), their redacted shapes
inside `prompting.fence` and nothing else from the transcripts, in one
tool-less call (`core/model_call.py`) with `prompts/label-v1.md`, and applies
`[{fingerprint, title, kind, why, est_minutes_saved}]` back: title, kind and
summary (the `why`), plus the minutes estimate, and a mark in `evidence` that
stops a second labelling. Nothing else changes.

The answer is untrusted. It is read leniently (prose around the JSON, unknown
keys) and strictly where it matters: a fingerprint that was not sent, a
repeated one, a kind that is not text or a title with no words discards the
whole answer, and nothing is changed (the call is still billed and recorded).
A fingerprint left out stays unlabelled for the next run. A kind outside the
startable set (decision I9: no permission or access kind exists) becomes
`idea`. Text is plain: control characters stripped, `<` and `>` replaced, cut.

The call runs only when the account is known, the spare-quota window is open,
no delivery waits and this week's spend is under the cap. With no account it
writes nothing at all; any other reason is kept in kv `improve.label.last`
(`LAST_KEY`) as `skipped: <reason>`. Spend is recorded for every call that was
made, billed or not.

asks Task 3: the asks check's ideas (sb/improve/asks.py) are a second batch
of up to 20, in their own call with `prompts/asks-label-v1.md`, each in an
`ask` fence holding Core's counts and label, the scrubbed command shapes and
the scrubbed agent samples. The answer is read by the same `parse`; extra
keys (an "offer", a "grant") are dropped like any other. A grant idea is
stored labelled by Core, so it is never sent, and `store.apply_label_tx`
refuses one anyway: model output never makes or changes an offer.
"""

import json
import logging
import re
from collections.abc import Callable  # asks Task 3
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from switchboard.config import ImproveSettings
from switchboard.core import agent_sessions, spend  # 048 Task 2, 056 Task 3
from switchboard.core.model_call import ModelResult, NoAccount
from switchboard.core.service import Core
from switchboard.improve import store
from switchboard.improve.spare import estimate_usd, spare_reason
from switchboard.workflow.prompting import fence

log = logging.getLogger(__name__)

LAST_KEY = "improve.label.last"
PROMPT = Path(__file__).parent / "prompts" / "label-v1.md"
SYSTEM = (
    "You label patterns from work logs. Answer with the JSON the user message"
    " asks for, nothing else."
)
# asks Task 3: the asks check's ideas get their own prompt and system line
ASKS_PROMPT = Path(__file__).parent / "prompts" / "asks-label-v1.md"
ASKS_SYSTEM = (
    "You label repeated requests an AI team had to bring to its operator."
    " Answer with the JSON the user message asks for, nothing else."
)
# end asks Task 3
BATCH = 20
MAX_TOKENS = 4000
KINDS = frozenset({"script", "doc", "ui", "copy", "rule", "prompt", "instructions"})
TITLE_MAX, SUMMARY_MAX, MAX_MINUTES = 80, 200, 10_000.0


class LabelClient(Protocol):
    """`model_call.ModelClient` (tests: a fake with the same two methods)."""

    def account(self) -> str | None: ...

    async def ask(
        self, prompt: str, *, system: str, model: str, max_tokens: int | None = None
    ) -> ModelResult: ...


def _plain(text: Any, limit: int) -> str:
    """Untrusted model text as plain words: control characters become spaces,
    `<` and `>` are replaced, whitespace is collapsed, then cut."""
    flat = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(text))
    flat = flat.replace("<", "(").replace(">", ")")
    flat = re.sub(r"\s+", " ", flat).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _prompt(rows: list[Any]) -> str:
    blocks = []
    for r in rows:
        ev = json.loads(r["evidence_json"])
        blocks.append(
            fence(
                "pattern",
                f"fingerprint: {r['fingerprint']}\n"
                f"type: {ev.get('pattern', '')}\n"
                f"sessions: {ev.get('sessions', '')}\n"
                f"occurrences: {ev.get('occurrences', '')}\n"
                f"shape: {ev.get('shape', '')}",
            )
        )
    return PROMPT.read_text() + "\n" + "\n".join(blocks) + "\n"


# asks Task 3
def _asks_prompt(rows: list[Any]) -> str:
    """The asks check's ideas: Core's counts and label, the scrubbed command
    shapes and the scrubbed agent samples, each idea in one `ask` fence."""
    blocks = []
    for r in rows:
        ev = json.loads(r["evidence_json"])
        heads = "; ".join(
            f"{h.get('shape', '')} (x{h.get('n', '')})" for h in ev.get("heads") or []
        )
        samples = "\n".join(f"- {s}" for s in ev.get("samples") or [])
        blocks.append(
            fence(
                "ask",
                f"fingerprint: {r['fingerprint']}\n"
                f"type: {ev.get('cluster', '')}\n"
                f"count: {ev.get('count', '')}\n"
                f"tasks: {ev.get('tasks', '')}\n"
                f"core label: {ev.get('label', '')}\n"
                f"shapes: {heads}\n"
                f"samples (the agents' words):\n{samples}",
            )
        )
    return ASKS_PROMPT.read_text() + "\n" + "\n".join(blocks) + "\n"


# end asks Task 3


def parse(text: str, sent: set[str]) -> list[dict[str, Any]] | None:
    """The labels in the answer, or None when it must be discarded."""
    start, end = text.find("["), text.rfind("]")
    try:
        items = json.loads(text[start : end + 1])
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            return None
        fp = item.get("fingerprint")
        kind = item.get("kind")
        if not isinstance(fp, str) or fp not in sent or fp in seen:
            return None
        if not isinstance(kind, str):
            return None
        title = _plain(item.get("title", ""), TITLE_MAX)
        if not title:
            return None
        seen.add(fp)
        minutes = item.get("est_minutes_saved")
        ok = isinstance(minutes, int | float) and not isinstance(minutes, bool)
        out.append({
            "fingerprint": fp, "title": title,
            "kind": kind if kind in KINDS else "idea",
            "summary": _plain(item.get("why", ""), SUMMARY_MAX),
            "minutes": min(max(float(minutes), 0.0), MAX_MINUTES) if ok else None,
        })  # fmt: skip
    return out


async def label_new(
    core: Core,
    client: LabelClient,
    settings: ImproveSettings,
    *,
    now: datetime,
) -> int:
    """One labelling call for up to 20 unlabelled miner findings, then (asks
    Task 3) one for up to 20 unlabelled asks findings; returns how many were
    labelled."""
    rows = store.unlabelled(core.conn, ("miner",), BATCH)  # asks Task 1
    done = await _label_batch(
        core, client, settings, rows, prompt=_prompt, system=SYSTEM,
        source="miner", now=now,
    )  # fmt: skip
    # asks Task 3: the asks check's ideas, in their own batch and prompt
    rows = store.unlabelled(core.conn, ("asks",), BATCH)
    done += await _label_batch(
        core, client, settings, rows, prompt=_asks_prompt, system=ASKS_SYSTEM,
        source="asks", now=now,
    )  # fmt: skip
    # end asks Task 3
    return done


async def _label_batch(
    core: Core,
    client: LabelClient,
    settings: ImproveSettings,
    rows: list[Any],
    *,
    prompt: Callable[[list[Any]], str],
    system: str,
    source: str,
    now: datetime,
) -> int:
    """One call for `rows` (none: no call), gated and recorded as above."""
    if not rows:
        return 0
    text = prompt(rows)
    est = estimate_usd(text, 0)
    alias = client.account()
    if alias is None:
        return 0  # waits, writes nothing
    skip = spare_reason(core, settings, alias, now, est)
    if skip is not None:
        core.set_kv(LAST_KEY, f"skipped: {skip}")
        return 0
    try:
        # 048 Task 2: a short slot in Agents (plan P2)
        model = spend.model_for(core, settings.label_model)  # 056 Task 3
        result = await agent_sessions.short_call(
            core, kind="labeller", label=f"Labeller: {source}", prompt=text,
            call=lambda: client.ask(
                text, system=system, model=model, max_tokens=MAX_TOKENS
            ),
            text_of=lambda r: r.text,
            cost_of=lambda r: r.usage_usd or None,
            usage_of=lambda r: getattr(r, "usage", None),  # 056 Task 1
            account=alias, model=model,
        )  # fmt: skip
    # P5a Task 9: the account was lost between the gate and the call: the
    # call never started, so nothing is billed or written.
    except NoAccount:
        return 0
    # end P5a Task 9
    except Exception as exc:
        log.warning("label call failed: %s", type(exc).__name__)
        with core.tx():  # the call may have been billed
            store.record_spend_tx(
                core.conn, source=source, model=settings.label_model, usd=est, now=now
            )
        core.set_kv(LAST_KEY, f"failed: {type(exc).__name__}")
        return 0
    with core.tx():
        store.record_spend_tx(
            core.conn, source=source, model=settings.label_model,
            usd=result.usage_usd if result.usage_usd > 0 else est, now=now,
        )  # fmt: skip
    labels = parse(result.text, {r["fingerprint"] for r in rows})
    if labels is None:
        core.set_kv(LAST_KEY, "discarded: bad answer")
        return 0
    ids = {r["fingerprint"]: r["id"] for r in rows}
    done = 0
    with core.tx():
        for lab in labels:
            done += store.apply_label_tx(
                core.conn, ids[lab["fingerprint"]], title=lab["title"],
                kind=lab["kind"], summary=lab["summary"],
                est_minutes_saved=lab["minutes"], now=now,
            )  # fmt: skip
    core.set_kv(LAST_KEY, f"ok: {done} labelled")
    return done
