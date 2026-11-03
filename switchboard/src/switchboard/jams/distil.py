"""Distil and revise (047 Task 4; spec §5).

A **Spec / Note / Roadmap item** click sends the jam's agent a Core-written
turn: the kind's template, "write it from the whole conversation", and the
reply format `switchboard.jam_output/1`. A revise sends the latest version
fenced as data, the operator's words, and the same reply format; its result
is the next version of that output.

The reply is the turn's final message (`RunManager.turn_finished` calls
`on_turn`). One that does not parse gets one retry with the reason quoted; a
second failure keeps the raw text as a `note` draft marked unformatted, so
nothing the agent wrote is lost.

Turn order (plan D11): a distil or revise is refused while the agent is
answering, and the operator's messages are refused while a draft is being
written, so the turn that ends next is the distil's own. An open distil
whose run ended without an answer (stopped, failed) is closed `failed` when
the next one is asked for.
"""

import json
import logging
import re
import sqlite3
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from switchboard.core.service import Core
from switchboard.jams import service, store
from switchboard.workflow.docs_pr import slugify
from switchboard.workflow.prompting import fence

log = logging.getLogger(__name__)

SCHEMA_ID = "switchboard.jam_output/1"
MARKDOWN_MAX = 200_000
TITLE_MAX = 200
SLUG_MIN = 3
DRAFT_LABEL = "jam_draft"
BUSY = "a draft is being written; wait for it"
ANSWERING = "the agent is answering; try again when it is idle"
ENDED = ("done", "stopped", "failed")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_FENCED = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


