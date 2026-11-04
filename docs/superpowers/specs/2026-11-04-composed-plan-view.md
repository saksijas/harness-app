# Read a composed task's plan in the dashboard

**In short:** the operator can open a composed task's plan, rendered as Markdown, from three places: the plan-approval question (web and Telegram), the task page, and `/tasks/{id}/plan`. They see the bytes Core recorded for that approval (`plan_ref` at `plan_commit`, blob `plan_blob`), every version when the plan changed, and each version's state (asked, approved, auto-approved, replaced). It works before and after approval and is built for a phone first.
**How:** extend the existing read-only `GET /api/tasks/{id}/plan` (031 Task 5) with a version list and `?version=N`, built from the kept copies Core already writes for each `request_plan_approval` (B-R31). These are the same files `read_task_notes` lists as `kept/plans/<name>`. The page renders the text with the existing text-only `Markdown` renderer.
**Proof:** a Python E2E world (`ComposeWorld`) with a committed artifact for the API, plus a Look Playwright scenario at phone and desktop width with screenshots and axe.

Status: **plan only. Nothing is built until the orchestrator says so.**

---

## 1. What exists today (investigated)

| Piece | Where | Use |
|---|---|---|
| Plan record | `composed_tasks.plan_ref` (`<agent_id>:<path>`), `plan_commit`, `plan_blob`, `plan_question_id`, `plan_approved_at`, `plan_approved_by` (`compose/records.py`) | The current version and its state |
| Recording | `compose/approval.record_plan_tx`, called by `request_plan_approval` (`compose/tools.py:128`): reads the blob at the build agent's HEAD (`read_committed`, ≤1 MiB, SHA-1 checked), keeps the bytes with `plan_keep.keep_plan_bytes` → `<state>/plans/<task>/plan-<stamp>.md`, and journals `task.plan_saved {path, bytes}`. It clears any earlier approval | One kept copy per version, oldest first |
| Approval | `compose/kind.py:60` (operator Approve, refused if `plan_question_id` is stale); `approval.auto_approve_tx` (`compose.plan_auto_approved {plan_ref, plan_commit, plan_blob, source}`) | Version state |
| Plan question | `compose_questions.raise_plan_tx`: body `{compose: "plan", plan_ref, plan_commit, plan_blob, summary_plain, mockups}` | Commit/blob for older kept copies |
| Orchestrator view | `core/task_notes.py`: a composed task's kept copies are `kept/plans/<name>` (`plan_keep.list_plans` / `read_saved`) | The same source, so both see the same versions |
| API | `GET /api/tasks/{id}/plan` (`web/compose_api.py`): path, commit, **latest** kept text, approved, `asks`. 404 when the task is not composed or has no plan. No UI calls it yet | Extend it |
| Web route | `/tasks/:taskId/plan` → `pages/PlanPage.tsx`, **delivery only**: a composed task shows "This task is not a delivery." | Add a composed branch |
| Question card | `QuestionCard.tsx` `ComposePlan`: summary plus `path at commit`, with no link to the text | Add the link |
| Telegram | `channels/render.py` `_render_compose_question`: an "Open" button to the task page | Point it at the plan page |
| Markdown | `web-ui/src/lib/markdown.tsx`: text-only, no HTML sink (`src/security.test.ts`), raw HTML stays text, only `https://` links; tables, quotes, lists, code, diagrams | Reuse as is |

What is missing: the API serves only the latest copy and does not tie it to a commit or blob, it has no versions, and nothing in the UI opens it.

## 2. API

`GET /api/tasks/{task_id}/plan[?version=N]`. This is the existing route, extended. The new fields are additive, so the `compose_publish` assertions still hold.

```
PlanOut {
  path, commit, text, approved, asks          # as today (text: the shown version)
  blob: str                                   # plan_blob
  approved_by: str | None                     # "operator" | "auto_approve_plan" | ...
  question_id: str | None                     # the open plan question, if any
  version: int                                # the version shown (1-based)
  verified: bool                              # sha1("blob <n>\0" + kept bytes) == that version's blob
  versions: [PlanVersionOut {
    version, path, commit | None, blob, bytes, saved_at,
    state: "asked" | "approved" | "auto_approved" | "replaced" | "recorded"
  }]                                          # oldest first
}
```

