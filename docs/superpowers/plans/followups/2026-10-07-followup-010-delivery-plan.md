<!-- Draft written by a Switchboard platform run on 2026-10-07 (delivery t_8c3348623fe9, approved plan) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Plan: M4G (follow-up 010, GitHub Issues intake): docs PR with the spec and the plan

**Summary:** This is a docs-only PR. It adds the M4G design spec and the M4G implementation plan, written in the same format as M4L and M4R.
**Source:** the finished Planner draft (recovered in git commit `81060f8`), checked against `main` at `67fa3c9`.
**Bookkeeping:** follow-up 010 and the indexes move to `planned (M4G)`, marked "spec and plan written, not built". No code changes.

---

## 1. What changes and why

The operator wants GitHub issues to follow the same path as Linear issues, so Symphony doesn't own that surface (follow-up 010). A Switchboard Planner run designed it (run summary `r_7f189661946b`). That run was told to stay read-only, so its design only exists as recovered text. This PR turns that text into the repo's standard pair of documents: a dated design spec and a dated implementation plan. It also updates the follow-up and the indexes the same way earlier spec-and-plan PRs did (see commit `f36e9a6`, "M4R stall recovery spec and plan": follow-up file, follow-ups README, plans README, ledger, roadmap).

**Nothing under `switchboard/` changes.** The Builder writes and edits Markdown under `docs/superpowers/` only.

### Where the design comes from (read this first)

The Planner run's full text is reachable from this worktree's shared object store:

```
git show 81060f8:docs/superpowers/plans/followups/2026-10-07-followup-010-github-issues-intake-draft.md
```

Commit `81060f8` ("recovered draft plans for follow-ups 003, 007, 008, 010, 015, 016") is **not on `main`** and not on any branch. **Do not copy its `plans/followups/` directory or its README into this PR, and do not link to it.** Those links would break on `main`. Take the text from it and nothing else. The draft has two parts:
- Part 1, the design: decisions G1–G20, data model, config, security, surfaces, 10 acceptance criteria, risks.
- Part 2, the plan: 15 tasks in waves w0–w5.

It ends with Assumptions and six Open questions.

**If that object can't be read,** rebuild the same design from the code and from §4 of this plan, which carries every decision that matters.

I checked the draft against `main` at `67fa3c9`. The seams it names exist:
- `workflow/intake.py`: `IntakeSource` with `secret_envs`/`secret_dirs`/`capture`/`on_delivered`, `register_source`, `unregister_source` and `admit_delivery`; `Brief.source` is `Literal["conversation","form","linear"]`.
- `core/models.agent_title`: today only the Linear branch.
- `prompting.BRIEF_LABELS` and `prompting.FIXUP_KINDS["linear_refs"]`.
- `body.neutralise` and the private `body._fenced`.
- `gitops.other_linear_refs` and the `FreezeRefusal("linear_refs")` raised in `core_steps.py`. It sits inside `if view.task.linear_id:`, so only Linear deliveries are checked today.
- `core/github.py`: `GitHubAuth`, `github_auth`, `TOKEN_ENVS`.
- `workflow/github_pr.py`: `_gh`, `gh_json_strict`, `gh_login`, `GhUncertain`.
- `tests/fakes/fake_gh.py`.
- Latest migration is **10** (M5), so M4G takes **11**.

## 2. Files

| Action | Path | What |
|---|---|---|
| Create | `docs/superpowers/specs/2026-10-07-switchboard-m4g-github-issues-intake-design.md` | The design spec (§3.1) |
| Create | `docs/superpowers/plans/2026-10-07-switchboard-m4g-github-issues-intake.md` | The implementation plan (§3.2) |
| Edit | `docs/superpowers/followups/010-github-issues-intake.md` | Status line only (§3.3) |
| Edit | `docs/superpowers/followups/README.md` | Row 010 status cell; item 5 of "Order" unchanged (§3.3) |
| Edit | `docs/superpowers/plans/README.md` | Append the M4G links to the Switchboard paragraph, and "M4G 11" to the migrations sentence (§3.3) |
| Edit | `docs/superpowers/ledger.md` | Progress row, total row, and an "M4G GitHub Issues intake" estimate section (delivery-ledger skill: estimate before work starts) (§3.3) |
| Edit | `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` | A short `### M4G — GitHub Issues intake` section after the M5 section and before "Interfaces, verification, and defaults", linking the spec and the plan, with no "As built" yet (§3.3) |