class JamOutputV1(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_: Literal["switchboard.jam_output/1"] = Field(alias="schema")
    kind: Literal["spec", "note", "roadmap"]
    title: Annotated[str, StringConstraints(max_length=2000)]
    slug: Annotated[str, StringConstraints(max_length=2000)]
    markdown: str


TEMPLATES: dict[str, str] = {
    "spec": (
        "A design spec in the layout of docs/superpowers/specs/: a `# Title`, "
        "a Date and Status line, then `## 1. Intent` (the operator's words, "
        "the decisions made, what success looks like, the assumptions), "
        "`## 2. Approach` (with what was rejected and why), then sections "
        "for data, behaviour, API, UI, errors and tests as the idea needs, "
        "`## Not in v1`, and `## Slices` (one PR each)."
    ),
    "note": (
        "A note: a `# Title`, a two-line summary, then the body in plain "
        "sections (what was found, what was decided, what is open)."
    ),
    "roadmap": (
        "A roadmap item in the layout of docs/superpowers/followups/README.md: "
        "a `### NNN — Title` heading (Core sets the number), `**Status:** "
        "idea.`, `**Problem.**` in the operator's words, `**Idea.**`, "
        "`**Done looks like.**`, and `**Open questions.**`."
    ),
}

REPLY_FORMAT = (
    "Reply with exactly one JSON object and nothing that contradicts it: "
    '{"schema": "switchboard.jam_output/1", "kind": "<kind>", "title": '
    '"<a short title>", "slug": "<lowercase-words-with-dashes>", "markdown": '
    '"<the whole document>"}. Put it in a ```json fence.'
)


def distil_text(kind: str) -> str:
    return "\n\n".join(
        [
            f"Switchboard: the operator asked for a {kind} draft. Write it from "
            "the whole conversation so far. Mark anything the operator did not "
            "decide as an assumption.",
            TEMPLATES[kind],
            REPLY_FORMAT.replace("<kind>", kind),
        ]
    )


def revise_text(latest: store.JamOutput, words: str) -> str:
    return "\n\n".join(
        [
            f"Switchboard: the operator is revising the {latest.kind} draft "
            f"'{latest.title}' (version {latest.version}), below. Apply what "
            "they ask and reply with the whole new version.",
            fence(DRAFT_LABEL, latest.markdown),
            f"The operator's words: {words}",
            REPLY_FORMAT.replace("<kind>", latest.kind),
        ]
    )


def retry_text(reason: str) -> str:
    return (
        "Switchboard could not read that as switchboard.jam_output/1 "
        f"({reason}). {REPLY_FORMAT}"
    )


# --- reading a reply ---------------------------------------------------------------


def _candidates(text: str) -> list[str]:
    """JSON object texts in `text`, the most likely last: fenced blocks, else
    every balanced `{...}` that starts a line or follows prose."""
    fenced = _FENCED.findall(text)
    if fenced:
        return fenced
    found: list[str] = []
    decoder = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            _, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        found.append(text[i:end])
        i = text.find("{", end)
    return found


def parse_output(text: str) -> JamOutputV1:
    """The last jam_output/1 object in the reply. ValueError, one line."""
    candidates = _candidates(text)
    if not candidates:
        raise ValueError("no jam_output/1 object in the reply")
    last_error = ""
    for raw in reversed(candidates):
        try:
            return JamOutputV1.model_validate(json.loads(raw))
        except (ValueError, ValidationError) as exc:
            last_error = str(exc).splitlines()[0][:200]
    raise ValueError(f"no valid jam_output/1 object: {last_error}")


def clean(out: JamOutputV1) -> tuple[str, str, str]:
    """(title, slug, markdown), Core-checked. ValueError: markdown too big
    or empty."""
    title = " ".join(_CONTROL.sub(" ", out.title).split())[:TITLE_MAX].strip()
    slug = slugify(out.slug)
    if len(slug) < SLUG_MIN:
        slug = slugify(title)
    if len(slug) < SLUG_MIN:
        slug = out.kind
    if len(out.markdown) > MARKDOWN_MAX:
        raise ValueError(f"the markdown is over {MARKDOWN_MAX} characters")
    if not out.markdown.strip():
        raise ValueError("the markdown is empty")
    return title or out.kind.capitalize(), slug, out.markdown


def check_kind(out: JamOutputV1, kind: str) -> None:
    if out.kind != kind:
        raise ValueError(f"the kind must stay {kind!r}, not {out.kind!r}")


# --- the turns -----------------------------------------------------------------------


def _close_stale(core: Core, jam: store.Jam) -> None:
    """An open distil whose run ended without an answer is closed `failed`."""
    d = store.open_distil(core, jam.jam_id)
    if d is None or d.message_id is None:
        return
    m = store.get_message(core, d.message_id)
    if m.run_id is None:
        return  # not given to a run yet (queued): still open
    run = core.get_run(m.run_id)
    retry_run = _retry_run(core, d)
    if run.status in ENDED and (retry_run is None or retry_run.status in ENDED):
        with core.tx():
            store.set_distil_tx(core, d.id, "failed", attempts=d.attempts)


def _retry_run(core: Core, d: store.JamDistil) -> Any:
    row = core.conn.execute(
        "SELECT run_id FROM jam_messages WHERE jam_id = ? AND kind = 'retry'"
        " AND created_at >= ? ORDER BY rowid DESC LIMIT 1",
        (d.jam_id, d.created_at),
    ).fetchone()
    if row is None or row["run_id"] is None:
        return None
    return core.get_run(row["run_id"])


def busy(core: Core, jam: store.Jam) -> bool:
    """A draft is being written (an open distil that is not stale)."""
    _close_stale(core, jam)
    return store.open_distil(core, jam.jam_id) is not None


def _answering(core: Core, jam: store.Jam) -> bool:
    run = service.current_run(core, jam)
    return run is not None and run.status in ("starting", "running", "waiting")


async def _ask(
    manager: Any, jam: store.Jam, *, kind: str, output_id: str | None, text: str,
    message_kind: str,
) -> None:  # fmt: skip
    core: Core = manager.core
    service.check_open(manager, jam)
    if busy(core, jam):
        raise ValueError(BUSY)
    if _answering(core, jam):
        raise ValueError(ANSWERING)
    try:
        with core.tx():
            msg = store.add_message_tx(core, jam.jam_id, message_kind, text)  # type: ignore[arg-type]
            store.add_distil_tx(
                core, jam_id=jam.jam_id, kind=kind, output_id=output_id,
                message_id=msg.id,
            )  # fmt: skip
            store.touch_tx(core, jam.jam_id)
    except sqlite3.IntegrityError:
        raise ValueError(BUSY) from None
    await service.deliver(manager, jam.jam_id, msg.id, kind=message_kind)


async def request(manager: Any, jam_id: str, kind: str) -> None:
    """A distil turn for a new output of `kind`. ValueError: BUSY,
    ANSWERING, archived, an unknown kind."""
    if kind not in TEMPLATES:
        raise ValueError(f"unknown kind {kind!r}")
    jam = store.get(manager.core, jam_id)
    await _ask(
        manager, jam, kind=kind, output_id=None, text=distil_text(kind),
        message_kind="distil",
    )  # fmt: skip


async def revise(manager: Any, jam_id: str, output_id: str, words: str) -> None:
    """A revise turn: the result is the next version of `output_id`."""
    core: Core = manager.core
    jam = store.get(core, jam_id)
    versions = store.versions(core, output_id)
    if not versions or versions[-1].jam_id != jam.jam_id:
        raise ValueError(f"output {output_id} is not this jam's")
    words = words.strip()
    if not words:
        raise ValueError("the message is empty")
    latest = versions[-1]
    await _ask(
        manager, jam, kind=latest.kind, output_id=output_id,
        text=revise_text(latest, words), message_kind="revise",
    )  # fmt: skip


async def on_turn(manager: Any, run_id: str, summary: str) -> None:
    """The jam run's turn ended: if a draft was asked for, read it (see the
    module docstring). Never raises."""
    try:
        await _on_turn(manager, run_id, summary)
    except Exception:
        log.exception("reading the jam draft of run %s failed", run_id)


async def _on_turn(manager: Any, run_id: str, summary: str) -> None:
    core: Core = manager.core
    jam = store.for_task(core, core.get_run(run_id).task_id)
    if jam is None:
        return
    d = store.open_distil(core, jam.jam_id)
    if d is None or d.message_id is None:
        return
    if store.get_message(core, d.message_id).run_id is None:
        return  # its message waits for a run; this turn is not its answer
    try:
        out = parse_output(summary)
        check_kind(out, d.kind)
        title, slug, markdown = clean(out)
    except ValueError as exc:
        if d.attempts == 0:
            with core.tx():
                store.set_distil_tx(core, d.id, "requested", attempts=1)
                msg = store.add_message_tx(
                    core, jam.jam_id, "retry", retry_text(str(exc))
                )
            await service.deliver(manager, jam.jam_id, msg.id, kind="retry")
            return
        with core.tx():
            store.add_output_tx(
                core, jam_id=jam.jam_id, kind="note",
                title=f"Could not format the {d.kind} draft",
                slug=f"unformatted-{d.kind}",
                markdown=summary[:MARKDOWN_MAX] or "(empty)",
                unformatted=True,
            )  # fmt: skip
            store.set_distil_tx(core, d.id, "failed", attempts=2)
        return
    with core.tx():
        store.add_output_tx(
            core, jam_id=jam.jam_id, kind=d.kind, title=title, slug=slug,
            markdown=markdown, output_id=d.output_id,
        )  # fmt: skip
        store.set_distil_tx(core, d.id, "done", attempts=d.attempts + 1)
