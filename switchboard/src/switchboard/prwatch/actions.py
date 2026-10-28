"""What the operator can do to a PR watch (P2 Task 4).

One module under every surface (the `switchboard pr` CLI, Telegram `/watch`
and its `pw:` buttons, the web API), so a refusal reads the same everywhere
and a stale button never writes.

Callback data is `pw:<verb>:<id>` (at most 64 bytes):

- `fix`, `ignore`, `stop`, `rewatch`: `<id>` is the watch id. `ignore` may
  carry a last part, `checks`, on a failed-checks notice (nothing to ignore
  there: it only records that the operator saw it).
- `start`: `<id>` is a draft delivery's task id (Task 9's "Start delivery").
- `delta`: `<id>` is a watch id; the draft stack review waits in kv
  `pr_watch.delta.draft.<watch id>` (Task 8's "Start review").
The poller's Re-watch button predates this order (`pw:<id>:rewatch`); it is
read too.
"""

from datetime import UTC, datetime

from switchboard.channels.action_labels import ACTION_LABELS
from switchboard.core.models import agent_title
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso
from switchboard.prwatch import gh_reads, notices, store
from switchboard.prwatch.fixup import FixupRefused, start_fixup
from switchboard.prwatch.store import WatchRow

PREFIX = "pw"
VERBS = ("fix", "ignore", "stop", "rewatch", "start", "delta")
DELTA_KV = "pr_watch.delta.draft."
ACK_KV = "pr_watch.ack."
CALLBACK_MAX = 64

# The button labels live in the shared table (the dashboard reads it too).
LABELS = {
    v: ACTION_LABELS[f"pr_watch.{v}"] for v in ("fix", "ignore", "stop", "rewatch")
}

STOPPED = "This watch has stopped."
GONE = "That watch no longer exists."
BAD_BUTTON = "That button is no longer valid."

REFUSALS = {
    # 031 Task 14: a composed task's PR (or a Deliver one from before B)
    "not_delivery": "This PR was not opened by a Switchboard task, so there is no"
    " builder to send it to.",
    "pr_not_open": "The PR is no longer open.",
    "not_ours": "That PR's branch was not opened by Switchboard.",
    "head_moved": "The PR's branch moved since the last poll. Check it now, then try"
    " again.",
    "nothing_to_fix": "There is nothing open to fix: no open comment and no failed"
    " check.",
    "fixup_running": "A fix for this PR is already running.",
    "base_changed": "The PR now targets a different branch than its task did;"
    " fix it by hand.",
    # end 031 Task 14
}


class ActionError(Exception):
    """A request the operator can fix; the message is plain words."""

    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def refusal_text(exc: FixupRefused) -> str:
    return REFUSALS.get(exc.reason, f"Not sent: {exc.detail}")


def callback(verb: str, ident: str, last: str | None = None) -> str:
    data = f"{PREFIX}:{verb}:{ident}" + (f":{last}" if last else "")
    if len(data.encode()) > CALLBACK_MAX:
        raise ValueError("callback_data is limited to 64 bytes")
    return data


def parse_callback(data: str) -> tuple[str, str, str | None]:
    """`(verb, id, last)`; ValueError when it is not a watch button."""
    parts = data.split(":")
    if len(parts) not in (3, 4) or parts[0] != PREFIX:
        raise ValueError(f"unknown callback data {data!r}")
    verb, ident = parts[1], parts[2]
    if verb not in VERBS and parts[2] == "rewatch":  # the poller's order
        verb, ident = "rewatch", parts[1]
    if verb not in VERBS or not ident:
        raise ValueError(f"unknown callback data {data!r}")
    return verb, ident, parts[3] if len(parts) == 4 else None


# --- reads -------------------------------------------------------------------


def title_of(core: Core, task_id: str) -> str:
    from switchboard.workflow import records

    task = core.get_task(task_id)
    source = records.task_source(core, task.id)
    return agent_title(task, source.source if source is not None else None)


def watch_or_gone(core: Core, watch_id: str) -> WatchRow:
    watch = store.get_watch(core.conn, watch_id)
    if watch is None:
        raise ActionError(GONE, status=404)
    return watch


def live_or_stopped(core: Core, watch_id: str) -> WatchRow:
    watch = watch_or_gone(core, watch_id)
    if watch.state == "stopped":
        raise ActionError(STOPPED)
    return watch