Names follow M4L: `switchboard-m4l-linear-intake-design.md` and `switchboard-m4l-linear-intake.md`. The date is today's, 2026-10-07.

## 3. Order of work

### 3.1 Write the spec (first, because the plan cites its section numbers)

Model it on `specs/2026-10-04-switchboard-m4l-linear-intake-design.md`: same heading skeleton and same voice. Use M4R's header style for the Status and Inputs block. Sections in this order:

1. **Title** `# Switchboard M4G: GitHub Issues intake (design)`.
   - **Status paragraph:** "design, written 2026-10-07 off `main` at `67fa3c9` (v1.0.0, M1–M5 merged); **not built**". Then: every decision taken without the operator is listed under "Decisions made unattended — review", and a link to the plan.
   - **Inputs:**
     - follow-up 010
     - follow-up 011 (lifecycle mapping)
     - the Planner run summary `r_7f189661946b` (draft text recovered in `81060f8`, task `t_ae1f149a58ea`; not reviewed)
     - the M4L spec and plan
     - the code at `67fa3c9`, with the files listed in §1 above
   - **Closing line:** "Once code moves, the code wins over the names used here."
2. **Goals:**
   - an issue becomes the unchanged M4 `deliver` pipeline
   - the PR closes the issue on merge
   - nothing in agent text can close any other issue
   - the gh token stays on the host
   - reuse M4L's patterns
3. **Non-goals:**
   - webhooks
   - Projects boards
   - label or state edits on issues
   - Switchboard closing an issue itself
   - re-delivery
   - a shared `tracker/` base
   - GitHub Enterprise hosts (`GH_HOST` is `github.com`)
