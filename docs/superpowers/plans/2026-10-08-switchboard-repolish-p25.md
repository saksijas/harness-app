# Switchboard repolish, Phases 2–5 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One Inbox with snooze and clear (Phase 2); a crew row, notice pills, one action-card frame and a working indicator in the chat (Phase 3); Settings in six pages with permission presets (Phase 4); a ⌘K palette, a keyboard map, task-draft cards and templates (Phase 5).

**Architecture:** The server keeps the words and the state: a pure `sb/inbox.py` builds inbox items from Core reads; snooze and clear are `events` rows (no table); one small migration adds `messages.kind` for notices; `task.created` events carry an `origin`. The browser derives every card from the same endpoints the Inbox reads, renders through one `ActionCard`, and binds keys through one hotkey registry.

**Tech Stack:** Python 3.13, FastAPI/pydantic, SQLite (`uv`), React 19, react-router 8, TanStack Query 5, Vite 8, Vitest 5, Playwright 1.63, pnpm; new: `sonner` (Phase 2), `cmdk` (Phase 5), both pinned exact.

**Spec:** [`specs/2026-10-08-switchboard-repolish-design.md`](../specs/2026-10-08-switchboard-repolish-design.md), Part III (§§12–17) and rulings R5–R17, on top of Part I (Foundations) and Part II (Phases 0–1). Research input: [`research/reports/2026-10-08-switchboard-repolish.md`](../research/reports/2026-10-08-switchboard-repolish.md).

**Base:** the PR #49 branch `switchboard-repolish-spec` after the p01 plan ([`2026-10-08-switchboard-repolish-p01.md`](2026-10-08-switchboard-repolish-p01.md), Tasks 1–13) has merged the tasks each task below names. Paths: `web/` = `switchboard/web-ui/src/`, `sb/` = `switchboard/src/switchboard/`, `e2e/` = `switchboard/tests/e2e/`. If a later merge moves a name, the code wins; keep the intent.

## Global Constraints

From Part I and the p01 plan, verbatim:

- Dark only: no `prefers-color-scheme` rule anywhere in `web/` after Task 1; `:root { color-scheme: dark }`.
- Every colour literal in `web/styles.css` and `web/chat-agents.css` lives inside the token fence at the top of `styles.css`.
- Text contrast ≥ 4.5:1 (body), ≥ 3:1 (≥ 24px or ≥ 18.66px bold); every `--on-*` on its fill ≥ 4.5:1.
- Every interactive element's hit area ≥ 44×44 CSS px (`--tap: 44px`); inputs and textareas `font-size: 16px` or more.
- Tab bar below 1024px, rail at 1024px and up (`(min-width: 1024px)`).
- Status words come only from `web/lib/status.ts` / `sb/status.py`; labels exactly: "Up next", "Starting…", "Working", "Waiting", "Needs you", "Stuck", "Ready to review", "Done", "Quiet for {n} min".
- `short_title` ≤ 28 characters, deterministic, no LLM.
- Step text ≤ 120 characters, one line, no C0/C1 controls or bidi marks, paths reduced to basenames; `step_for` never raises.
- Primary text never shows run ids, event kinds, account ids or absolute paths.
- New dependencies pinned to exact versions (no `^`/`~`), like the existing `package.json`.
- Tests: E2E first (`AGENTS.md`); Vitest only written before the code it tests; artifacts compared unless `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
- Shared-file edits fenced `// repolish Task <n>` … `// end repolish Task <n>` (`#` in Python, `/* */` in CSS).
- Checks per task: the task's own tests, `uv run ruff check .`, `pnpm typecheck`; the controller runs `uv run pytest -q`, `pnpm check` and every `pnpm e2e:*` once per wave.

New for Phases 2–5:

- No Web Push (R5): attention is the Inbox badge and the document title count only.
- Inbox snooze, clear and restore are `events` rows on subject type `inbox` (R6); no new table.
- At most three choices on any `ActionCard`; more go behind "More…".
- Crew notes come only from step text, cut to 60 characters (R9).
- Nothing in the ⌘K palette stops, pauses or grants (R14).
- Every swipe action also exists as a visible menu item and, on desktop, a key (R17).
- Toasts (`sonner`) confirm and offer Undo; they never carry an error that needs action.
- Migrations take the next free number at build time (12 at `309364c`) and follow `sb/core/migrations.py`'s `(version, (statements…))` shape.

## Review Focus

1. **An inbox key from the URL that is not a real item** (`/api/inbox/items/../snooze`, `question:q_x'--`, a key for an answered question): 422 for a malformed key, 404 for an unknown one, never an event written for it. Pinned in Task 14 (`bad keys` rows in `rp_inbox.e2e.json`).
2. **A snooze time in the past, or far in the future** (`until` before now, a year ahead): past is 422; more than 7 days ahead is clamped to 7 days. Pinned in Task 14.
3. **Two tabs acting on the same item** (cleared in one tab, swiped in the other): the second action gets 404 or a no-op 200 and the row disappears on refetch, never a duplicate event. Pinned in Task 14 (`double clear` row) and Task 15 (Vitest: a 404 on snooze removes the row and shows no toast).
4. **A notice or a crew note carrying agent or account text with markup** (`<img onerror>` in a health detail, an agent message): rendered as text, no element created. Pinned in Task 18 (canary in the notice) and Task 26 (`canaryElements` on the chat page).
5. **A preset applied while a grant proposal is pending, or on a yolo repo**: the preset never answers the proposal (it only creates and revokes stored grants), and a yolo repo's picker is disabled. Pinned in Task 23 (Vitest with a pending proposal and a yolo repo fixture).

---

## File map

| File | Status | Responsibility |
|---|---|---|
| `sb/status.py` | modify | `role_name()` |
| `sb/inbox.py` | create | `InboxItem`, `inbox_items()`, snooze/clear state |
| `sb/web/inbox_api.py` | create | `/api/inbox/items` routes |
| `sb/web/models.py` | modify | `InboxItemOut`, `InboxItemsOut`, `OverviewOut.needs_you`, `MessageOut.kind`, `TaskOut.origin` |
| `sb/core/migrations.py` | modify | `messages.kind` |
| `sb/core/models.py`, `sb/core/service.py` | modify | `Message.kind`, `record_message(kind=)`, `create_task(origin=)`, `task_origins()` |
| `sb/app.py`, `sb/channels/telegram.py` | modify | `send_notice`, `send_to_user(kind=)` |
| `sb/orchestrator/prompt.py`, `sb/orchestrator/tools.py` | modify | TL;DR rule; `origin="orchestrator"` |
| `web/pages/Inbox.tsx` | create | the one Inbox |
| `web/lib/useSwipe.ts` | create | swipe gesture hook |
| `web/pages/Agents.tsx` | modify | queue menu, drag handle, Done today |
| `web/components/CrewRow.tsx` | create | crew row / crew panel |
| `web/components/ActionCard.tsx` | create | the one card frame |
| `web/components/NoticePill.tsx` | create | notice rows |
| `web/components/WorkingIndicator.tsx` | create | typing → working → worked for |
| `web/pages/Chat.tsx`, `web/pages/ChatPage.tsx` | modify | crew, notices, delivery and draft cards, indicator |
| `web/pages/settings/*.tsx` | create | six Settings pages + layout |
| `web/lib/presets.ts` | create | preset ↔ grants mapping |
| `web/lib/hotkeys.ts` | modify | registry |
| `web/components/CommandPalette.tsx`, `web/components/KeyboardMap.tsx` | create | ⌘K, "?" |
| `web/lib/templates.ts` | create | three templates |
| `e2e/test_rp_inbox.py`, `e2e/test_rp_notices.py`, `e2e/test_rp_origin.py` | create | Python E2E |
| `e2e/rp_server.py`, `web-ui/e2e/rp.spec.ts` | modify | phases 2–5 browser flow |

## Waves

| Wave | Tasks (parallel) | Depends on (p01 tasks / this plan) |
|---|---|---|
| A | 14 inbox server · 18 notices · 21 Settings layout | p01 2, 3, 8 (14); p01 8 (18); p01 4, 5 (21) |
| B | 15 Inbox page · 16 Agents queue · 17 crew row · 19 action cards · 22 Settings cards · 23 presets | 14, p01 4 (15); p01 5 (16); p01 2, 8 (17); p01 2 (19); 21 (22, 23) |
| C | 20 working indicator · 24 origin, draft cards, templates · 25 palette and keyboard map | 19 (20); 19, p01 6 (24); 15, 21 (25) |
| D | 26 browser flow | all |
| E | 27 docs | all |

Wave A may start as soon as its p01 dependencies merge; it does not wait for p01 Task 12 or 13.

---

# Phase 2

### Task 14: Inbox items on the server

**Files:**
- Modify: `sb/status.py` (append `role_name`)
- Create: `sb/inbox.py`, `sb/web/inbox_api.py`
- Modify: `sb/web/models.py` (`InboxItemOut`, `InboxItemsOut`, `OverviewOut.needs_you`), `sb/web/api.py` (`overview()` fills `needs_you`; mount the router), `sb/web/serve.py` or wherever routers are included (check `rtk proxy grep -n "include_router" src/switchboard/web/*.py src/switchboard/app.py`)
- Create: `e2e/test_rp_inbox.py`, artifact `e2e/artifacts/rp_inbox.e2e.json`
- Regenerate: `web-ui/openapi.json`, `web-ui/src/api/schema.d.ts`

**Interfaces:**
- Consumes: `status_label`, `STATUSES` (p01 Task 2); `short_title` (p01 Task 3); `RPWorld` (p01 Task 8); `Core.all_pending_questions()`, `Core.list_runs()`, `Core.events_for()`, `workflow_api.delivered(core)`, `stack_api.inbox_items(core)`.
- Produces: `role_name(role: str | None) -> str`; `InboxItem` (fields in Step 3); `inbox_items(core, *, now: datetime, cleared: bool = False) -> list[InboxItem]`; `needs_you_count(core, *, now) -> int`; `snooze(core, key, until, *, now)`, `clear(core, key, *, now)`, `restore(core, key)`; `KEY_RE`; errors `InboxKeyError` (422), `InboxNotFound` (404), `InboxNotClearable` (409); routes `GET /api/inbox/items?cleared=`, `POST /api/inbox/items/{key}/snooze {until}`, `POST /api/inbox/items/{key}/clear`, `POST /api/inbox/items/{key}/restore`; `OverviewOut.needs_you: int`.

Failure modes, written first:
1. a pending permission question appears both as `approval` and `question`;
2. a failed run with a failure question appears twice (`stuck` from the run and from the question);
3. a snooze survives new activity, or ends early;
4. clearing an unanswered question hides it;
5. a malformed or unknown key writes an event;
6. `until` in the past accepted, or a year ahead kept;
7. one broken row (a question whose run was deleted) breaks the whole list;
8. titles carry a question body, a command or a path.

- [ ] **Step 1: Write the E2E test**

`e2e/test_rp_inbox.py`:

```python
"""repolish Task 14: the one Inbox on the server (spec §12.2, R6, R7).

Ways it can fail, written before the test:
1. a permission question listed as both approval and question;
2. a failed run listed twice (from the run and from its failure question);
3. a snooze that survives new activity or ends early;
4. an unanswered question that can be cleared;
5. a malformed or unknown key that writes an event;
6. a snooze in the past accepted, or one a year ahead kept;
7. one broken row breaking the list;
8. a title that carries a question body, a command or a path.
"""

import json
import os
from datetime import timedelta

from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.rp_harness import RPWorld

SECRETISH = "rm -rf /Users/me/project"


def _items(w: RPWorld, cleared: bool = False) -> list[dict]:
    flag = "true" if cleared else "false"
    return w.api("GET", f"/api/inbox/items?cleared={flag}")["items"]


def _row(i: dict) -> list:
    return [i["section"], i["kind"], i["title"], i["detail"], i["primary"], i["href"].split("/")[1]]


def test_rp_inbox(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    steps: dict = {}
    try:
        run = w.scripted_build()  # ends with a rejected rate limit (Heads up: paused)
        w.agents.ask(run, "permission", {"tool": "Bash", "input": {"command": SECRETISH}})
        w.agents.ask(run, "choice", {"question": f"Delete {SECRETISH}?", "options": ["yes", "no"]})
        w.fail_other_run()  # a second run that fails with no failure question
        w.deliver_one()  # a delivered workflow with a PR receipt
        items = _items(w)
        steps["initial"] = [_row(i) for i in items]
        steps["needs_you"] = w.api("GET", "/api/overview")["needs_you"]
        assert all(SECRETISH not in json.dumps(i) for i in items)
        keys = {i["kind"]: i["key"] for i in items}

        # snooze a question: hidden; new activity on its run brings it back
        until = (w.clock.now() + timedelta(hours=1)).isoformat()
        r = w.client.post(f"/api/inbox/items/{keys['question']}/snooze", json={"until": until})
        steps["snooze"] = r.status_code
        steps["after_snooze"] = [i["kind"] for i in _items(w)]
        w.clock.advance(minutes=1)
        w.agents.say(run, "Still waiting on you.")
        steps["after_activity"] = [i["kind"] for i in _items(w)]

        # snooze the delivery, let it expire on the scripted clock
        w.client.post(f"/api/inbox/items/{keys['delivery']}/snooze", json={"until": until})
        w.clock.advance(minutes=61)
        steps["after_expiry"] = [i["kind"] for i in _items(w)]

        # clear: allowed for a delivery, refused for a question; restore
        steps["clear_delivery"] = w.client.post(f"/api/inbox/items/{keys['delivery']}/clear").status_code
        steps["clear_again"] = w.client.post(f"/api/inbox/items/{keys['delivery']}/clear").status_code
        steps["clear_question"] = w.client.post(f"/api/inbox/items/{keys['question']}/clear").status_code
        steps["cleared_list"] = [i["kind"] for i in _items(w, cleared=True)]
        steps["restore"] = w.client.post(f"/api/inbox/items/{keys['delivery']}/restore").status_code
        steps["after_restore"] = [i["kind"] for i in _items(w)]

        # bad keys and times
        before = len(w.events_of_kind("inbox."))
        steps["bad_keys"] = [
            w.client.post("/api/inbox/items/question:q_x'--/clear").status_code,
            w.client.post("/api/inbox/items/question:q_doesnotexist/clear").status_code,
            w.client.post(
                f"/api/inbox/items/{keys['question']}/snooze",
                json={"until": (w.clock.now() - timedelta(minutes=1)).isoformat()},
            ).status_code,
        ]
        assert len(w.events_of_kind("inbox.")) == before, "a refused call wrote an event"
        far = (w.clock.now() + timedelta(days=365)).isoformat()
        w.client.post(f"/api/inbox/items/{keys['question']}/snooze", json={"until": far})
        steps["clamped_days"] = w.latest_snooze_days(keys["question"])
    finally:
        w.stop()
    rendered = json.dumps(w.aliases.apply(steps), indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_inbox.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
```

Add to `RPWorld` (fenced `# repolish Task 14` in `e2e/rp_harness.py`) the helpers the test names, built on what M4/M4R worlds already have (check names with `rtk proxy grep -n "def " tests/e2e/m4_harness.py tests/e2e/m4r_harness.py | head -120`):
- `agents.ask(run, kind, body)`: `ask_worker(w, run_id, kind, body)` from `m4_harness` (it returns the pending task);
- `fail_other_run()`: admit a second delivery (`admit_to_build`), then `self.call(fake.callbacks.failed, rid, "crash", "boom")` on its FakeRuntime with no failure question (if the engine raises a failure question for every failed build, use a manual task started through `POST /api/tasks` + start instead);
- `deliver_one()`: the M4 helpers that take a build through review to `delivered` (`to_build` → `commit_build` → `end_turn` → review approve; copy the sequence from `test_m4_delivery.py`);
- `events_of_kind(prefix)`: `self.call(lambda: [e for e in self.core.events_since(0) if e.kind.startswith(prefix)])` (use the real Core reader);
- `latest_snooze_days(key)`: days between the latest `inbox.snoozed` event's `at` and its `until`, rounded;
- `aliases.apply(obj)`: the world's id aliasing (m4_harness `Aliases`).

- [ ] **Step 2: Run to verify it fails**

Run: `cd switchboard && uv run pytest tests/e2e/test_rp_inbox.py -q`
Expected: FAIL (404 on `/api/inbox/items`).

- [ ] **Step 3: `role_name` and `sb/inbox.py`**

Append to `sb/status.py`:

```python
# repolish Task 14: the Python twin of web/lib/status.ts roleName.
_ROLES = {
    "build": "Builder",
    "plan": "Planner",
    "review": "Reviewer",
    "stack_review": "Stack reviewer",
}


def role_name(role: str | None) -> str:
    if not role:
        return "An agent"
    return _ROLES.get(role, role.replace("_", " ").capitalize())


# end repolish Task 14
```

`sb/inbox.py`:

```python
"""The one Inbox (repolish spec §12.2, R6, R7).

`inbox_items` is pure over Core reads plus `now`. Snooze, clear and restore
are events on subject type "inbox" whose subject id is the item key; no table.
Titles are plain sentences from fixed words, the role name and the task's
short title: never a question body, a command or a path."""

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from switchboard.core.models import short_title
from switchboard.core.service import Core
from switchboard.status import role_name

log = logging.getLogger(__name__)

KEY_RE = re.compile(r"^[a-z_]+:[A-Za-z0-9_]+$")
SNOOZE_MAX = timedelta(days=7)
UNCLEARABLE = frozenset({"approval", "question", "stuck"})
SECTIONS = ("needs_you", "ready", "heads_up")
KIND_ORDER = ("approval", "question", "stuck", "delivery", "stack_review", "finished", "paused")
_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})


class InboxKeyError(ValueError): ...


class InboxNotFound(LookupError): ...


class InboxNotClearable(ValueError): ...


@dataclass(frozen=True)
class InboxItem:
    key: str
    kind: str
    section: str
    title: str
    detail: str
    at: str
    role: str | None
    href: str
    primary: str | None
    run_id: str | None
    question_id: str | None
    task_id: str | None


def _approval_title(role: str | None, body: dict[str, Any]) -> str:
    tool = body.get("tool") if isinstance(body, dict) else None
    if tool == "Bash":
        what = "run a command"
    elif tool in _EDIT_TOOLS:
        what = "edit files"
    else:
        what = "use a tool"
    return f"{role_name(role)} wants to {what}"


def _all(core: Core, now: datetime) -> list[InboxItem]:
    runs = {r.id: r for r in core.list_runs()}
    titles = {t.id: t.title for t in core.list_tasks()}
    items: list[InboxItem] = []
    explained: set[str] = set()

    def detail_of(task_id: str | None) -> str:
        return short_title(titles.get(task_id or "", "")) if task_id else ""

    for q in core.all_pending_questions():
        try:
            run = runs.get(q.run_id) if q.run_id else None
            task_id = run.task_id if run else getattr(q, "task_id", None)
            role = run.role if run else None
            base = dict(
                at=q.created_at, role=role, run_id=q.run_id, question_id=q.id,
                task_id=task_id, href=f"/questions/{q.id}", detail=detail_of(task_id),
            )  # fmt: skip
            if q.kind == "failure":
                if q.run_id:
                    explained.add(q.run_id)
                items.append(InboxItem(key=f"stuck:{q.id}", kind="stuck", section="needs_you",
                                       title=f"{role_name(role)} stopped after an error",
                                       primary="Decide", **base))  # fmt: skip
            elif q.kind == "permission":
                items.append(InboxItem(key=f"approval:{q.id}", kind="approval", section="needs_you",
                                       title=_approval_title(role, q.body), primary="Answer", **base))  # fmt: skip
            else:
                items.append(InboxItem(key=f"question:{q.id}", kind="question", section="needs_you",
                                       title=f"{role_name(role)} has a question", primary="Answer", **base))  # fmt: skip
        except Exception:
            log.exception("inbox: question %s skipped", getattr(q, "id", "?"))

    pending_runs = {q.run_id for q in core.pending_questions()}
    for r in runs.values():
        try:
            common = dict(at=r.last_activity_at or r.created_at, role=r.role, run_id=r.id,
                          question_id=None, task_id=r.task_id, href=f"/runs/{r.id}",
                          detail=detail_of(r.task_id))  # fmt: skip
            if r.status == "failed" and r.id not in explained:
                items.append(InboxItem(key=f"stuck:{r.id}", kind="stuck", section="needs_you",
                                       title=f"{role_name(r.role)} stopped after an error",
                                       primary=None, **common))  # fmt: skip
            elif r.status == "idle" and r.id not in pending_runs:
                items.append(InboxItem(key=f"finished:{r.id}", kind="finished", section="ready",
                                       title=f"{role_name(r.role)} finished its turn",
                                       primary="Review", **common))  # fmt: skip
            elif r.status in ("starting", "running"):
                limit = _rejected_until(core, r.id, now)
                if limit is not None:
                    items.append(InboxItem(key=f"paused:{r.id}", kind="paused", section="heads_up",
                                           title=f"{role_name(r.role)} is paused until its usage limit resets",
                                           primary=None, **common))  # fmt: skip
        except Exception:
            log.exception("inbox: run %s skipped", r.id)

    for d in _delivered(core):
        items.append(InboxItem(key=f"delivery:{d.task_id}", kind="delivery", section="ready",
                               title=f"PR ready: {short_title(d.title)}", detail="",
                               at=d.delivered_at or "", role=None, href=f"/tasks/{d.task_id}",
                               primary="Review", run_id=None, question_id=None, task_id=d.task_id))  # fmt: skip
    for s in _stack_reviews(core):
        items.append(InboxItem(key=f"stack_review:{s.id}", kind="stack_review", section="ready",
                               title="Stack review finished", detail=short_title(getattr(s, "title", "") or ""),
                               at=s.completed_at or "", role="stack_review", href=f"/stack-reviews/{s.id}",
                               primary="Review", run_id=None, question_id=None, task_id=None))  # fmt: skip
    return items


def _rejected_until(core: Core, run_id: str, now: datetime) -> int | None:
    """The `resets_at` of the run's latest rate-limit event when it is a
    rejection still in the future, else None."""
    latest = None
    for e in core.events_for("run", run_id):
        if e["kind"] == "run.runtime.rate_limit":
            latest = e
    if latest is None:
        return None
    data = latest.get("data") or {}
    at = data.get("resets_at")
    if data.get("status") != "rejected" or not isinstance(at, int) or isinstance(at, bool):
        return None
    return at if at > now.timestamp() else None


def _delivered(core: Core) -> list[Any]:
    from switchboard.web.workflow_api import delivered

    return delivered(core)


def _stack_reviews(core: Core) -> list[Any]:
    from switchboard.web.stack_api import inbox_items as stack_items

    return stack_items(core)


def _state(core: Core) -> dict[str, dict[str, Any]]:
    """Per key: the latest inbox.* event (kind, at, until)."""
    out: dict[str, dict[str, Any]] = {}
    rows = core.conn.execute(
        "SELECT subject_id, kind, at, data_json FROM events WHERE subject_type = 'inbox' ORDER BY id"
    ).fetchall()
    import json

    for row in rows:
        data = json.loads(row["data_json"] or "{}")
        out[row["subject_id"]] = {"kind": row["kind"], "at": row["at"], "until": data.get("until")}
    return out


def _visible(item: InboxItem, st: dict[str, Any] | None, now: datetime, cleared: bool) -> bool:
    if st is None or st["kind"] == "inbox.restored":
        return not cleared
    if st["kind"] == "inbox.cleared":
        return cleared
    # snoozed: ends at `until` or at newer activity
    until = datetime.fromisoformat(st["until"])
    in_force = until > now and item.at <= st["at"]
    return (not in_force) and not cleared


def inbox_items(core: Core, *, now: datetime, cleared: bool = False) -> list[InboxItem]:
    st = _state(core)
    items = [i for i in _all(core, now) if _visible(i, st.get(i.key), now, cleared)]
    items.sort(key=lambda i: i.at, reverse=True)
    items.sort(key=lambda i: (SECTIONS.index(i.section), KIND_ORDER.index(i.kind)))
    return items


def needs_you_count(core: Core, *, now: datetime) -> int:
    return sum(1 for i in inbox_items(core, now=now) if i.section == "needs_you")


def _find(core: Core, key: str, now: datetime) -> InboxItem:
    if not KEY_RE.match(key):
        raise InboxKeyError(key)
    for i in _all(core, now):
        if i.key == key:
            return i
    raise InboxNotFound(key)


def snooze(core: Core, key: str, until: datetime, *, now: datetime) -> datetime:
    _find(core, key, now)
    if until <= now:
        raise InboxKeyError("until is in the past")
    until = min(until, now + SNOOZE_MAX)
    with core.tx():
        core._event("inbox", key, "inbox.snoozed", until=until.isoformat())
    return until


def clear(core: Core, key: str, *, now: datetime) -> None:
    item = _find(core, key, now)
    if item.kind in UNCLEARABLE:
        raise InboxNotClearable(key)
    if (_state(core).get(key) or {}).get("kind") == "inbox.cleared":
        return  # already cleared: a no-op, no second event
    with core.tx():
        core._event("inbox", key, "inbox.cleared")


def restore(core: Core, key: str, *, now: datetime) -> None:
    _find(core, key, now)
    if (_state(core).get(key) or {}).get("kind") in (None, "inbox.restored"):
        return
    with core.tx():
        core._event("inbox", key, "inbox.restored")
```