def _clock(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone(UTC).strftime("%H:%M")


def judge_note(conn, watch_id: str) -> str | None:
    """The newest judgement of the watch when it failed or was discarded, as
    a fixed plain phrase. The stored error text is never shown (it may carry
    untrusted words); neither is any verdict note."""
    r = conn.execute(
        "SELECT state, error FROM pr_watch_judgements WHERE watch_id = ?"
        " ORDER BY id DESC LIMIT 1",
        (watch_id,),
    ).fetchone()
    return None if r is None else judge_phrase(r["state"], r["error"])


# P2e Task 5 fix round 1: the phrase on its own, for a preloaded judgement row
def judge_phrase(state: str, error: str | None) -> str | None:
    """`judge_note`'s fixed phrase for a judgement's state and error."""
    if state not in ("failed", "discarded"):
        return None
    err = (error or "").lower()
    if state == "failed":
        return "judge: timed out" if "time" in err else "judge: failed"
    if "head" in err:
        return "judge: answer discarded (wrong head)"
    return "judge: answer discarded"


# end P2e Task 5 fix round 1


def line(core: Core, w: WatchRow) -> str:
    """`pw_… o/r#12 watching · checks passed · 2 open comments · next poll 14:05`;
    a stopped watch says why, a parked or failing one says `last_error`."""
    n = store.open_comment_count(core.conn, w.id)
    parts = [
        w.state if w.state != "stopped" else f"stopped ({w.stop_reason})",
        f"checks {w.checks}",
        f"{n} open comment{'' if n == 1 else 's'}",
    ]
    if w.state == "watching":
        parts.append(f"next poll {_clock(w.next_poll_at)}")
    if w.last_error and w.state != "stopped":
        parts.append(f"last error: {w.last_error}")
    if (note := judge_note(core.conn, w.id)) and w.state != "stopped":
        parts.append(note)
    return f"{w.id} {w.slug}#{w.number} " + " · ".join(parts)


def row(core: Core, w: WatchRow) -> dict:
    """The API's view of a watch."""
    return {
        "id": w.id,
        "url": w.url,
        "slug": w.slug,
        "number": w.number,
        "task_id": w.task_id,
        "state": w.state,
        "stop_reason": w.stop_reason,
        "pr_state": w.pr_state,
        "checks": w.checks,
        "open_comments": store.open_comment_count(core.conn, w.id),
        "last_error": w.last_error,
        "judge_error": judge_note(core.conn, w.id),
        "next_poll_at": w.next_poll_at,
    }


# --- writes ------------------------------------------------------------------


def watch(core: Core, settings, text: str) -> tuple[WatchRow, bool]:
    """Watch the PR named by a URL or `o/r#n` (a manual watch)."""
    try:
        slug, number = gh_reads.parse_pr_url(text)
    except ValueError:
        raise ActionError(
            "Use a pull request URL (https://github.com/o/r/pull/12) or o/r#12.",
            status=422,
        ) from None
    return core.start_watch(
        slug=slug,
        number=number,
        url=f"https://github.com/{slug}/pull/{number}",
        task_id=None,
        origin="manual",
        settings=settings,
    )


def stop(core: Core, watch_id: str) -> WatchRow:
    live_or_stopped(core, watch_id)
    core.stop_watch(watch_id, "operator")
    return watch_or_gone(core, watch_id)


def rewatch(core: Core, watch_id: str) -> WatchRow:
    w = watch_or_gone(core, watch_id)
    if w.state == "stopped":
        raise ActionError(STOPPED)
    if w.state != "parked":
        raise ActionError("This watch is not paused; it is already being watched.")
    with core.tx():
        store.rewatch_tx(core.conn, watch_id, core.clock())
    return watch_or_gone(core, watch_id)


def check_soon(core: Core, watch_id: str) -> WatchRow:
    """From a process that does not run the watcher (the CLI): make the watch
    due now; the daemon's next pass (within a minute) reads it."""
    w = live_or_stopped(core, watch_id)
    if w.state == "parked":
        raise ActionError("This watch is paused after errors; re-watch it first.")
    with core.tx():
        core.conn.execute(
            "UPDATE pr_watches SET next_poll_at = ?, updated_at = ? WHERE id = ?",
            (iso(core.clock()), iso(core.clock()), watch_id),
        )
    return watch_or_gone(core, watch_id)


def ignore(core: Core, watch_id: str, *, checks: bool = False) -> int:
    """Ignore every open item of the watch as of now (ruling R8: a comments
    notice's key is a digest, so the tap covers what is open, not a list).
    On a failed-checks notice it only records that the operator saw it.
    Returns the number of items ignored; nothing else is written when none."""
    w = live_or_stopped(core, watch_id)
    with core.tx():
        if checks:
            if core.get_kv(ACK_KV + watch_id) == (w.head_sha or ""):
                return 0
            core.conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " updated_at = excluded.updated_at",
                (ACK_KV + watch_id, w.head_sha or "", core.now()),
            )
            store._event(
                core.conn, core.clock(), watch_id, "pr_watch.ack",
                head_sha=w.head_sha,
            )  # fmt: skip
            return 0
        cur = core.conn.execute(
            # P2 final: exactly the items the count calls open
            "UPDATE pr_watch_items SET ignored = 1 WHERE rowid IN (SELECT i.rowid"
            " FROM pr_watch_items i WHERE i.watch_id = ? AND "
            + store.OPEN_ITEM_SQL
            + ")",
            (watch_id, store.own_login(core.conn)),
            # end P2 final
        )
        if cur.rowcount:
            store._event(
                core.conn, core.clock(), watch_id, "pr_watch.ignored",
                items=cur.rowcount,
            )  # fmt: skip
        return cur.rowcount