4. **Operator intent (binding):** quote follow-up 010's "Done looks like" and the 2026-10-05 line "same path as Linear, so Symphony doesn't own that surface". Number them **I1–I5**.
5. **Approaches:** A (a parallel `github_issues/` package, recommended), B (a generic `tracker/` framework: it would refactor ~1,800 reviewed Linear lines, and Linear has states and attachments that GitHub lacks) and C (webhooks, rejected because access is Tailscale-only, as in M4L U3).
6. **Decisions made unattended — review:** the **G1–G20 table** with columns `# | Question | Pick | Alternatives`, from the draft (summary in §4 below), with the corrections from §4.2 applied.
7. **The design in one picture:** an ASCII flow: poll → `gh_issues` row → provenance and slot → `brief.capture` → `admit_delivery` → M4 engine → `writeback.desired_ops` → `GhIssueOutbox.pump` → `POST …/comments`; publication → `Closes #N`.
8. **Numbered sections 1–16, mirroring M4L.** Fill each from the draft's "Design in sections" and the G rows:
   1. Which issues: filter G1, operator login G2, routing G3, states `new`, `waiting_slot`, `needs_confirmation`, `refused`, `admitted`, `closed`, plus the `unroutable` refusal for manual picks.
   2. Polling: transport G4, cursor and pages G5, errors and backoff G6, with the classification table from draft Task 2.
   3. Auth: **no new secret.** Reuse `GitHubAuth` and `TOKEN_ENVS`; `secret_dirs = (gh_config_dir,)`; the 401 pause uses a `hosts.yml` stat fingerprint, and Core never reads its contents.
   4. Mapping: identity G7 (`task_sources('github_issue', node_id)`), one delivery G8, brief G9, bounds and exclusions G9–G11, changes after capture G19.
   5. Admission: auto-start and provenance G12, capacity G13, manual pick, refusals.
   6. Write-back:
      - milestones G15
      - the journal G17: states `pending → attempted → succeeded / failed / uncertain / skipped`, the marker `<!-- switchboard:op <op_key> -->`, reconciling through `since` and the gh login, backoff 1/2/4/8/16 min, then failed after 6 attempts
      - forward-only states
      - comment text
      - the PR G16 (`Closes #N`, or `Refs #N` for a not-approved draft or when `close_via_pr: false`)
   7. Security:
      - the fence `brief_github_issue_untrusted`
      - caps of 20k, 4k and 30k characters
      - the per-repo allowlist `github_issues: true`
      - who can make Switchboard do what
      - exactly one mutation path
      - closing words G18 (a) PR body, (b) commit messages for **every** delivery, (c) comments
   8. Data model, **migration 11**: the SQL from the draft, verbatim (`tasks.github_issue`, `gh_issues`, `gh_issue_ops` and their indexes); the `kv` keys; the `gh_issue` event subject and its verbs.
   9. Configuration: the `github_issues:` YAML block and the `repos.yaml` flag, with validation rules: `enabled` needs `gh_config_dir`; the repo flag needs `github`; `poll_seconds` is 15..3600.
   10. API, dashboard, CLI, doctor, Telegram, orchestrator: from the draft's "Surfaces", and the routes from draft Task 10.
   11. **Recovery after a restart.** The draft has no such section, so the Builder writes it from the rules already in the draft:
       - an op left `attempted` is reconciled before any retry
       - a crash between admission and recording the task id is adopted on the `task_sources` `IntegrityError`
       - the cursor only advances after a fully successful poll
       - a `poll_lock` stops two polls running at once
       - a 401 pause survives a restart through the stored fingerprint
   12. E2E scenarios, written first: the scenario lists from draft Tasks 12–14, numbered 1–5 (intake, brief, write-back, resilience, secrecy), plus the browser flow.
   13. Live checklist (opt-in `-m live`): from draft Task 15.
   14. Interfaces with M4 and M4L (fenced `# M4G Task <n>`): the file list from the draft's "Modify (fenced)".
   15. Risks: the draft's risk table, plus §5 of this plan where it applies to the build.
   16. Divergences from earlier documents: follow-up 010 says "label plus assignee". Kept as written. Note that the manual pick (a pasted URL) admits an issue **without** the label, as M4L's manual pick does.
9. **Acceptance criteria:** the draft's 10, numbered **AC1–AC10**.
10. **Assumptions:** the draft's five, plus "the build waits for nothing, because M1–M5 are merged".
11. **Open questions for the operator:** the draft's six, verbatim in substance, each with its recommended pick (G18b scope, G10 default, G16 `Refs` for drafts, an in-progress label, a bot or personal gh account, a later `tracker/` follow-up).

### 3.2 Write the plan (second)

Model it on `plans/2026-10-05-switchboard-m4r-stall-recovery.md`, which has the closest structure. The **depth target is M4R's level**, not the draft's lighter level; the draft's own self-review says so. That means:
- Every task has **Files**, **Interfaces** (signatures in code blocks for the new types), **Failure modes / failing tests** (test names with the asserted outcome) and **Steps** (`- [ ]`, with exact commands), and ends with a commit line.
- Show code blocks for: migration 11, `GitHubIssuesSettings` and the `RepoConfig.github_issues` field, `GITHUB_ISSUE_LABEL_RE`, the `_CLOSING` regex, the error-classification table, the `fake_gh` state keys, `OpSpec`, `marker()`, and the `IssuesApi` method list.

Sections in order:
1. **Title:** `# Switchboard M4G (GitHub Issues Intake) Implementation Plan`, followed by the "For agentic workers" header copied from M4R/M4L.
2. **Estimate:** `## Estimate (written 2026-10-07, before any work; never edited afterwards)`.
   - 15 tasks, 6 waves (w0–w5).
   - Derive the hours from the ledger's **rates** section and the M4L actual (16 tasks in ≈ 3h50m). Expected band: about **4.5–6h wall-clock including the final review and one fix round, no stalls**. Write the basis per wave, as M4R does.