Notes for the implementer: the timestamps Core writes (`self.now()`) and question `created_at` must compare as the same ISO format; check `Core.now()` and convert with `datetime.fromisoformat` if needed. Check the real field names on `DeliveredOut` (`task_id`, `title`, `delivered_at`) and on the stack inbox item (`StackReviewItemOut`: use its real id, title and completion time). `core._event` is the private writer the service uses; if a public `record_event` exists (`sb/core/runs.py:1328` calls `self.core.record_event`), use that instead. Keep the `# fmt: skip` long constructor lines only if ruff's formatter is enforced; otherwise wrap them normally.

- [ ] **Step 4: Routes and models**

`sb/web/models.py` (fenced):

```python
class InboxItemOut(BaseModel):
    key: str
    kind: str
    section: Literal["needs_you", "ready", "heads_up"]
    title: str
    detail: str
    at: str
    role: str | None
    href: str
    primary: str | None
    run_id: str | None
    question_id: str | None
    task_id: str | None


class InboxItemsOut(BaseModel):
    items: list[InboxItemOut]
    needs_you: int


class SnoozeIn(BaseModel):
    until: datetime
```

`OverviewOut` gains `needs_you: int = 0`, filled in `overview()` with `needs_you_count(core, now=core.clock())`.

`sb/web/inbox_api.py`:

```python
"""repolish Task 14: /api/inbox/items (spec §12.2)."""

from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Query

from switchboard import inbox
from switchboard.core.service import Core
from switchboard.web.models import InboxItemOut, InboxItemsOut, SnoozeIn


def inbox_router(core: Core) -> APIRouter:
    router = APIRouter()

    def guarded(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except inbox.InboxKeyError as exc:
            raise HTTPException(422, str(exc)) from exc
        except inbox.InboxNotFound as exc:
            raise HTTPException(404, "That item is gone.") from exc
        except inbox.InboxNotClearable as exc:
            raise HTTPException(409, "Answer it first.") from exc

    @router.get("/inbox/items")
    async def items(cleared: bool = Query(default=False)) -> InboxItemsOut:
        now = core.clock()
        found = inbox.inbox_items(core, now=now, cleared=cleared)
        return InboxItemsOut(
            items=[InboxItemOut(**asdict(i)) for i in found],
            needs_you=inbox.needs_you_count(core, now=now),
        )

    @router.post("/inbox/items/{key}/snooze")
    async def snooze(key: str, body: SnoozeIn) -> dict:
        until = guarded(inbox.snooze, core, key, body.until, now=core.clock())
        return {"until": until.isoformat()}

    @router.post("/inbox/items/{key}/clear")
    async def clear(key: str) -> dict:
        guarded(inbox.clear, core, key, now=core.clock())
        return {"ok": True}

    @router.post("/inbox/items/{key}/restore")
    async def restore(key: str) -> dict:
        guarded(inbox.restore, core, key, now=core.clock())
        return {"ok": True}

    return router
```

Mount it where the other routers are mounted, behind the same login and same-origin dependencies as `api_router`'s POST routes (check how `grants_api` is mounted and copy that exactly). Make `SnoozeIn.until` timezone-aware: a naive datetime is 422.

- [ ] **Step 5: Write the artifact, read it, rerun**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_rp_inbox.py -q && uv run pytest tests/e2e/test_rp_inbox.py -q`
Read `rp_inbox.e2e.json`: `initial` in the order approval, question, stuck, delivery, (finished if any), paused; `after_snooze` without `question`; `after_activity` with it again; `after_expiry` with `delivery`; `clear_delivery` 200, `clear_again` 200 (no-op), `clear_question` 409; `cleared_list` = `["delivery"]`; `restore` 200; `bad_keys` = `[422, 404, 422]`; `clamped_days` = 7.

- [ ] **Step 6: Regenerate the client types, run, commit**

Run: regenerate `openapi.json` and `schema.d.ts` (`uv run switchboard openapi --out web-ui/openapi.json && pnpm --dir web-ui gen:api`), then `uv run pytest tests/e2e/test_rp_inbox.py tests/test_openapi.py -q && uv run ruff check .`

```bash
git add src/switchboard tests/e2e web-ui/openapi.json web-ui/src/api/schema.d.ts
git commit -m "feat(switchboard): one inbox of items on the server, with snooze, clear and restore (repolish Task 14)"
```

---

### Task 15: The Inbox page

**Files:**
- Modify: `web-ui/package.json`, `pnpm-lock.yaml` (`sonner`, exact version at least two weeks old)
- Create: `web/pages/Inbox.tsx`, `web/pages/Inbox.test.tsx`, `web/lib/useSwipe.ts`, `web/lib/useSwipe.test.ts`
- Modify: `web/App.tsx` (`/inbox` → `Inbox`), `web/components/AppShell.tsx` (badge from `overview.needs_you`, `<Toaster />`, document title), `web/api/queries.ts` (`useInboxItems`, `useInboxAction`)
- Remove when unused: `web/components/Inbox.tsx` (check `rtk proxy grep -rn "components/Inbox" web-ui/src`)

**Interfaces:**
- Consumes: `/api/inbox/items` (Task 14); `StatusRing`, `Status` (p01 Task 2); `roleName` (p01 Task 5); `useIsDesktop`, `AppShell` (p01 Task 4); `useHotkeys` (`web/lib/hotkeys.ts`).
- Produces: `useInboxItems(cleared?: boolean)`; `useInboxAction(): { snooze(key, until), clear(key), restore(key) }`; `useSwipe(ref, {onLeft, onRight, threshold?: number}): {dx: number}`; `export function Inbox()`; `ringOfKind(kind: string): Status` (exported for Task 19).

Failure modes, written first:
1. a vertical scroll that starts with a little horizontal drift snoozes a row;
2. after a clear, the selection jumps to whatever slid into the index (selection must be by key);
3. a 404 on snooze (the item went away in another tab) shows an error toast;
4. Undo after the toast timed out does nothing visible;
5. the badge and the document title disagree with the list.

- [ ] **Step 1: Add sonner**

Run: `cd switchboard/web-ui && pnpm view sonner time --json | tail -20` to pick the newest version published at least 14 days ago, then `pnpm add -E sonner@<that version>`.

- [ ] **Step 2: Failing tests for `useSwipe`**

```ts
import { renderHook, act } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useSwipe } from "./useSwipe";

function el() {
  const node = document.createElement("div");
  document.body.append(node);
  return { current: node };
}
const pointer = (node: HTMLElement, type: string, x: number, y: number) =>
  node.dispatchEvent(new PointerEvent(type, { clientX: x, clientY: y, bubbles: true, pointerId: 1 }));