# --- notice buttons ----------------------------------------------------------


def notice_buttons(core: Core, watch_id: str, key: str) -> list[notices.Button]:
    """The buttons of a recorded notice, by its condition key; none for the
    conditions that have none (and for a key a later task owns)."""
    w = store.get_watch(core.conn, watch_id)
    if w is None:
        return []
    kind = key.split(":", 1)[0]
    if kind not in ("comments", "checks_failed"):
        return []
    buttons: list[notices.Button] = []
    if w.task_id is not None:
        buttons.append((LABELS["fix"], callback("fix", watch_id)))
    last = None if kind == "comments" else "checks"
    buttons.append((LABELS["ignore"], callback("ignore", watch_id, last)))
    buttons.append((LABELS["stop"], callback("stop", watch_id)))
    return buttons


# --- the buttons -------------------------------------------------------------


async def send_to_builder(engine, watch_id: str, keys=None) -> str:
    """Start a fix task (031 Task 14: a composed task on the PR); the new
    task's id. ActionError for every refusal."""
    from switchboard.workflow.intake import AdmissionRefused

    live_or_stopped(engine.core, watch_id)
    try:
        return await start_fixup(engine, watch_id, keys=keys)
    except FixupRefused as exc:
        raise ActionError(refusal_text(exc)) from exc
    except AdmissionRefused as exc:
        raise ActionError(f"Not started: {exc.reason}. Fix: {exc.fix}") from exc


NO_ENGINE = "Delivery workflows are not running."


async def handle_button(core: Core, engine, data: str) -> str:
    """The note for a `pw:` tap (at most 200 characters). Never raises on
    stale data; a stale button writes nothing. `engine` may be None: only
    fix, start and delta need it."""
    try:
        verb, ident, last = parse_callback(data)
    except ValueError:
        return BAD_BUTTON
    try:
        if engine is None and verb in ("fix", "start", "delta"):
            return NO_ENGINE
        if verb == "fix":
            task_id = await send_to_builder(engine, ident)
            return f"Sent to a builder: {title_of(core, task_id)}"
        if verb == "ignore":
            n = ignore(core, ident, checks=last == "checks")
            if last == "checks":
                return "Noted: you have seen these failed checks."
            if n == 0:
                return "Nothing left to ignore."
            return f"Ignoring {n} open comment{'' if n == 1 else 's'}."
        if verb == "stop":
            stop(core, ident)
            return "Stopped watching this PR."
        if verb == "rewatch":
            rewatch(core, ident)
            return "Watching again."
        if verb == "start":
            return await _start_draft(engine, ident)
        return await _start_delta(engine, ident)
    except ActionError as exc:
        return str(exc)
    except NotFound:
        return BAD_BUTTON


async def _start_draft(engine, task_id: str) -> str:
    """Task 9's "Start delivery": the dashboard's own start path. 031 Task
    14: a composed draft (`compose.admit.start_draft`)."""
    from switchboard.compose import admit
    from switchboard.workflow import intake, records

    core: Core = engine.core
    wf = records.workflow_for_task(core, task_id)
    if wf is None or wf.kind != "composed":
        return "That draft no longer exists."
    if wf.status != "draft":
        return "That task has already started."
    try:
        admit.start_draft(engine, task_id, by="operator", via="telegram")
    except intake.AdmissionRefused as exc:
        return f"Not started: {exc.reason}. Fix: {exc.fix}"[:200]
    return f"Started: {title_of(core, task_id)}"


async def _start_delta(engine, watch_id: str) -> str:
    """Task 8's "Start review": kv `pr_watch.delta.draft.<watch id>` holds the
    draft stack review's task id (`delta.draft_key`)."""
    from switchboard.workflow.stack import intake as stack_intake
    from switchboard.workflow.stack import records as stack_records
    from switchboard.workflow.stack.types import StackRefused

    core: Core = engine.core
    watch_or_gone(core, watch_id)
    task_id = core.get_kv(DELTA_KV + watch_id)
    if task_id is None:
        return "That review is no longer waiting."
    rv = stack_records.review_for_task(core, task_id)
    if rv is None:
        return "That review no longer exists."
    if rv.draft_task_id != task_id:
        return "That review has already started."
    try:
        await stack_intake.start_stack_review(
            engine, rv.id, by="operator", via="telegram"
        )
    except StackRefused as exc:
        if exc.kind == "not_draft":
            return "That review has already started."
        return f"Not started: {exc.reason}. Fix: {exc.fix}"[:200]
    return "Review started."