3. **Goal / Architecture / Tech Stack / Spec:**
   - Spec: link plus "G1–G20, AC1–AC10, all listed for review".
   - **Code on disk this plan was written against:** `main` at `67fa3c9`.
   - The "code wins" rule.
4. **Global Constraints:** from the draft. Use the commit trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Commands run from `switchboard/`:
   - `uv run pytest -q`
   - `uv run ruff check . && uv run ruff format --check .`
   - from `web-ui/`: `npm test && npm run build`
5. **Review Focus:** the draft's five items.
6. **File Structure:** create, modify (fenced) and tests, from the draft. Paths are under `switchboard/src/switchboard/` and `switchboard/tests/`.
7. **Task index:** a table with task, wave, depends on and files.
8. **Dependency graph and waves:** the draft's graph, with the §4.2 fix applied.
9. **Shared files (who edits what):** one row per shared file:
   - `app.py`: T9
   - `fake_gh.py`: T2
   - `body.py`: T1 (rename) and T5
   - `core_steps.py`, `gitops.py`, `publication.py`, `channels/render.py`: T5
   - `prompting.py`: T1 and T5, fenced separately
   - `doctor.py`, `github_cli.py`: T8
   - `orchestrator/*`, `core/snapshot.py`: T9
   - `web/*`: T10
   - `web-ui/*`: T11 and T14
   - docs: T15
10. **Tasks 1–15:** use the draft's content with the §4.2 corrections. **Every behaviour task puts its E2E or failing tests first**, per AGENTS.md. T12–T14 write the deterministic `tests/e2e/artifacts/m4g_*.e2e.json` artifacts on an `M4G World` (`tests/e2e/m4g_harness.py`, subclassing the M4 `World`).
11. **M4 and M4L interfaces this plan relies on:** the list in §1 above, with file paths.
12. **Spec points found inexact against the code, and how this plan resolves them:** the items in §4.2.
13. **Decisions made in this plan (not fixed by the spec):** for example the file names, T1 owning the `body.fenced` rename, and migration number 11.
14. **Self-review:** the coverage map from AC to tasks (from the draft), name consistency, and a task count that matches the ledger.

### 3.3 Bookkeeping edits (last, once both files exist so the links resolve)

- **`followups/010-github-issues-intake.md`:** replace the Status line with:
  `**Status:** planned (M4G): [design](../specs/2026-10-07-switchboard-m4g-github-issues-intake-design.md), [plan](../plans/2026-10-07-switchboard-m4g-github-issues-intake.md). Spec and plan written, not built.`
  Leave the rest of the file unchanged.
- **`followups/README.md`:** in row 010, change only the status cell from `idea` to `planned (M4G)`, spec and plan written, not built.
- **`plans/README.md`:** before the "Migrations:" sentence, append `[M4G GitHub Issues intake design](../specs/…) (GitHub issues as delivery briefs through the same intake seam as Linear; journaled comment write-back; the PR closes the issue; unattended decisions listed for review) and its [M4G plan](…) (15 tasks in six waves; not built)`. Then extend the migrations sentence with `, M4G 11 (planned)`.
- **`ledger.md`:**
  - Progress table: add the row `| M4G GitHub Issues intake | 15 | 0 | planned (spec and plan written) |` and recompute the total row: the total task count rises by 15; say so in the note, keeping the "≈" style and the date 2026-10-07.
  - Add a section `### M4G GitHub Issues intake` with the `estimate`, `basis` and `not included` rows (the live checklist on a scratch repo; stalls), matching the M4R section's shape.
  - **Do not edit any existing estimate or actual.**
- **Roadmap:** add `### M4G — GitHub Issues intake`. One paragraph: what it is, that it reuses the M4L patterns, and the links to the spec and plan. Status: planned, not built.

### 3.4 Checks before committing

Run from the repo root:

```bash
# 1. Docs only: nothing outside docs/superpowers/ changed
git diff --name-only main... | grep -v '^docs/superpowers/' && echo "FAIL: non-docs change" || echo ok
# 2. Every relative link in the touched files resolves
for f in $(git diff --name-only main... -- '*.md'); do
  grep -oE '\]\(([^)#]+)' "$f" | sed 's/](//' | grep -v '^http' | while read -r l; do
    [ -e "$(dirname "$f")/$l" ] || echo "BROKEN in $f: $l"; done; done
# 3. Task count matches the ledger row (15)
grep -cE '^##+ Task [0-9]+' docs/superpowers/plans/2026-10-07-switchboard-m4g-github-issues-intake.md
# 4. No link to the recovered-drafts directory, which is not on main
grep -rn 'plans/followups/' docs/superpowers/ && echo "FAIL" || echo ok
# 5. Every G1..G20 and AC1..AC10 appears in the spec; the plan's self-review maps every AC
```

`uv run pytest -q` and `uv run ruff check .` don't apply, because no code or tests change and no test reads these docs (checked: nothing under `switchboard/tests` references `docs/superpowers/`). Run them once anyway and report the result, so the reviewer sees a clean baseline.

Commit message: `docs(switchboard): M4G GitHub Issues intake spec and plan`, ending with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. If a PR is opened, its body ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.

## 4. Design content the documents must carry

### 4.1 Decision summary (from the draft; carry each one into the spec's G table)

| # | Pick |
|---|---|
| G1 | Open issues (not PRs) in an enabled repo with label `github_issues.label` (default `switchboard`) **and** assigned to the operator's login |
| G2 | `github_issues.operator_login`, defaulting to the gh login (`github_pr.gh_login`). It covers a bot gh account |
| G3 | Routing to the issue's own repo; `repos.yaml` `github_issues: true` plus a `github` slug is the allowlist |
| G4 | `gh api` subprocess through `GitHubAuth` and the existing runner, REST with `--include`; Core never holds the raw token |
| G5 | Poll every 60 s (15..3600) per repo: `GET /repos/{slug}/issues?state=open&labels=&assignee=&since=<cursor−5m>&sort=updated&direction=asc&per_page=50`, at most 4 pages; the cursor advances only on full success |
| G6 | Primary and secondary rate limits wait for the reset or `retry-after`; 5xx, timeout or junk back off ×2 up to 30 min; 401 or "Bad credentials" pauses until the `hosts.yml` fingerprint changes, with one notice; 404, 410 and 422 are definite refusals |
| G7 | `task_sources('github_issue', node_id)`; display `owner/repo#N`; `tasks.github_issue` |
| G8 | One delivery per issue, ever |
| G9 | Snapshot at admission: title, body, the newest 30 comments with login, association and (you)/(bot); Switchboard's own comments are left out; caps 20k body, 4k per comment, 30k total |
| G10 | `comments_from: collaborators` by default (OWNER, MEMBER, COLLABORATOR, plus the operator), with an "N omitted" note |
| G11 | HTML comments are removed from the body and comments (unclosed ones to the end of the text), with a note |
| G12 | Auto-start only when the newest `labeled` event for the label was made by `operator_login`; otherwise needs confirmation. Unreadable events or more than 3 pages fail closed |
| G13 | `github_issues.max_open: 3`, separate from Linear's |
| G14 | `agent_title` → `GitHub issue owner/repo#N`; the issue title travels only inside the fence; the task title is the cleaned title, at most 200 characters |
| G15 | Comments only: plan approved, PR opened (with draft and base≠default variants), stopped. No label or state edits; Switchboard never closes an issue |
| G16 | The PR body's first line is a Switchboard-written `Closes #N`, or `Refs #N` for a not-approved draft or `close_via_pr: false` |
| G17 | Exactly-once comments through a body marker and reconcile-before-retry; journal and backoff as M4L |
| G18 | Closing words: (a) the PR body is already neutralised, pinned by E2E; (b) a new `FreezeRefusal("github_refs")` for **every** delivery; (c) comments go through `neutralise` |
| G19 | Edited, closed, unassigned, unlabelled: a banner, never act. Transferred: detached |
| G20 | Milestone M4G; package `switchboard/github_issues/` (`models`, `api`, `brief`, `records`, `writeback`, `outbox`, `intake`); `web/github_issues_api.py`; `switchboard github issues status` |