describe("useSwipe (repolish Task 15)", () => {
  it("fires onLeft past 80px", () => {
    const ref = el(); const onLeft = vi.fn();
    renderHook(() => useSwipe(ref, { onLeft }));
    act(() => { pointer(ref.current, "pointerdown", 200, 10); pointer(ref.current, "pointermove", 100, 12); pointer(ref.current, "pointerup", 100, 12); });
    expect(onLeft).toHaveBeenCalledOnce();
  });
  it("vertical first: never fires", () => {
    const ref = el(); const onLeft = vi.fn();
    renderHook(() => useSwipe(ref, { onLeft }));
    act(() => { pointer(ref.current, "pointerdown", 200, 10); pointer(ref.current, "pointermove", 195, 40); pointer(ref.current, "pointermove", 90, 45); pointer(ref.current, "pointerup", 90, 45); });
    expect(onLeft).not.toHaveBeenCalled();
  });
  it("short swipe snaps back", () => {
    const ref = el(); const onRight = vi.fn();
    const { result } = renderHook(() => useSwipe(ref, { onRight }));
    act(() => { pointer(ref.current, "pointerdown", 100, 10); pointer(ref.current, "pointermove", 150, 10); pointer(ref.current, "pointerup", 150, 10); });
    expect(onRight).not.toHaveBeenCalled();
    expect(result.current.dx).toBe(0);
  });
});
```

Run: `pnpm vitest run src/lib/useSwipe.test.ts` → FAIL.

- [ ] **Step 3: `useSwipe`**

```ts
import { type RefObject, useEffect, useState } from "react";

// repolish Task 15: horizontal swipe on one row (R17: every swipe also has a button).
export function useSwipe(
  ref: RefObject<HTMLElement | null>,
  { onLeft, onRight, threshold = 80 }: { onLeft?: () => void; onRight?: () => void; threshold?: number },
): { dx: number } {
  const [dx, setDx] = useState(0);
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    let start: { x: number; y: number } | null = null;
    let mode: "undecided" | "horizontal" | "vertical" = "undecided";
    let last = 0;
    const down = (e: PointerEvent) => { start = { x: e.clientX, y: e.clientY }; mode = "undecided"; last = 0; };
    const move = (e: PointerEvent) => {
      if (!start) return;
      const mx = e.clientX - start.x, my = e.clientY - start.y;
      if (mode === "undecided") {
        if (Math.abs(my) > 10 && Math.abs(my) >= Math.abs(mx)) mode = "vertical";
        else if (Math.abs(mx) > 10) mode = "horizontal";
      }
      if (mode === "horizontal") { last = mx; setDx(mx); }
    };
    const up = () => {
      if (mode === "horizontal") {
        if (last <= -threshold) onLeft?.();
        else if (last >= threshold) onRight?.();
      }
      start = null; mode = "undecided"; last = 0; setDx(0);
    };
    node.addEventListener("pointerdown", down);
    node.addEventListener("pointermove", move);
    node.addEventListener("pointerup", up);
    node.addEventListener("pointercancel", up);
    return () => {
      node.removeEventListener("pointerdown", down);
      node.removeEventListener("pointermove", move);
      node.removeEventListener("pointerup", up);
      node.removeEventListener("pointercancel", up);
    };
  }, [ref, onLeft, onRight, threshold]);
  return { dx };
}
```

Row CSS: `touch-action: pan-y` on the row, `transform: translateX(var(--dx))` while swiping.

- [ ] **Step 4: Failing tests for the page**

`web/pages/Inbox.test.tsx` (mock the API with the existing fixtures style in `web/test/fixtures.ts`; add an `inboxItems` fixture builder):

```tsx
it("sections in order with titles and the primary button (repolish Task 15)", async () => {
  renderApp(<App />, { route: "/inbox", inboxItems: [
    item({ key: "approval:q_1", kind: "approval", section: "needs_you", title: "Builder wants to run a command", primary: "Answer", href: "/questions/q_1" }),
    item({ key: "delivery:t_1", kind: "delivery", section: "ready", title: "PR ready: Fix docs drift", primary: "Review", href: "/tasks/t_1" }),
    item({ key: "paused:r_1", kind: "paused", section: "heads_up", title: "Builder is paused until its usage limit resets", primary: null, href: "/runs/r_1" }),
  ] });
  const regions = await screen.findAllByRole("region");
  expect(regions.map((r) => r.getAttribute("aria-label"))).toEqual(["Needs you", "Ready to review", "Heads up"]);
  expect(screen.getByRole("link", { name: "Answer" })).toHaveAttribute("href", "/questions/q_1");
});
it("H snoozes the selected item by key and offers Undo", async () => { /* J selects first, H calls snooze(key, now+1h), toast "Snoozed until …" with Undo calling restore(key) */ });
it("E on a question does nothing and says why inline", async () => { /* no clear call; row shows "Answer it first." */ });
it("a 404 on snooze removes the row silently", async () => { /* mock 404; no toast; refetch drops the row */ });
it("zero state", async () => {
  renderApp(<App />, { route: "/inbox", inboxItems: [], overview: { runs: [runFixture({ status: "running" })] } });
  expect(await screen.findByText("You're all caught up.")).toBeInTheDocument();
  expect(screen.getByText("1 agent is working. They'll show up here if they need you.")).toBeInTheDocument();
});
```

Fill the three commented tests with real assertions in the style of the first (user-event keyboard, `vi.fn()` mocks on the API layer the repo's other tests use). Run → FAIL.

- [ ] **Step 5: Implement the page**

`web/pages/Inbox.tsx`:
- `useInboxItems()` → group by `section` into `<section aria-label=…>` in the fixed order, hide empty sections.
- `InboxRow`: `<li data-key={item.key}>` with `StatusRing status={ringOfKind(item.kind)} showLabel={false}`, the role initial in the avatar (`roleName(item.role)[0]`), `<strong>{item.title}</strong>`, `<span className="muted">{item.detail} · {relativeTime(item.at)}</span>`, `primary` as `<Link to={item.href}>`, and a ⋯ `<details>` menu: Open, Snooze 1 hour, Snooze until this evening (20:00 local; tomorrow 20:00 if already past), Snooze until tomorrow (08:00 local), Clear (only for `delivery`, `stack_review`, `finished`, `paused`).
- `useSwipe(rowRef, { onRight: () => navigate(item.href), onLeft: () => setMenuOpen(true) })`.
- Selection by key; `useHotkeys({ j, k, Enter, e, h, u })` registered only on desktop (`useIsDesktop`); E on an unclearable item shows `"Answer it first."` in the row (`role="status"`).
- Toasts: `toast("Snoozed until 8:00 PM", { action: { label: "Undo", onClick: () => restore(key) } })`; `toast("Cleared", { action: … })`. On a 404: `invalidate` only. On another error: an inline `role="alert"` in the row.
- Zero state per §12.3, the working count from `overview.runs` with status `starting`/`running` ("1 agent is working…" / "{n} agents are working…").
- `ringOfKind`: approval/question → `needs_you`; stuck → `stuck`; delivery/stack_review/finished → `ready`; paused → `quiet`; else `waiting`.

`AppShell`: badge = `overview.needs_you`; `useEffect(() => { document.title = n > 0 ? \`(${n}) Switchboard\` : "Switchboard"; }, [n])`; mount `<Toaster position={desktop ? "bottom-right" : "top-center"} theme="dark" />` once.

`App.tsx`: `/inbox` → `<Inbox />`. Remove `web/components/Inbox.tsx` and its test if nothing else imports it.

- [ ] **Step 6: Run and commit**

Run: `pnpm vitest run src/pages/Inbox.test.tsx src/lib/useSwipe.test.ts src/components/AppShell.test.tsx && pnpm check`

```bash
git add web-ui
git commit -m "feat(switchboard): one Inbox page with swipe, keys, snooze, clear and undo (repolish Task 15)"
```

---

### Task 16: Agents › Up next and Done today

**Files:**
- Modify: `web/pages/Agents.tsx`, `web/pages/Agents.test.tsx`
- Modify: `web/components/QueueList.tsx` (handle + menu; keep its existing reorder calls)

**Interfaces:**
- Consumes: `POST /api/queue/reorder` and `POST /api/tasks/{id}/queue` (existing, see `web/api/queries.ts`), `useInbox()` `runs` for Done today, `useIsDesktop`.
- Produces: `moveTo(order: string[], id: string, where: "top" | "bottom"): string[]` exported from `QueueList.tsx`.

Failure modes, written first:
1. a long-press on the handle also opens the row link;
2. "Move to top" on the first row sends a reorder anyway (no-op must not call the API);
3. "Start now" on a task whose runtime is locked shows nothing (the 409 text must show inline);
4. ⌥↑ while typing in the search box moves a task;
5. Done today includes runs from yesterday after midnight local time.

- [ ] **Step 1: Failing tests** in `Agents.test.tsx`:
  - `moveTo(["a","b","c"], "c", "top")` → `["c","a","b"]`; `moveTo(["a","b"], "a", "top")` returns the same array reference (no-op).
  - The ⋯ menu of the second queued row has "Move to top", "Move to bottom", "Start now"; choosing "Move to top" calls the reorder mutation with the new order; on the first row "Move to top" is disabled.
  - "Start now" with a mocked 409 `{detail: "runtime locked"}` shows "runtime locked" in the row (`role="alert"`).
  - Desktop: select row 2 (click), press Alt+ArrowUp → reorder called; with focus in the search input → not called.
  - Done today: two runs `done` at local 00:10 today and 23:50 yesterday (fixtures built from `new Date()`), only the first listed; the section is a collapsed `<details>` summary "Done today (1)".
  Run → FAIL.

- [ ] **Step 2: Implement**
  - `QueueList`: each row gets a 44×44 `<button className="drag-handle" aria-label="Reorder {short title}">⋮⋮</button>`; long-press 300 ms on it starts a pointer drag (rows shift with `transform`; on drop, call reorder once with the new order; `preventDefault` on the click that ends a drag). A ⋯ `<details>` menu per row with the three items. Keep the existing up/down buttons on desktop only.
  - `moveTo` as above; reorder only when the order changed.
  - Alt+ArrowUp / Alt+ArrowDown through `useHotkeys`, ignored while `isTyping()`.
  - Done today: from `useInbox().data.runs` (status `done`/`stopped`, `last_activity_at` ≥ local midnight), newest first, rows like Working rows with `StatusRing status="done"`.

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/pages/Agents.test.tsx src/components/QueueList.test.tsx && pnpm check`

```bash
git add web-ui/src
git commit -m "feat(switchboard): queue reorder by handle and menu on phones, Done today on Agents (repolish Task 16)"
```

---

# Phase 3

### Task 17: The crew row and crew panel

**Files:**
- Create: `web/components/CrewRow.tsx`, `web/components/CrewRow.test.tsx`
- Modify: `web/pages/ChatPage.tsx` (render `CrewRow`; drop the drawer), `web/styles.css` (`/* repolish Task 17 */`)
- Remove when unused: `web/components/ChatAgents.tsx`, `AgentsPanel.tsx`, their tests and `web/chat-agents.css` (move any rule still needed into the fenced block); `sortAgents` in `web/lib/plainActivity.ts` if nothing else uses it.

**Interfaces:**
- Consumes: `useOverview()` (`runs` with `short_title`, `latest.step`, `pending_question_id`; `queue`), `statusOf`, `statusOfTask`, `StatusRing`, `roleName` (p01 2, 5), `useIsDesktop` (p01 4), `revealQuestion` (move it from `ChatAgents.tsx` into `CrewRow.tsx` and keep the export name).
- Produces: `crewOrder(items: CrewItem[]): CrewItem[]`; `noteOf(run): string` (≤ 60 chars); `type CrewItem = { id: string; href: string; name: string; role: string | null; status: Status; note: string; at: string }`; `<CrewRow />` (phone) and `<CrewPanel />` (desktop).

Failure modes, written first:
1. a note longer than 60 characters, or built from `event.data` instead of `step.text`;
2. a hidden step used as the note (it must take the latest non-hidden one; the overview's `latest` is already the newest message or tool, so a hidden `latest` gives "Working");
3. needs-you agents not first;
4. the row scrolls the whole page sideways at 390px;
5. the collapsed state throws in private mode.

- [ ] **Step 1: Failing tests**

```tsx
import { describe, expect, it } from "vitest";
import { crewOrder, noteOf } from "./CrewRow";

describe("crew (repolish Task 17)", () => {
  it("note is step text cut to 60", () => {
    const long = "Reading the documentation about the schema migration and its upgrade notes";
    expect(noteOf({ latest: { step: { kind: "tool", text: long } } } as never)).toBe(`${long.slice(0, 59).trimEnd()}…`);
    expect(noteOf({ latest: { step: { kind: "hidden", text: "" }, data: { text: "<b>x</b>" } } } as never)).toBe("Working");
    expect(noteOf({ latest: null } as never)).toBe("Working");
  });
  it("orders needs you, stuck, working, quiet, waiting, up next", () => {
    const mk = (id: string, status: string, at = "2026-10-08T10:00:00Z") => ({ id, status, at } as never);
    const out = crewOrder([mk("u", "up_next"), mk("w", "working"), mk("n", "needs_you"), mk("s", "stuck"), mk("q", "quiet"), mk("i", "waiting")]);
    expect(out.map((i: { id: string }) => i.id)).toEqual(["n", "s", "w", "q", "i", "u"]);
  });
});
```

plus a render test: at phone width `CrewRow` renders one `<a>` per run and per queued task with `aria-label` "{name}, {status label}", inside a container with `overflow-x: auto` (class `crew-row`); at desktop width `ChatPage` renders `CrewPanel` with a "Collapse" button that persists `localStorage["sb.crewCollapsed"]`, and still renders when `localStorage.setItem` throws. Run → FAIL.

- [ ] **Step 2: Implement**

```tsx
// repolish Task 17: the crew (spec §13.1, R9).
const ORDER: Status[] = ["needs_you", "stuck", "working", "starting", "quiet", "waiting", "up_next"];
const NOTE_MAX = 60;

export function noteOf(run: { latest?: { step?: { kind: string; text: string } | null } | null }): string {
  const step = run.latest?.step;
  if (!step || step.kind === "hidden" || !step.text) return "Working";
  return step.text.length <= NOTE_MAX ? step.text : `${step.text.slice(0, NOTE_MAX - 1).trimEnd()}…`;
}

export function crewOrder(items: CrewItem[]): CrewItem[] {
  return [...items].sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status) || b.at.localeCompare(a.at));
}
```

Items: runs → `{ id, href: /runs/id, name: run.short_title, role: run.role, status: statusOf(run), note: noteOf(run), at: run.last_activity_at }`; queued tasks → `{ …, href: /tasks/id, name: task.short_title, role: null, status: "up_next", note: "Up next", at: task.created_at }`.
`CrewRow`: `<nav aria-label="Crew" className="crew-row">` with 64px-wide items (avatar 44px with the ring around it, name and note below, both one line with ellipsis). `CrewPanel`: `<aside aria-label="Crew">` cards (avatar, name, `StatusRing` label, note), the collapse button, j/k movement copied from `ChatAgents`. `ChatPage`: phone → `CrewRow` above `<Chat />`; desktop → `<Chat />` then `CrewPanel` on the right (CSS grid `1fr 320px`, `1fr 72px` collapsed).
CSS: `.crew-row { display: flex; gap: var(--s3); overflow-x: auto; scroll-snap-type: x proximity; padding: var(--s2) var(--s4); }` with `max-width: 100vw` on its parent so the page never scrolls sideways.

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/components/CrewRow.test.tsx src/pages/ChatPage.test.tsx src/pages/Chat.test.tsx && pnpm check` (rename `ChatAgents.test.tsx` cases that still apply into `CrewRow.test.tsx` before deleting it).