- **Versions** are the task's `task.plan_saved` events, in order, each naming one kept copy. These are the files `read_task_notes` lists. The *blob* of each version is computed from its kept bytes: the copy is the exact blob, since `read_committed` refuses anything over 1 MiB, so it is never cut. The *commit* comes from the event (see the next point). Only the latest version can be `asked`, `approved` or `auto_approved`. Every earlier one is `replaced`. `recorded` covers a latest version with no question and no approval (a refused or cleared question).
- **Commit per version:** `record_plan_tx` adds `plan_ref`, `plan_commit` and `plan_blob` to its `task.plan_saved` event (fenced `# plan view`). An older event without them falls back to the plan question or `compose.plan_auto_approved` event with the same blob. Failing that, `commit: null`, and the UI says "commit not recorded".
- **Exact bytes:** the endpoint never reads git. The build agent's worktree may be gone after approval, and its HEAD may have moved on. It serves the kept copy and sets `verified`. The latest version must also match `composed_tasks.plan_blob`, or `verified` is false. A false `verified` is shown as a warning above the text ("This copy does not match the recorded plan"), and the text is still shown so it can be inspected.
- **Errors:** 404 for a task that is not composed, a task with no plan yet, or a `version` out of range. 422 for a non-integer `version`. Reads stay on the loop for SQLite and go to a thread for file reads, as today.
- The text is worker-written and only ever returned as a JSON string. `openapi.json` and `src/api/schema.d.ts` are regenerated (`pnpm gen:api`).

## 3. Where the view goes (web)

1. **Plan page:** `/tasks/:taskId/plan`. `PlanPage` branches on `task.workflow === "composed"` to a new `ComposedPlan` component (`components/ComposedPlan.tsx`, query `useComposedPlan(taskId, version)` in `api/queries.ts`, key `["task", id, "plan", "composed", version]`). The delivery branch is untouched. The page shows, top to bottom:
   - a header with the plan's path, `v2 of 3`, the state as a pill ("Waiting for you", "Approved", "Auto-approved", "Replaced by v3"), the short commit and the saved time;
   - a **Versions** fold (only when there is more than one version): one row per version, newest first, with its state, commit and time. Each row links to `?version=N`, so a version has a URL and Back works;
   - the plan, rendered with `<Markdown text={…} />`;
   - when the shown version is the one being asked (`question_id` set and the latest version), the pending plan **QuestionCard** below the text, so Approve, Comment and Stop are at the end of the read. When an older version is shown, there is a "Read the latest version" link instead of the actions.
2. **Question card:** `ComposePlan` gets a "Read the whole plan ›" link to `/tasks/{task_id}/plan`, placed above the actions. Every place that renders `QuestionCard` (the task page, Questions, Chat) gets the link.
3. **Task page:** `TaskDetail.tsx`, next to `NotebookPanel`. For a composed task with a plan, a small "Plan" card shows the path, the state pill, "3 versions" when there are more than one, and "Open the plan ›". It is fenced `{/* plan view */}`. It is hidden on a 404, before any plan exists.
4. **Telegram:** the plan question's "Open" button links to `/app/tasks/{id}/plan` and reads "Read the plan". The other compose questions keep the task link.

**Phone-first:** one column, with the reading width capped on desktop (`max-width` ~ 72ch). Tables, code and diagrams scroll inside their own box (`overflow-x: auto`), never the page. Tap targets are at least 44 px. The version fold is closed by default. The QuestionCard actions stay at the end of the text and are not made sticky, so the operator reads first. There is no new design token, and the existing `.markdown` styles are reused.

## 4. Rendering safely