### 4.2 Corrections to the draft against `main` (record these in the plan's "Spec points found inexact" section)

1. **Wave dependency bug.** Draft T4 (w1) uses `body.fenced`, but T5 (also w1) is the task that makes `body._fenced` public. **Move the rename to T1 (w0):** add a public `body.fenced` that wraps `_fenced` (do not delete `_fenced`; existing callers are left alone).
2. **The `github_refs` freeze placement.** Today the Linear check sits inside `if view.task.linear_id:` in `core_steps.py` (around lines 415–433, the M4L wave-1 7a fence). The GitHub check must sit **outside** that `if`, after the Linear check, so it runs for every delivery. The repo slug comes from `RepoConfig.github`. **Assumption to state in the spec:** when a repo has no `github` slug, every closing-keyword match counts as "other".
3. **Reuse, don't duplicate:**
   - `viewer_login` reuses `github_pr.gh_login`.
   - The `gh api` wrapper reuses the `_gh` and `gh_json_strict` patterns and the runner type from `workflow/github_pr.py`.
   - `GhUncertain` is the model for `Uncertain`.
4. **Migration number.** 11 is the next free number on `main`. Drafts for follow-ups 007 and 008 may also want 11. The plan says: "11, or the next free version when the build starts; the code wins."
5. **Commit trailer:** use `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>` (the draft already has this; M4L's `(1M context)` form is not used).
6. **Follow-up 011:** the build's docs task (T15) adds a line to 011 saying the GitHub part is done. **This docs PR doesn't touch 011.**

## 5. Tests

- **This PR:** no product tests. Verification is the §3.4 script (docs-only diff, links resolve, task count, no links to `plans/followups/`) plus a baseline `uv run pytest -q` / `uv run ruff check .` from `switchboard/`, reported as-is.
- **The plan the PR contains must be E2E-first, per AGENTS.md.** Its test strategy, which the reviewer checks in the written plan:
  - E2E scenarios on an `M4G World` that runs the real daemon in-process with `fake_gh` at the GitHub boundary:
    - intake
    - brief and injection
    - write-back and closing words
    - resilience
    - secrecy, through the M4S token-canary test
  - Each scenario writes a deterministic `tests/e2e/artifacts/m4g_*.e2e.json`, rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1` and run twice to show it is stable.
  - A browser flow `web-ui/e2e/m4g.spec.ts` with screenshots.
  - Unit tests only where AGENTS.md allows them: isolated pure modules (`api` classification, `brief`, `writeback`, regex), with **failure modes written down first**.
  - An opt-in live checklist (`-m live`) on a scratch repo, recording real output only.

## 6. Risks

| Risk | Mitigation |
|---|---|
| The draft drifted from `main` (written against an older tree) | §1 lists what was checked at `67fa3c9`; the plan carries a "code wins" rule and the §4.2 corrections |
| The docs overclaim (read as built) | The status in every touched file says "planned (M4G) … not built"; the roadmap section has no "As built" |
| Broken links to the recovered-drafts directory, which isn't on `main` | §3.4 check 4; cite the commit hash as text, never as a link |
| The plan is too thin for unattended builders (the draft is lighter than M4L) | Depth target is the M4R plan's: per-task interfaces, named failing tests, code blocks for the key types |
| The ledger total is recomputed wrong, or an existing estimate is edited | Only add a row and a section, and recompute the total row; never touch existing estimate or actual cells (skill rule) |
| The migration number collides with another follow-up's plan | State "11 or next free; code wins" |
| Wrong attribution of the source run | Cite `r_7f189661946b` as the brief names it, and the recovered draft by commit and task id, both as text |
| Contradicting the operator's open choices | Keep the six open questions in the spec with the recommended picks marked; don't present them as settled |