```bash
git add web-ui/src
git commit -m "feat(switchboard): crew row on phones and crew panel on desktop, notes from steps (repolish Task 17)"
```

---

### Task 18: Notices as their own message kind

**Files:**
- Modify: `sb/core/migrations.py` (next free migration), `sb/core/models.py` (`Message.kind`), `sb/core/service.py` (`record_message`, `_record_message_tx` gain `kind`), `sb/web/models.py` (`MessageOut.kind`), `sb/web/api.py` (`_message()` passes `kind`), `sb/app.py` (`send_notice`), `sb/channels/telegram.py` (`send_to_user(kind=)`), `sb/orchestrator/agent.py` (`_warn` uses the notice path; check how `warn_user` reaches it in `app.py:350-356`)
- Create: `web/components/NoticePill.tsx`; modify `web/pages/Chat.tsx` / `web/lib/chatModel.ts` to render `kind == "notice"` rows as pills
- Create: `e2e/test_rp_notices.py`, artifact `e2e/artifacts/rp_notices.e2e.json`
- Regenerate the client types

**Interfaces:**
- Consumes: `RPWorld` (p01 8); the M4 world's Telegram on/off switch (check `m4_harness.World(telegram=…)` or the M2 world).
- Produces: `Core.record_message(direction, channel, text, *, question_id=None, kind=None)`; `Message.kind: str | None`; `MessageOut.kind: str | None`; `send_notice(text) -> Awaitable[None]` in `app.py`; `TelegramChannel.send_to_user(text, kind=None)`; `<NoticePill text at />`.

Failure modes, written first:
1. the migration breaks an existing database (rows written before it read back with `kind = None`);
2. a notice with Telegram on is recorded twice (once by Telegram, once as `web`);
3. orchestrator replies become notices;
4. a notice's text with markup becomes elements in the chat;
5. `Message.from_row` breaks for code that selects explicit columns.

- [ ] **Step 1: Write the E2E test**

```python
"""repolish Task 18: notices are their own message kind (spec §13.2, R10).

Ways it can fail, written before the test:
1. old rows read back without kind (None), new chat rows stay None;
2. a notice recorded twice with Telegram on;
3. an orchestrator reply recorded as a notice;
4. a notice's markup reaching the API unescaped is fine (it is text), but the
   browser flow (Task 26) checks no element is created from it.
"""

import json
import os

from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.rp_harness import RPWorld

CANARY = 'Account claude-a needs a login <img src=x onerror="alert(1)">'


def _conversation(w: RPWorld) -> list[list]:
    msgs = w.api("GET", "/api/conversation?limit=50")["messages"]
    return [[m["direction"], m["channel"], m["kind"], m["text"][:40]] for m in msgs]


def _run(tmp_path, monkeypatch, telegram: bool) -> dict:
    w = RPWorld(tmp_path / ("tg" if telegram else "web"), monkeypatch, telegram=telegram)
    w.start()
    try:
        w.send_notice(CANARY)
        w.orchestrator_reply("Here is the summary.")
        w.warn_user("The orchestrator session was reset.")
        return {"conversation": _conversation(w), "rows": w.message_rows()}
    finally:
        w.stop()


def test_rp_notices(tmp_path, monkeypatch):
    out = {"web": _run(tmp_path, monkeypatch, False), "telegram": _run(tmp_path, monkeypatch, True)}
    for side in out.values():
        kinds = [row[2] for row in side["conversation"]]
        assert kinds.count("notice") == 2, side
        assert kinds.count(None) == 1, side
    rendered = json.dumps(out, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_notices.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
```

`RPWorld` helpers (fenced `# repolish Task 18`): `telegram` constructor flag (pass through to the base world's Telegram switch); `send_notice(text)` → `self.call(self.app_state.send_notice, text)` (expose `send_notice` on the app state the way the world already reaches `manager`; read `app.py`'s `build()` return); `orchestrator_reply(text)` → the orchestrator's `send_to_user`; `warn_user(text)` → the `warn_user` callable `app.py` passes to the orchestrator; `message_rows()` → `[[direction, channel, kind] …]` straight from the `messages` table.

Run: `uv run pytest tests/e2e/test_rp_notices.py -q` → FAIL.

- [ ] **Step 2: Migration and Core**

`sb/core/migrations.py`, after the last entry (use the next free number; 12 at `309364c`):

```python
    # repolish Task 18: notices (spec §13.2, R10). Null = chat.
    (
        12,
        ("ALTER TABLE messages ADD COLUMN kind TEXT",),
    ),
    # end repolish Task 18
```

`Message` gains `kind: str | None = None` (last field, default, so explicit-column selects still build). `record_message` and `_record_message_tx` gain `kind: str | None = None`, written in the INSERT (column list and values) and in the `message.recorded` event data (`kind=kind`). `MessageOut` gains `kind: str | None = None`; `_message()` in `api.py` passes it. Check every `Message(` constructor call (`rtk proxy grep -rn "Message(" src/switchboard | grep -v MessageOut`).

- [ ] **Step 3: The notice path**

`app.py`:

```python
    # repolish Task 18: notices are not replies (spec §13.2).
    async def send_notice(text: str) -> None:
        if telegram is not None:
            await telegram.send_to_user(text, kind="notice")
        else:
            core.record_message("orch_to_user", "web", text, kind="notice")
    # end repolish Task 18
```

The `HealthMonitor(notify=…)` argument and `warn_user` switch from `send_to_user` to `send_notice`. `TelegramChannel.send_to_user(self, text, kind=None)` passes `kind` to `record_message`. Expose `send_notice` wherever the world reaches app internals.

- [ ] **Step 4: The chat**

`web/components/NoticePill.tsx`:

```tsx
import { Icon } from "./icons";
import { relativeTime } from "../lib/chatTime";

/** repolish Task 18: a notice is a centred pill, never an orchestrator bubble. */
export function NoticePill({ text, at }: { text: string; at: string }) {
  return (
    <div className="notice-pill" role="note">
      <NamedIcon name="alert" />
      <span>{text}</span>
      <time dateTime={at} title={new Date(at).toLocaleString()}>{relativeTime(at)}</time>
    </div>
  );
}
```

In the chat model, a message with `kind === "notice"` becomes its own entry type (never grouped with replies); `Chat.tsx` renders it with `NoticePill`. Vitest first: a conversation fixture with a notice between two replies renders one `role="note"` and two reply bubbles, and the canary text creates no `img`.