- Only `lib/markdown.tsx` renders the text. It builds React elements with text children and has no `dangerouslySetInnerHTML`, which `src/security.test.ts` already enforces for every file. Raw HTML in a plan stays visible as text. Only `https://` links become anchors (`rel="noreferrer noopener"`). `javascript:`, `data:` and relative links stay text.
- No `fileLinks`: a plan's `path:line` references point at the plan's commit, not the agent's live worktree, so linking them would show other bytes.
- Size: at most 1 MiB, rendered once per version (memoized on the text). There is no network fetch for images: the renderer has no image syntax.
- Nothing in the text is followed or executed. The page shows Core's facts (state, commit, blob check) in the header, outside the rendered text, so a plan cannot make itself look approved.

## 5. Failure modes (written first, per AGENTS.md)

1. The page shows a version other than the one the question asks about, or the latest kept copy is not the approved blob (for example, after a newer `request_plan_approval` was refused and rolled back).
2. The text does not hash to its recorded blob and is still shown as the approved plan.
3. A plan with markup (`<script>`, `<img onerror>`, `javascript:` link) runs or renders as HTML.
4. Before approval there is no plan view, or after approval the view is gone (worktree removed, agent stopped).
5. With two or more versions, an earlier one is missing, out of order, or shown as approved.
6. An auto-approved plan reads as "Waiting for you", or an operator approval reads as auto.
7. The question card has no link, or the link goes to the delivery page ("not a delivery").
8. On a 390 px phone the page scrolls sideways, a wide table breaks the layout, or a tap target is under 44 px.
9. A manual task, a task with no plan, or `?version=0` / `?version=99` returns anything but 404. A stale version URL crashes the page.
10. The Telegram plan question's button does not open the plan.
11. An older event shape (no `plan_commit` on `task.plan_saved`) breaks the version list.

## 6. Tests (E2E first)

- **`tests/e2e/test_compose_plan_view.py`** (new, `ComposeWorld`, artifact `compose_plan_view.e2e.json`). Covers failure modes 1, 2, 4–6, 9 and 11 through the real daemon and `w.api`:
  - v1 asked (state `asked`, `question_id` set, `verified`);
  - the agent commits a changed plan, v2 asked, v1 `replaced` with its own commit and blob;
  - Approve, then v2 `approved` by the operator;
  - the agent's worktree is removed, and the plan is still served;
  - a repo with `auto_approve_plan` gives `auto_approved`;
  - a kept copy edited on disk gives `verified: false`;
  - a legacy `task.plan_saved` without the commit gets its commit from the question;
  - 404s for a manual task, no plan, and a version out of range.
  - The artifact records the version lists and states (with stable ids) and Telegram's plan-question buttons (failure mode 10).
- **Look Playwright** (`web-ui/e2e/look-plan.spec.ts`, seed route `POST /_test/plan_world` in `tests/e2e/look_server.py`, fenced `# plan view`). The seed has one composed task with two versions and a pending plan question. The v2 plan has headings, a wide table, a code block and hostile markup. At phone (390×844) and desktop:
  - open from the question card's link;
  - check that the headings and table render, that the markup is shown as text and no `<script>`/`<img>` reaches the DOM, and that `document.scrollingElement.scrollWidth <= innerWidth`;
  - switch to v1 (state "Replaced by v2", no actions), go back to v2, and Approve from the card below the plan;
  - reload: the state shows "Approved" and the versions are still listed;
  - run axe;
  - screenshots go to `e2e/screens/look-plan-*.png` (committed, never compared).
- **vitest:** only the fixture updates that existing card tests need (`QuestionCardCompose.test.tsx` gets the link's `href`), changed before the code. There are no new unit suites.
- **Checks:** `uv run python -m switchboard.devtools.testsel touched` from `switchboard/`. Existing artifacts this changes (Telegram compose renders, `task.plan_saved` payloads in `compose_*` artifacts) are regenerated with `SWITCHBOARD_UPDATE_ARTIFACTS=1` and reviewed in the diff. If the touched tier escalates (exit 3), that is reported.

## 7. Slices

1. API: event fields, versions, `?version`, `verified`, regenerated OpenAPI. Python E2E.
2. Web: `ComposedPlan` page, question-card link, task-page card, Telegram button. Look spec and screenshots.

Each slice is one commit (or a few), with shared-file edits fenced `# plan view` / `{/* plan view */}`.