- [ ] **Step 5: Artifact, types, run, commit**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_rp_notices.py -q && uv run pytest tests/e2e/test_rp_notices.py tests/test_migrations*.py -q && uv run ruff check .`, regenerate the client types, `pnpm vitest run src/pages/Chat.test.tsx && pnpm typecheck`.

```bash
git add src/switchboard tests/e2e web-ui
git commit -m "feat(switchboard): notices are their own message kind and show as pills in the chat (repolish Task 18)"
```

---

### Task 19: One action-card frame, delivery cards, collapsed answers

**Files:**
- Create: `web/components/ActionCard.tsx`, `web/components/ActionCard.test.tsx`
- Modify: `web/components/ApprovalCard.tsx`, `web/components/QuestionCard.tsx` (the chat variant only), `web/pages/Chat.tsx` (delivery cards from `useInbox().data.delivered`), `web/styles.css`

**Interfaces:**
- Consumes: `StatusRing`, `Status`, `roleName` (p01 2, 5); `ringOfKind` (Task 15); `useInbox()`.
- Produces: `ActionCard` with `ActionCardProps` exactly as spec §13.3; `MAX_CHOICES = 3`; `deliveryCards(delivered: Delivered[], closedTaskIds: Set<string>): DeliveryCardData[]` keyed by task id; `resolvedText(q: Question): string`.

Failure modes, written first:
1. a fourth button renders;
2. an approval card loses its exact command line or its 409 handling;
3. a delivery card appears twice after a refetch;
4. an answered card keeps its buttons;
5. "Answered on Telegram" shows for a dashboard answer.

- [ ] **Step 1: Failing tests**

```tsx
describe("ActionCard (repolish Task 19)", () => {
  it("renders at most three choices", () => {
    const choices = ["A", "B", "C", "D"].map((label) => ({ label, onChoose: vi.fn() }));
    render(<ActionCard kind="question" avatar={{ role: "build", status: "needs_you" }} title="Builder has a question" choices={choices} />);
    expect(screen.getAllByRole("button")).toHaveLength(3);
  });
  it("collapses when resolved", () => {
    render(<ActionCard kind="approval" avatar={{ role: "build", status: "done" }} title="Builder wants to run a command" choices={[{ label: "Allow", onChoose: vi.fn() }]} resolved={{ text: "You allowed this", at: "2026-10-08T14:14:00Z" }} />);
    expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
    expect(screen.getByText(/You allowed this ·/)).toBeInTheDocument();
  });
  it("delivery cards are keyed by task", () => {
    const d = { task_id: "t_1", title: "Docs PR: fix docs drift (x)", pr: { url: "https://github.com/o/r/pull/1", number: 1 }, delivered_at: "2026-10-08T10:00:00Z" };
    expect(deliveryCards([d, d] as never, new Set())).toHaveLength(1);
    expect(deliveryCards([d] as never, new Set(["t_1"]))[0].resolved).toBeTruthy();
  });
  it("resolved text names the surface", () => {
    expect(resolvedText({ answered_via: "telegram", answer: { action: "allow" } } as never)).toBe("Answered on Telegram");
    expect(resolvedText({ answered_via: "api", answer: { action: "allow" } } as never)).toBe("You allowed this");
    expect(resolvedText({ answered_via: "api", answer: { action: "deny" } } as never)).toBe("You denied this");
    expect(resolvedText({ answered_via: "api", answer: {} } as never)).toBe("You answered");
  });
});
```

Keep the existing `ApprovalCard.test.tsx`, `ChatApprovals.test.tsx` and `QuestionCard.test.tsx` passing unchanged except for strings the collapse changes. Run → FAIL.

- [ ] **Step 2: Implement**

```tsx
// repolish Task 19: the one card frame (spec §13.3).
export const MAX_CHOICES = 3;

export function ActionCard({ kind, avatar, title, body, choices, more, resolved }: ActionCardProps) {
  if (choices.length > MAX_CHOICES && import.meta.env.DEV) console.error(`ActionCard: ${choices.length} choices; at most ${MAX_CHOICES}`);
  const shown = choices.slice(0, MAX_CHOICES);
  return (
    <article className={`action-card action-${kind}${resolved ? " resolved" : ""}`}>
      <header>
        <span className="avatar" aria-hidden="true">{roleName(avatar.role)[0]}</span>
        <StatusRing status={avatar.status} showLabel={false} />
        <strong>{title}</strong>
      </header>
      {resolved ? (
        <p className="muted">{resolved.text} · {new Date(resolved.at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}</p>
      ) : (
        <>
          {body && <div className="action-body">{body}</div>}
          <div className="action-choices">
            {shown.map((c) => (
              <button key={c.label} type="button" className={c.tone ?? ""} onClick={c.onChoose}>{c.label}</button>
            ))}
          </div>
          {more && more.length > 0 && (
            <div className="action-more">
              {more.map((m) => (m.href ? <Link key={m.label} to={m.href}>{m.label}</Link> : <button key={m.label} type="button" onClick={m.onChoose}>{m.label}</button>))}
            </div>
          )}
        </>
      )}
    </article>
  );
}
```

(Logging instead of throwing keeps a bad server payload from blanking the chat, as spec §13.3 says.)

`ApprovalCard` keeps its data logic and renders its body (the plain sentence and the exact command) through `ActionCard` with choices Allow / Deny / Always allow (today's three). The chat variant of `QuestionCard`: up to two of its options as choices plus "More…" (`more: [{label: "More…", href: /questions/id}]`) when it has more than three; three or fewer → all as choices. Answered → `resolved: { text: resolvedText(q), at: q.answered_at }`.
Delivery cards: `deliveryCards(inbox.delivered, closed)` → one chat item per task at `delivered_at`, `ActionCard kind="delivery"`, title `PR ready: {shortTitle}` (use the server's `short_title` if `DeliveredOut` has it, else the TS port of the same rule is NOT written — add `short_title` to `DeliveredOut` as a computed field like Task 3 did), choices Review (navigate `/tasks/{id}`), Open PR (`window.open(url, "_blank", "noopener")`), Ask for changes (focus the composer and set its text to `About {short title}: `). `closed` = task ids whose status is `done`/`cancelled` (from the overview or the task query); resolved text "Closed".

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/components/ActionCard.test.tsx src/components/ApprovalCard.test.tsx src/components/QuestionCard.test.tsx src/pages/ChatApprovals.test.tsx src/pages/Chat.test.tsx && pnpm check` (and `uv run pytest tests/test_openapi.py -q` if `DeliveredOut` changed).

```bash
git add web-ui src/switchboard
git commit -m "feat(switchboard): one action-card frame, delivery cards in the chat, answered cards collapse (repolish Task 19)"
```

---

### Task 20: Working indicator and the TL;DR rule

**Files:**
- Create: `web/components/WorkingIndicator.tsx`, `web/components/WorkingIndicator.test.tsx`
- Modify: `web/pages/Chat.tsx` (render it after the newest operator message while waiting), `sb/orchestrator/prompt.py` (the rule), the prompt's test (`rtk proxy grep -rln "prompt" tests/test_orchestrator*.py`)

**Interfaces:**
- Consumes: the chat's live `orchestrator.tool` events (`Chat.tsx:97` handles them today) and messages; `plainActivity` for each tool line.
- Produces: `workingState(sentAt: number, now: number, toolEvents: number, replyAt: number | null): { phase: "typing" | "working" | "done" | "silent"; steps: number; seconds: number }`.

Failure modes, written first:
1. the typing bubble shows later than 300 ms after send;
2. it never stops when the orchestrator is off (no events, no reply);
3. "Worked for" counts from the page load instead of the send;
4. steps from an earlier exchange counted;
5. the TL;DR rule leaks into short replies (the rule applies only past three sentences — prompt wording, verified by reading).

- [ ] **Step 1: Failing tests**

```ts
describe("workingState (repolish Task 20)", () => {
  it("typing until the first tool event", () => expect(workingState(0, 200, 0, null).phase).toBe("typing"));
  it("working with steps", () => expect(workingState(0, 5_000, 3, null)).toMatchObject({ phase: "working", steps: 3 }));
  it("done with seconds from the send", () => expect(workingState(1_000, 99_000, 3, 43_000)).toMatchObject({ phase: "done", seconds: 42 }));
  it("silent after 60 s with nothing", () => expect(workingState(0, 60_001, 0, null).phase).toBe("silent"));
});
```

and a render test: after sending, the indicator is in the document synchronously (no timer needed: it renders on the optimistic send), "Working… 2 steps" expands to two plain lines, "Worked for 42s" is collapsed, "No reply yet" has no animation class. Run → FAIL.

- [ ] **Step 2: Implement** `workingState` (pure) and `<WorkingIndicator sentAt toolLines replyAt />` (re-render once per second while not done; `aria-live="polite"` only on phase changes). `Chat.tsx` tracks the latest operator send's time (the optimistic send already has one) and counts `orchestrator.tool` events with `at` after it.

- [ ] **Step 3: The prompt rule**

In `sb/orchestrator/prompt.py`, in the reply-style part of the system prompt (fenced):

```python
# repolish Task 20 (spec §13.4, R12)
TLDR_RULE = (
    "When a reply is longer than three sentences, open it with a one- or "
    "two-sentence summary of the answer, then give the details under short "
    "headings. Short replies need no summary."
)
# end repolish Task 20
```

and include `TLDR_RULE` in the assembled prompt. Test first: the existing prompt test (or a new `tests/test_orchestrator_prompt_tldr.py`) asserts the assembled prompt contains `TLDR_RULE` once.

- [ ] **Step 4: Run and commit**

Run: `pnpm vitest run src/components/WorkingIndicator.test.tsx src/pages/Chat.test.tsx && uv run pytest tests -q -k prompt && uv run ruff check . && pnpm typecheck`

```bash
git add web-ui/src src/switchboard/orchestrator tests
git commit -m "feat(switchboard): typing, working and worked-for indicator; replies open with a summary (repolish Task 20)"
```

---

# Phase 4

### Task 21: Settings layout and routes

**Files:**
- Create: `web/pages/settings/SettingsLayout.tsx`, `General.tsx`, `Connections.tsx`, `Repositories.tsx`, `AgentsSettings.tsx`, `Permissions.tsx`, `Advanced.tsx`, `web/pages/settings/SettingsLayout.test.tsx`
- Modify: `web/pages/Settings.tsx` (split: its sections move unchanged into the pages; the file keeps shared pieces like `RepoDelivery`, `FixRow` or re-exports them), `web/App.tsx` (nested routes), `web/pages/Settings.test.tsx` (navigate to the page that now holds each card)

**Interfaces:**
- Consumes: `useIsDesktop` (p01 4); `Personas` at `/settings/agents` (p01 5).
- Produces: routes `/settings`, `/settings/general`, `/settings/connections`, `/settings/repositories`, `/settings/agents`, `/settings/permissions`, `/settings/advanced`; `SETTINGS_PAGES: { slug: string; label: string; icon: IconName }[]`.

Failure modes, written first:
1. a card loses its query invalidation after the move (e.g. AddRepo no longer refreshes the repo list);
2. `/settings/permissions` cold on a phone has no way back;
3. desktop `/settings` renders the grouped list instead of General;
4. an unknown `/settings/x` shows a blank page (must show "Not found." inside the layout);
5. two pages both render the Accounts card.

- [ ] **Step 1: Failing tests** in `SettingsLayout.test.tsx`: phone `/settings` shows six links in order General, Connections, Repositories, Agents & personas, Permissions, Advanced, each ≥ the `settings-row` class; phone `/settings/permissions` shows a "Settings" back link; desktop `/settings` shows the General page heading and a sub-nav with six links (General `aria-current="page"`); `/settings/nope` shows "Not found."; each existing card heading appears on exactly one page (render each page and collect `h2` texts). Run → FAIL.

- [ ] **Step 2: Implement** the layout (`<Outlet />`; phone root = grouped list; desktop = `<nav aria-label="Settings">` + outlet, index route → General), move each section of `Settings.tsx` into its page as the spec §14 table says, keeping every component and hook call as is. `App.tsx` replaces the flat `/settings` and `/settings/agents` routes with the nested tree (`/settings/agents` keeps `Personas` plus the Accounts card).

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/pages/settings src/pages/Settings.test.tsx src/pages/Personas.test.tsx && pnpm check`

```bash
git add web-ui/src
git commit -m "feat(switchboard): Settings in six pages, a grouped list on phones and a sub-nav on desktop (repolish Task 21)"
```

---

### Task 22: Connection, repository and account cards in plain words

**Files:**
- Modify: `web/pages/settings/Connections.tsx`, `Repositories.tsx`, `AgentsSettings.tsx`, `General.tsx`, `web/components/GithubLogin.tsx`, `web/components/LinearCard.tsx` (presentation only), their tests
- Create: `web/components/UsageMeter.tsx`, `web/components/HealthDot.tsx`

**Interfaces:**
- Consumes: the existing queries for GitHub status, Linear status, repos, accounts/capacity and `me` (`web/api/queries.ts`).
- Produces: `<UsageMeter percent resetsAt? label />` (`role="meter"`, `aria-valuenow`), `<HealthDot health />` ("Healthy" / "Can't reach account" / "Checking…").

Failure modes, written first:
1. a usage meter with no reset time prints "resets Invalid Date";
2. a meter over 100% overflows its track;
3. "Connected as @…" shown while the status query errors;
4. the CLI command visible by default (must sit in a closed "Set up manually" disclosure);
5. a repo's raw check commands visible by default.

- [ ] **Step 1: Failing tests**: `UsageMeter` with 72 and a Monday reset → "72% of weekly limit used · resets Mon", `aria-valuenow="72"`; with no reset → "72% of weekly limit used"; with 130 → bar width 100% and text "130% of weekly limit used"; `HealthDot` labels; Connections with GitHub connected (`login: "alex"`) → "Connected as @alex", with Linear off → "Linear isn't connected. Connect it to start tasks from issues." and a closed `<details>` "Set up manually" containing the existing command text; with the status query erroring → the error text, no "Connected"; General → "You're signed in as {email} via Tailscale."; Repositories → each repo's checks by name, raw commands inside a closed "Advanced" disclosure; Agents & personas → each account card shows `HealthDot`, "{running} of {cap} running", the meter and "Check now" (today's action). Run → FAIL.

- [ ] **Step 2: Implement** the components and rewrite the cards' presentation only (no query or mutation changes). Weekday from the API's reset time with `toLocaleDateString([], { weekday: "short" })`.

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/pages/settings src/components/GithubLogin.test.tsx src/components/LinearCard.test.tsx && pnpm check`

```bash
git add web-ui/src
git commit -m "feat(switchboard): connection, repository and account cards in plain words with usage meters (repolish Task 22)"
```

---

### Task 23: Permission presets over grants

**Files:**
- Create: `web/lib/presets.ts`, `web/lib/presets.test.ts`, `web/components/PresetPicker.tsx`, `web/components/PresetPicker.test.tsx`, `web/components/GrantChips.tsx`
- Modify: `web/pages/settings/Permissions.tsx` (picker per repo above today's `PermissionGrants`, which moves under a "Customize by role" disclosure with relabelled rows and columns)

**Interfaces:**
- Consumes: `GET/POST /api/grants`, `DELETE /api/grants/{id}` (existing; `GrantIn {repo, roles, kinds, expires_at?, reason}`, `GrantOut`), the repos query (its `yolo` flag; check the real field name on `RepoOut`), roles from `sb/core/grants.py` `ROLES` = planner, builder, reviewer, stack_reviewer, manual; kinds `read`, `bash_read`, `edit_in_worktree`, `bash`, `other_tool`.
- Produces: `type Preset = "ask" | "edit" | "edit_run"`; `PRESET_KINDS: Record<Exclude<Preset,"ask">, string[]>`; `presetOf(grants: Grant[], repo: string): Preset | "custom"`; `planPreset(grants: Grant[], repo: string, target: Preset, expiresAt: string | null): { revoke: string[]; add: GrantIn | null }`; `<PresetPicker repo />`; `<GrantChips grants now />`.

Failure modes, written first:
1. switching presets grants first and revokes after, leaving a window with both, or never revokes;
2. a pending proposal gets answered or revoked by a preset (only `status: "active"` stored grants are touched);
3. a yolo repo shows a working picker;
4. an expired grant still counts toward the preset;
5. the countdown chip keeps ticking below zero.

- [ ] **Step 1: Failing tests for `presets.ts`**

```ts
const ROLES = ["planner", "builder", "reviewer", "stack_reviewer", "manual"];
const g = (id: string, kinds: string[], extra: Partial<Grant> = {}) =>
  ({ id, repo: "app", roles: ROLES, kinds, status: "active", expires_at: null, ...extra }) as Grant;

describe("presets (repolish Task 23)", () => {
  it("reads the preset in force", () => {
    expect(presetOf([], "app")).toBe("ask");
    expect(presetOf([g("1", ["read", "bash_read", "edit_in_worktree"])], "app")).toBe("edit");
    expect(presetOf([g("1", ["read", "bash_read", "edit_in_worktree", "bash"])], "app")).toBe("edit_run");
    expect(presetOf([g("1", ["bash"])], "app")).toBe("custom");
    expect(presetOf([g("1", ["read", "bash_read", "edit_in_worktree"], { status: "proposed" })], "app")).toBe("ask");
    expect(presetOf([g("1", ["read", "bash_read", "edit_in_worktree"], { expires_at: "2000-01-01T00:00:00Z" })], "app")).toBe("ask");
  });
  it("revokes before it grants, and only active grants of this repo", () => {
    const grants = [g("a", ["bash"]), g("b", ["read"], { repo: "other" }), g("c", ["read"], { status: "proposed" })];
    expect(planPreset(grants, "app", "edit", null)).toEqual({
      revoke: ["a"],
      add: { repo: "app", roles: ROLES, kinds: ["read", "bash_read", "edit_in_worktree"], expires_at: null, reason: "preset: edit" },
    });
    expect(planPreset(grants, "app", "ask", null)).toEqual({ revoke: ["a"], add: null });
  });
});
```

(Use the real status values of `GrantOut`; read `sb/core/grants.py` for them and for how expiry shows, and adjust the fixture words, not the logic.) Run → FAIL.

- [ ] **Step 2: Implement `presets.ts`**

```ts
// repolish Task 23: presets are grant shortcuts (spec §14, R13).
import type { components } from "../api/schema";
type Grant = components["schemas"]["GrantOut"];
type GrantIn = components["schemas"]["GrantIn"];

export type Preset = "ask" | "edit" | "edit_run";
export const ROLES = ["planner", "builder", "reviewer", "stack_reviewer", "manual"];
export const PRESET_KINDS = {
  edit: ["read", "bash_read", "edit_in_worktree"],
  edit_run: ["read", "bash_read", "edit_in_worktree", "bash"],
} as const;

function active(grants: Grant[], repo: string, now = Date.now()): Grant[] {
  return grants.filter((x) => x.repo === repo && x.status === "active" && (!x.expires_at || Date.parse(x.expires_at) > now));
}
const same = (a: readonly string[], b: readonly string[]) => a.length === b.length && [...a].sort().join() === [...b].sort().join();

export function presetOf(grants: Grant[], repo: string): Preset | "custom" {
  const live = active(grants, repo);
  if (live.length === 0) return "ask";
  if (live.length === 1 && same(live[0].roles, ROLES)) {
    for (const p of ["edit", "edit_run"] as const) if (same(live[0].kinds, PRESET_KINDS[p])) return p;
  }
  return "custom";
}

export function planPreset(grants: Grant[], repo: string, target: Preset, expiresAt: string | null): { revoke: string[]; add: GrantIn | null } {
  const revoke = active(grants, repo).map((x) => x.id);
  if (target === "ask") return { revoke, add: null };
  return { revoke, add: { repo, roles: ROLES, kinds: [...PRESET_KINDS[target]], expires_at: expiresAt, reason: `preset: ${target}` } };
}
```

`PresetPicker`: a radio group (labels and sentences: "Ask me first — agents can read anything, but ask before editing or running commands." / "Edit freely in their own copy — agents can change files in their worktree; commands still ask." / "Edit and run commands — agents can also run commands in their worktree."), a duration select (1 hour, Until tonight, Until I revoke it), a note "Read-only investigation is the Plan mode when you start a task." On change: run `planPreset`, DELETE each revoke **sequentially and awaited**, then POST the add, then invalidate `["grants"]`. On a yolo repo: disabled, with "Auto (set in repos.yaml)". "Custom" appears as a fourth, unselectable label when `presetOf` says so.
`GrantChips`: one chip per active grant of the repo: "{kinds in words} · {n} min left" (minutes from `expires_at`, re-rendered each minute, "expiring" at ≤ 0 then gone on refetch), with a Revoke button.
Component tests: a pending proposal fixture is untouched by a preset change (no DELETE for it); a yolo repo's radios are disabled; the order of calls is DELETE… then POST.

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/lib/presets.test.ts src/components/PresetPicker.test.tsx src/components/PermissionGrants.test.tsx && pnpm check`

```bash
git add web-ui/src
git commit -m "feat(switchboard): permission presets over grants, with grant chips and countdowns (repolish Task 23)"
```

---

# Phase 5

### Task 24: Task origin, task-draft cards and templates

**Files:**
- Modify: `sb/core/service.py` (`create_task(..., origin=None)` writes `origin` into `task.created`; `task_origins(ids) -> dict[str, str | None]`), `sb/orchestrator/drafts.py` and `sb/orchestrator/tools.py` (`origin="orchestrator"`), `sb/web/api.py` (`POST /api/tasks` passes `origin="dashboard"`; `TaskOut` built with `origin`), intake paths for Linear (`origin="linear"`) and Telegram (`origin="telegram"`) and workflow-created tasks (`origin="workflow"`) — find every `create_task(` / `_insert_task(` call (`rtk proxy grep -rn "create_task(\|_insert_task(" src/switchboard`), `sb/web/models.py` (`TaskOut.origin: str | None = None`)
- Create: `e2e/test_rp_origin.py`, artifact `e2e/artifacts/rp_origin.e2e.json`
- Create: `web/lib/templates.ts`, `web/components/TaskDraftCard.tsx` and tests; modify `web/pages/Chat.tsx` (draft cards), `web/components/NewTaskSheet.tsx` (open prefilled; template chips), `web/pages/NewTask.tsx` (accept `draft` with an id to update; check whether a task update endpoint exists — `rtk proxy grep -n "@router.patch\|@router.put" src/switchboard/web/api.py`; if none, Edit closes the draft as cancelled and creates the edited one, and the card says so)

**Interfaces:**
- Consumes: `ActionCard` (Task 19); `useNewTask` (p01 6) extended with `open(prefill?: {title, body, repo?, mode?, draftId?})`; `RPWorld`.
- Produces: `TaskOut.origin`; `Core.create_task(..., origin: str | None = None)`; `TEMPLATES: {label: string; title: string; body: string}[]`; `<TaskDraftCard task />`.

Failure modes, written first:
1. an old task (created before this) breaks the overview (origin must be optional);
2. a draft the operator made on the dashboard shows a card in the chat;
3. Start on the card double-queues (the second call's 409 must show inline);
4. a template replaces typed text;
5. Edit loses the draft's repo or mode.

- [ ] **Step 1: E2E test** `test_rp_origin.py`: in `RPWorld`, create one task through `POST /api/tasks`, one through the orchestrator's `create_task` tool (the world's `ScriptedBrain` or a direct `OrchestratorTools` call, as `test_m4_*` worlds do), one through the Linear intake fake if the world has it (else skip that row and say so in the artifact), one delivery (workflow). Record `[origin, status]` from `GET /api/tasks/{id}` and from the overview's `drafts`/`queue`, plus one task inserted before the change (simulate with a `task.created` event lacking `origin`: write it through the Core API of `309364c`, i.e. `create_task` without the keyword) → `origin: null`. Write `rp_origin.e2e.json` like the others. Run → FAIL.

- [ ] **Step 2: Backend**: `create_task` gains `origin` (written into the event data); `task_origins(ids)` reads the `task.created` events for those ids in one `IN (...)` query; `TaskOut` instances in `api.py`'s overview, task detail and list are built with `origin=origins.get(t.id)`. Every caller passes its origin. Regenerate the client types.

- [ ] **Step 3: Templates and cards (Vitest first)**

```ts
// repolish Task 24: three static templates (spec §15.4, R15).
export const TEMPLATES = [
  { label: "Bug fix", title: "Fix: ", body: "What happens:\nWhat should happen:\nHow to reproduce:" },
  { label: "Docs sync", title: "Docs: ", body: "Which docs:\nWhat changed in the code:" },
  { label: "Dependency bump", title: "Bump ", body: "Package:\nFrom → to:\nWhy:" },
] as const;
```

Tests: chips show only while title and body are both empty, and clicking one fills both; typing a letter hides the chips; a draft with `origin: "orchestrator"` renders a `TaskDraftCard` in the chat at its `created_at` with Start / Edit / Later; a draft with `origin: "dashboard"` renders none; Start calls queue once and shows the 409 detail inline on a second click's error; Later collapses the card (`resolved: "Left as a draft"`) and keeps the task; Edit opens the sheet prefilled (title, body, repo, mode).

- [ ] **Step 4: Run and commit**

Run: `SWITCHBOARD_UPDATE_ARTIFACTS=1 uv run pytest tests/e2e/test_rp_origin.py -q && uv run pytest tests/e2e/test_rp_origin.py tests/test_openapi.py -q && uv run ruff check . && pnpm vitest run src/components/TaskDraftCard.test.tsx src/components/NewTaskSheet.test.tsx && pnpm typecheck`

```bash
git add src/switchboard tests/e2e web-ui
git commit -m "feat(switchboard): tasks record their origin; draft cards from the orchestrator and New task templates (repolish Task 24)"
```

---

### Task 25: Command palette and keyboard map

**Files:**
- Modify: `web-ui/package.json`, `pnpm-lock.yaml` (`cmdk`, exact, at least two weeks old)
- Modify: `web/lib/hotkeys.ts` (registry), its test
- Create: `web/components/CommandPalette.tsx`, `web/components/KeyboardMap.tsx` and tests
- Modify: `web/components/AppShell.tsx` (mount both; phone header search button; `g c / g i / g a / g s`)

**Interfaces:**
- Consumes: `useOverview`, `useInboxItems` (Task 15), `SETTINGS_PAGES` (Task 21), `useNewTask` (p01 6), `useIsDesktop`.
- Produces: `registerHotkey({ keys: string; label: string; scope: "global" | "inbox" | "agents" | "chat"; handler: () => void }): () => void`; `listHotkeys(): {keys, label, scope}[]`; `<CommandPalette />`, `<KeyboardMap />`.

Failure modes, written first:
1. ⌘K while the composer has focus types a "k" or does nothing (⌘K always opens; bare K never does);
2. "?" opens while typing a question mark;
3. the palette lists runs that ended (it must read the live overview each open);
4. a palette command stops or grants something (R14);
5. the keyboard map lists a key that is not bound (it reads the registry, not a static list).

- [ ] **Step 1: Failing tests**: the registry returns an unregister function, and `listHotkeys()` reflects registrations and removals; ⌘K and Ctrl+K open the palette from inside a focused textarea; "?" in a textarea types "?" and does not open the map; "?" outside opens it and it lists Inbox's J/K/Enter/E/H/U only while the Inbox page is mounted; the palette's groups and items (Go to: Chat, Inbox, Agents, six Settings pages; Agents: each active run by short title; Inbox: each Needs you item; Actions: New task…, Keyboard shortcuts) and no item whose label matches `/stop|pause|grant|allow|deny/i`; choosing a run navigates to `/runs/{id}`; choosing "New task…" calls `useNewTask().open()`. Run → FAIL.

- [ ] **Step 2: Implement** with `cmdk`'s `Command.Dialog` (label "Command palette"), inside the shell. The registry keeps a `Map` of entries; `useHotkeys` registers through it (keep its existing call signature for current callers). Key matching treats `metaKey || ctrlKey` + `k` as the palette chord even while typing; every other binding is ignored while `isTyping()`.

- [ ] **Step 3: Run and commit**

Run: `pnpm vitest run src/lib/hotkeys.test.ts src/components/CommandPalette.test.tsx src/components/KeyboardMap.test.tsx && pnpm check`

```bash
git add web-ui
git commit -m "feat(switchboard): command palette and keyboard map from one hotkey registry (repolish Task 25)"
```

---

### Task 26: The browser flow for Phases 2–5

**Files:**
- Modify: `e2e/rp_server.py` (controls `POST /_test/inbox_world` → a world with an approval, a question, a failed run, a delivery, a rejected rate limit, a notice with a canary and an orchestrator draft; returns ids), `web-ui/e2e/rp.spec.ts` (a second test, "repolish phases 2–5", per project), artifact `e2e/artifacts/rp_browser.e2e.json` (new step names; the existing phases 0–1 entries unchanged)

**Interfaces:**
- Consumes: everything above; the `tapTargets`, `noHScroll` and `record` helpers already in `rp.spec.ts` (p01 Task 12).

Failure modes, written first:
1. the Inbox at 390px scrolls sideways while a row is swiped;
2. a swipe snooze shows a toast but the row stays after refetch;
3. a notice canary or a crew note creates an element;
4. the crew row pushes the composer under the tab bar;
5. ⌘K lists a stop/pause/grant command, or Settings at 390px has a page without a way back.

- [ ] **Step 1: Write the test** (one per project, recorded under steps `inbox`, `crew`, `cards`, `settings`, `palette`, `keymap`):
  - `/app/inbox`: section labels; on phone, swipe the question row left with `page.mouse` (down, move −120px in 6 steps, up), choose "1 hour", toast "Snoozed until" visible, row gone, Undo brings it back; on desktop, J then H does the same; `noHScroll`; `tapFailures`.
  - `/app/`: on phone the crew row is visible, every note ≤ 60 characters, `document.querySelectorAll("img[src=x]").length === 0`, the composer's bottom is above the tab bar's top; the notice shows as `role="note"`; a delivery card "PR ready:" and a task-draft card with Start / Edit / Later are present; on desktop the crew panel collapses and stays collapsed after reload.
  - `/app/settings`: phone list of six; open Permissions, back link present; desktop sub-nav; choose "Edit freely in their own copy" for the repo and see a grant chip with "left".
  - ⌘K (Meta+K on macOS runners, Control+K elsewhere: `process.platform`) → type the run's short title → Enter → URL `/app/runs/…`; record the palette's item labels and assert none matches `/stop|pause|grant|allow|deny/i`.
  - "?" on `/app/inbox` → the map lists J, K, E, H, U.
  - Screenshots `test-results/rp/{project}-{inbox,chat-crew,settings,palette}.png`.

- [ ] **Step 2: Run, read, commit**

Run: `cd switchboard/web-ui && SWITCHBOARD_UPDATE_ARTIFACTS=1 pnpm e2e:rp && pnpm e2e:rp`, read the artifact (empty `tapFailures`, `canaryElements: 0`, the palette labels), look at every screenshot, then run every browser flow once: `pnpm e2e && pnpm e2e:m4 && pnpm e2e:m4l && pnpm e2e:m4b && pnpm e2e:m4r && pnpm e2e:m5`.

```bash
git add tests/e2e/rp_server.py tests/e2e/artifacts/rp_browser.e2e.json web-ui/e2e/rp.spec.ts
git commit -m "test(switchboard): repolish phases 2-5 browser flow at phone and desktop width (repolish Task 26)"
```

---

### Task 27: Docs for Phases 2–5

**Files:**
- Create: `docs/superpowers/plans/2026-10-08-switchboard-repolish-p25-execution.md`
- Modify: the spec's "As built" (Phases 2–5 part), `switchboard/README.md` (Inbox, crew, cards, Settings pages, ⌘K, the new endpoints `/api/inbox/items*`, `MessageOut.kind`, `TaskOut.origin`, the migration), `CHANGELOG.md` (Unreleased), `HOW-IT-WORKS.md` (dashboard section), `docs/superpowers/ledger.md` (actuals for the repolish, via the delivery-ledger skill)

- [ ] **Step 1:** Execution record: per task, its commits, deviations (with reasons), review findings and how each was settled, rulings made during the build, open items.
- [ ] **Step 2:** "As built" for Phases 2–5: what differs from Part III, with file references.
- [ ] **Step 3:** README, CHANGELOG and HOW-IT-WORKS as listed; note that `pending_questions` on the overview stays for older clients and `needs_you` drives the badge.
- [ ] **Step 4:** Run the docs tests (`uv run pytest -q tests -k docs`) and commit.

```bash
git add docs CHANGELOG.md HOW-IT-WORKS.md switchboard/README.md
git commit -m "docs(switchboard): repolish phases 2-5 execution record, as-built and README"
```
