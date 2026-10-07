<!-- Recovered draft. A Switchboard plan-mode run wrote this to its worktree's .switchboard/plan.md; the worktree was removed, and the text was recovered from the run's final message. Not reviewed. -->

# Brainstorm + plan followup 003: self-improvement

Task t_66445270f4ad · done

# Follow-up 003 (self-improvement): design and implementation plan

I didn't write any file. You asked me mid-task to stay strictly read-only and put everything in this answer, so no `.switchboard/` plan file exists. Nothing in the worktree changed and nothing was committed. Everything below rests on reading the code; no tests or commands were run.

**Path:** architectural. This adds signal mining, a proposal inbox, a new workflow kind and changes to publication and gating. Per the brainstorming skill that means a spec followed by a plan. Both are below and are meant to be saved later as `docs/superpowers/specs/<date>-switchboard-msi-self-improvement-design.md` and `docs/superpowers/plans/<date>-switchboard-msi-self-improvement.md`.

---

## Part 1: Design

### 1.1 What you asked for, and what I assumed

**From 003:**
- Switchboard improves its own repo using its own pipeline.
- Ideas come from recorded evidence, not from an agent's opinion.
- Each proposal carries its evidence, expected gain, size and risk.
- Proposals appear on the dashboard and as follow-up drafts. Nothing starts on its own.
- One tap starts a normal delivery with the plan gate. Sensitive areas need an extra confirmation.
- A self-delivery never runs on the instance it changes, and you always merge.
- Self PRs carry the `self-improvement` label.
- After a shipped improvement, a later pass checks whether the signal moved.

**My assumptions:**
- A1. `harness-app` gets registered in `repos.yaml` with a new `self_hosted: true` flag. At most one repo may have it.
- A2. The pass runs both on demand and weekly. A weekly pass that finds nothing over threshold spends no agent quota.
- A3. At most 3 proposals per pass and 10 undecided at once. At most 1 self-delivery active at a time.
- A4. You approve proposals on the dashboard. Telegram gets one summary with a link. The orchestrator can never approve (only you can).
- A5. The stricter self-PR review uses the existing per-repo `review.checklist`, pointing at a new checklist file. There is no new reviewer persona.
- A6. Switchboard doesn't track merges today. It learns that a self-PR merged by polling `gh pr view` during the next pass.
- A7. "Records it in the ledger" means a Core table plus a dashboard page and a Markdown export. Core doesn't commit to `docs/superpowers/ledger.md` itself; the export goes into the next docs delivery.

### 1.2 The problem in code terms

Most of the evidence is already in Core's SQLite:

| 003 source | Where it lives today |
| --- | --- |
| Correction cycles, retries, rebuilds | `workflows.cycles_used`, `rebuilds_used`, `workflow_steps.output_retries` |
| Slow steps, capacity waits | `workflow_steps` (`started_at`, `finished_at`, the `waiting_capacity` state) and `events` |
| Stalls | `stalls` (cause, outcome), `run_heartbeats` |
| Cost and time | `run_usage`, `task_budgets`, `budget_extensions` |
| Operator friction | `workflow_questions`: `request_changes` with feedback, `manual` (take over), `cancel`; plan versions in `step_outputs`; run `questions` answered the same way more than once |
| Failures | failure questions' `error_kind`, `hook_runs.outcome`, `validation_receipts` (fail then pass on the same candidate means a flaky test) |
| Review findings | `verdicts.packets_json` (severity, file, summary; there is **no category field**) |
| Research radar, backlog | `docs/superpowers/research/radar.md` and `followups/*.md` status lines in the self repo |

Three things are missing:
1. Nothing turns those rows into ranked, cited signals.
2. Nothing stores proposals, lets you act on them, or remembers that you dismissed one.
3. Self-hosting has no guard rails:
   - The gated paths are a hard-coded list (`gitops.py:635–690`), so the daemon's deploy and config files aren't gated.
   - PRs have no labels (`github_pr.create_pr` has no `--label`).
   - Nothing records which daemon build ran a workflow, which a before/after comparison needs.

### 1.3 Options

| | Approach | For | Against |
| --- | --- | --- | --- |
| A | **Agent-led:** a periodic agent reads a database dump and writes proposals | cheapest to build | it's opinion, not evidence; agent-written text in the DB can steer it; no way to measure whether anything moved |
| **B (recommended)** | **Fixed detectors, then an agent drafts:** plain-Python detectors (no LLM) compute signals with counts and row references, then a read-only Improver agent turns the strongest ones into proposals that **must cite signal ids**, and Core verifies the citations | evidence comes first and can be measured, since each detector is reused to check the outcome; the agent adds diagnosis and sizing by reading the code | more to build: a new workflow kind and the detectors |
| C | **Detectors with template text, no LLM** | the safest option | shallow proposals ("correction cycles are high") with no diagnosis or size estimate |

**Why B:** it follows Switchboard's own rule that Core decides and agents only propose. The detector that found a problem is the same function that later checks whether the fix worked. C falls out of B for free: when the agent is unavailable, the pass still shows the bare signals.

**Delivery side:** reuse the existing `deliver` workflow unchanged, through a new intake source. A separate pipeline for self work would only add risk.

### 1.4 Architecture

```text
 tick (weekly) / "Run pass" / CLI
        │
        ▼
 workflow kind "improve" (read-only, on the self repo)
   ├─ improve_mine     (Core step) ─ detectors → improvement_signals rows
   │                                  outcome check of shipped proposals
   │                                  nothing over threshold → finish "quiet", no agent run
   ├─ improve_propose  (agent step, Improver persona, read-only profile)
   │       input: signal digest (Core numbers, Core labels; agent-written snippets fenced)
   │       output: proposals-1.json
   └─ Core check: schema, each proposal cites ≥1 existing signal id, counts quoted
                  match, at most N → proposals rows → Telegram summary
        │
        ▼
 Improvement inbox (dashboard)  ── Deliver │ Save as follow-up │ Dismiss (reason)
        │ Deliver (you only; a second confirmation if sensitive)
        ▼
 ImprovementSource → admit_delivery(self repo) → normal deliver workflow:
   plan gate → build → freeze (gated_paths on the self repo → agent-config gate with its label)
   → validate (offline sandbox) → review (stricter checklist) → publish: push, PR, label op
        │ you merge, you redeploy
        ▼
 next pass: gh pr view → merged_at; the window starts at the first daemon start after the merge
   (daemon_build) → recompute the cited detector → proposal_outcomes: moved/not_moved/regressed/insufficient
```

### 1.5 Components

**1. Detectors** (`switchboard/improve/signals.py`, pure, no LLM)
- Each detector is a function `(conn, window, scope) -> list[Signal]`.
- A `Signal` has: `detector`, `scope` (repo, persona, step kind or path area), `value`, `baseline`, `count`, `sample_size`, `refs` (up to 20 row ids), `fingerprint` (a hash of detector and scope) and `summary_plain`. The summary is a Core template with no agent text.
- v1 detectors:
  - `correction_cycles`
  - `slow_steps` (above 2× the step kind's median over 30 days)
  - `stall_causes`
  - `capacity_wait`
  - `output_retries`
  - `plan_changes` (`request_changes` plus operator-edited plan versions)
  - `cancels_takeovers`
  - `repeated_answers` (the same answer text to similar run questions three or more times)
  - `failure_kinds`
  - `hook_failures`
  - `flaky_checks`
  - `review_findings_by_area`: grouped by top-level path and severity, because verdicts have no category field
  - `radar_items` and `backlog_ready`: read with `git show` at the self repo's trusted default-branch commit, treated as data
- Thresholds and a minimum sample size (for example 5 workflows) come from config. Below the minimum there is no signal.
- I've written the queries so follow-up 001's work report can import them later.

**2. Workflow kind `improve`** (`workflow/improve/`)
- It plugs into `KINDS`, `KIND_STEPS`, `FAILURE_ACTIONS` (`retry_step`, `cancel`), `PERSONA_SLOTS` and `STEP_LABELS`, the same way `review_stack` does.
- It's read-only: no candidate, no publication, no gate.
- Python executor only in v1.
- The Improver persona is seeded like the Planner:
  - read-only role, the model API as its only way out;
  - it reads the repo to estimate size and find files;
  - prompt `improve-v1.md`, output schema `proposals-1.json`.
- Each proposal has:
  - `title`, `problem`;
  - `evidence`: a list of `{signal_id, quoted_count}`;
  - `expected_gain`: the detector and target direction, used later for the outcome check;
  - `size`: S, M or L;
  - `risk`: low, med or high, with a reason;
  - `areas`: predicted paths;
  - `draft_markdown`: the follow-up file body.
- Core refuses an output if any proposal:
  - cites a missing signal;
  - quotes a count that doesn't match;
  - names a gain detector that isn't one of its cited signals;
  - or the output has more than `max_proposals` proposals.
- A refused output gets a retry, then a failure question, like M4's output follow-ups.
- Before calling the agent, Core drops signals whose fingerprint matches an open, delivering or recently dismissed proposal.

**3. Proposal store** (migration 11, additive)
- `improvement_passes`: id, workflow_id, trigger (`schedule`, `operator` or `cli`), window, signal count, status, timestamps.
- `improvement_signals`: pass_id, detector, scope, value, baseline, count, sample_size, `refs_json`, fingerprint.
- `proposals`: id, pass_id, title, `body_json`, `evidence_json`, `gain_json`, size, risk, `areas_json`, `sensitive_json`, fingerprint, status, `decided_by`, `decided_at`, `dismiss_reason`, `suppress_until`, task_id, pr_url, merged_at.
  - Status moves from `proposed` to one of `delivering`, `queued_followup`, `dismissed` or `expired`; a `delivering` proposal ends as `shipped`, `failed` or `closed`.
- `proposal_outcomes`: proposal_id, detector, scope, before and after values, before and after samples, window bounds, `build_exact` (0/1), verdict, `checked_at`.
- `workflows.daemon_build` (nullable): the daemon's version plus its build SHA.

**4. Proposal actions** (Core transitions, user-only, refused for the orchestrator in Core)
- **Deliver:**
  - It requires `self_hosted` and fewer than `max_active_deliveries` open.
  - If `sensitive_json` isn't empty, the request must also carry `confirm_sensitive: true`. The UI shows a second tap naming the areas.
  - `sensitive_json` is computed by Core, not the agent: the proposal's `areas` are matched against the self repo's `gated_paths`, plus the fixed list for sandbox, git pinning, auth, publication and the agent-config gate.
  - It then calls `admit_delivery(start=True)` with the brief from `ImprovementSource.capture` (source `improvement`, `external_ref` set to the proposal id). The brief holds the proposal text fenced as agent-written plus Core's evidence table.
  - From there it's the normal plan gate.
- **Save as follow-up:** the proposal goes to `queued_followup`. **File follow-ups** opens one docs-only delivery that adds every queued draft as `docs/superpowers/followups/NNN-*.md` with its index row, plus the improvement ledger export.
- **Dismiss:** requires a reason. The fingerprint is suppressed for `suppress_days` (default 28).

**5. Guard rails for self-hosting**
- **Gated paths per repo:** `RepoConfig.gated_paths: [{glob, label}]` extends `_is_agent_config` for that repo. The candidate's measurement already records `agent_config_paths`, so the existing agent-config gate asks, and its body names the label ("self-hosting: deploy files").
  - Defaults set for the self repo:
    - `switchboard/deploy/**`, `switchboard/config.example/**`, `**/sudoers*`
    - `switchboard/src/switchboard/{security,egress}/**`
    - `runtimes/{sandbox,egress,home_confine,env}.py`
    - `workflow/{publication,exfil_scan,gitops,github_pr}.py`
    - `core/{hook_guard,repo_guard,mcp_pins}.py`, `web/auth.py`
    - the self-review checklist file
  - This enforces after the fact what the "extra confirmation" predicted beforehand. The measured paths decide, not the proposal's claim.
- **Never on the live instance:**
  - Switchboard never merges, deploys or runs code from a worktree outside the offline validation sandbox, which is already the case.
  - New doctor line `self-hosting`. It fails if the self repo's clone path, or any worktree under it, contains or is the daemon's installed package (`switchboard.__file__`) or its state dir. It warns if `gated_paths` doesn't cover `switchboard/deploy/`, if no labels are set or if no review checklist is set.
- **Label:** `PublishConfig.labels: list[str]`.
  - Publication gets a journaled `label` op after the `pr` op: `gh label create <l> --force`, then `gh pr edit --add-label`.
  - It uses a unique `op_key`, so a retry or crash adds the label once.
  - It's **non-fatal**: a failure sends a notice, and the PR still counts as delivered.
- **Review:** the self repo's `review.checklist` points at `docs/superpowers/self-review-checklist.md` (the M4S/M4R final-review focus areas).
- **Priority:** a self-delivery is admitted at the back of the queue.

**6. Close the loop**
- `daemon_build` is stamped at admission. A `daemon.started` event records the version and build SHA.
- The build SHA comes from a `BUILD_SHA` file that the deploy script writes, or from `SWITCHBOARD_BUILD_SHA`.
- For each shipped proposal, `improve_mine`:
  1. calls `view_pr` and stores `merged_at`;
  2. finds the first daemon start after the merge whose build SHA has the merge commit as an ancestor. If the SHA is unknown it uses the first start after `merged_at` and sets `build_exact=0`;
  3. once `settle_days` have passed and the minimum sample is reached, recomputes the cited detector over the same scope, before and after;
  4. records `moved`, `not_moved`, `regressed` or `insufficient_data`.
- Outcomes go into the next Improver input, so "not moved" can lead to a new proposal.
- The **Improvement ledger** page and `switchboard improve ledger --markdown` export them.

**7. Interfaces**
- **CLI:** `switchboard improve run | list | show <id> | ledger [--markdown]`
- **API:** `POST /api/improvement/passes`; `GET` passes and proposals; `POST /api/proposals/<id>/{deliver,followup,dismiss}`
- **Dashboard:**
  - Improvement inbox: each proposal card has an evidence table that links to tasks and runs, and agent text is marked `[agent-written]`.
  - an Overview card, a Settings section and the ledger page.
- **Telegram:** one message per pass with proposals ("3 improvement proposals" plus a link). Nothing is sent for a quiet pass.

### 1.6 Errors and security

- **Prompt injection through evidence.** Review summaries and question text are written by agents.
  - The Improver sees them only fenced and bounded, and holds the same Rule-of-Two position as the Planner.
  - A forged proposal still has to pass:
    - Core's citation check;
    - the `sensitive` confirmation, computed by Core;
    - the plan gate;
    - the measured gated-path gate;
    - the independent review;
    - your merge.
  - An entry for the role is added to the Rule-of-Two evaluator.
- **Quota.** A quiet pass makes no agent call. At most one pass is open at a time. Self-deliveries are capped.
- **Pass failure.** The usual failure question with `retry_step` or `cancel`. The detector step is deterministic and safe to re-run, since signals are keyed by pass.
- **Crash between PR and label.** The publication journal adopts the PR, and the label op runs once.

### 1.7 Acceptance criteria

1. A pass over a quiet history records zero signals, starts no agent run, shows one line on the dashboard and sends nothing to Telegram.
2. A pass over a seeded history yields at most `max_proposals` proposals. Each cites signal ids that exist, with matching counts.
3. A forged citation or count gets a retry, then a failure question. No proposal row is stored.
4. Deliver opens a task with source `improvement` on the self repo, and it stops at the plan gate. Nothing starts without that tap.
5. A proposal whose areas are sensitive can't be delivered without `confirm_sensitive`. A candidate touching any `gated_paths` path raises the agent-config gate with its label, even if the proposal didn't predict it.
6. A self-PR is opened once, with the `self-improvement` label. A crash after the PR adds the label exactly once.
7. The orchestrator's attempt to approve or dismiss a proposal is refused in Core.
8. A dismissed fingerprint isn't proposed again within `suppress_days`.
9. A shipped and merged proposal gets an outcome once the settle conditions are met. It records `insufficient_data` below the minimum sample.
10. Doctor's `self-hosting` line fails when the self repo's clone contains the daemon install.
11. Every existing E2E artifact stays byte-identical, and repos without `self_hosted`, `gated_paths` or `labels` behave exactly as before.

---

## Part 2: Implementation plan (milestone "MSI", 15 tasks, 5 waves)

**Conventions for every task:**
- E2E-first in `tests/e2e/`, with a new world in `msi_harness.py`. Each scenario writes `tests/e2e/artifacts/msi_*.e2e.json`.
- Isolated tests only for the detectors, and only after their failure modes are written down (AGENTS.md).
- Shared-file edits are fenced `# MSI Task <n>`.
- Per-agent checks: own tests, the touched suites, E2E and `uv run ruff check .`. The full suite runs once per wave.
- **Migration number 11**, renumbered if 007–010 land first. Never renumber an applied migration.

### Wave 0
**T1. Spec and failure modes (docs only)**
- Save Part 1 as the spec.
- Write the detector failure-mode list:
  - empty windows and small samples;
  - clock skew and naive timestamps;
  - NULL `finished_at`;
  - re-run steps double-counted;
  - cancelled workflows skewing medians;
  - agent text in a summary;
  - path case and rename tricks in `review_findings_by_area`;
  - a missing radar file.
- Set 003 to `planned (MSI)` and update the README index. Add a ledger estimate line.

### Wave 1 (parallel)
**T2. Migration 11 and records.** Files: `core/migrations.py`, new `improve/records.py`.
- The four tables and `workflows.daemon_build`.
- Typed read models.
- Status transitions with compare-and-set in `core.tx()`.
- Tests: the existing migration tests extended (upgrade from 10, re-run is a no-op).

**T3. Config.** Files: `config.py`, `config.example/{switchboard.yaml,repos.yaml}`.
- `ImprovementSettings`: `enabled`, `schedule` (off or weekly, plus weekday and hour), `max_proposals=3`, `max_open=10`, `max_active_deliveries=1`, `window_days=30`, `min_samples=5`, `settle_days=14`, `suppress_days=28`, and per-detector thresholds.
- `RepoConfig.self_hosted` and `gated_paths`; `PublishConfig.labels`.
- Validation:
  - at most one repo may be `self_hosted`;
  - globs must be relative with no `..`;
  - label names must match `^[\w .:-]{1,50}$`.
- E2E: a config with two self repos refuses startup with the reason.

**T4. MSI E2E world.** Files: `tests/e2e/msi_harness.py`, `test_msi_harness_smoke.py`.
- Extends the M4 world with a history seeder. Real deliveries are driven through fake runtimes for the friction and correction cases. Direct inserts are allowed only for timing data, and they're marked as such.
- Fake gh supports `label create` and `pr edit --add-label` and records the calls.

### Wave 2 (parallel; depends on T2–T4)
**T5. Detectors.** File: `improve/signals.py`.
- The detectors from §1.5 item 1, with fingerprints and a deterministic sort.
- Isolated tests that cover the T1 failure list, plus E2E `msi_signals` with an artifact of every signal over the seeded history.

**T6. Gated paths per repo.** Files: `workflow/gitops.py` (`_is_agent_config` takes the repo's extra globs), the candidate measurement call site, `workflow/body.py` (shows the label).
- E2E `msi_gated_paths`:
  - a self repo candidate touching `switchboard/deploy/x.sh` raises the gate with its label;
  - the same diff on a non-self repo doesn't;
  - case and symlink variants are caught.

**T7. Label publication op.** Files: `workflow/github_pr.py` (`add_labels`), `workflow/publication.py` (`label` op after `pr`; non-fatal; notice on failure).
- E2E:
  - `msi_label`;
  - `msi_label_crash`: crash after the `pr` op, then restart; one PR, label added once;
  - a label failure still counts as delivered.

**T8. Daemon build stamp.** Files: `app.py` (`daemon.started` event), `workflow/intake.py` (stamp at admission), `deploy/` install script (writes `BUILD_SHA`), deploy README.
- E2E: a workflow carries the build; a missing build file gives the version only.

### Wave 3 (depends on T5, T8)
**T9. `improve` workflow kind.** Files:
- `workflow/improve/{kind.py,steps.py,check.py}`
- `workflow/kinds.py` (registration, fenced)
- `workflow/prompts/improve-v1.md`
- `workflow/schemas/proposals-1.json`
- `personas_seed.yaml` (Improver)
- `security/rule_of_two.py` (role entry)

Behaviour: mine, then the quiet finish or the propose step, then the citation check and storage.

E2E scenarios:
- `msi_pass_quiet`
- `msi_pass_proposals`
- `msi_evidence_forgery` (bad id, bad count, too many proposals)
- `msi_pass_suppressed` (an already-covered fingerprint is skipped)
- `msi_pass_failure` (the agent fails, then a failure question with retry)

**T10. Triggers.** Files: `app.py` tick (a due weekly pass; at most one open), new `improve_cli.py` plus a `cli.py` entry, `web/improve_api.py`.
- E2E `msi_schedule`: the frozen clock crosses the weekly slot and starts exactly one pass; a restart doesn't start a duplicate.
- CLI `run` and `list` driven through `run_cli`.

### Wave 4 (depends on T6, T7, T9)
**T11. Proposal actions and ImprovementSource.** Files: `improve/actions.py`, `improve/intake.py` (a registered `IntakeSource` with empty `secret_envs`), `web/improve_api.py`, `orchestrator/tools.py` (no new tool; a Core-level refusal test).

E2E scenarios:
- `msi_deliver` (plan gate, then the full flow, then a labelled PR)
- `msi_sensitive` (refused without the confirmation, accepted with it)
- `msi_dismiss_suppress`
- `msi_caps` (`max_open` and `max_active_deliveries`)
- `msi_orchestrator_refused`
- `msi_followups_file` (one docs-only delivery that holds every queued draft and the ledger export)

**T12. Dashboard and Telegram.** Files:
- `web-ui/src/pages/Improvement.tsx`, `ImprovementLedger.tsx`
- an Overview card and a Settings section
- `channels/render.py` (the pass summary)

Tests: dashboard tests, plus a browser flow at phone width (inbox, then a proposal, then Deliver with the sensitive second tap). The Telegram message rendering goes into the `msi_pass_proposals` artifact.

**T13. Close the loop.** Files: `improve/outcomes.py`, called from `improve_mine`; ledger export.
- E2E `msi_close_loop`:
  - merged, with post-window workflows on a new build: `moved`;
  - too few samples: `insufficient_data`;
  - no build SHA: `build_exact=0`;
  - a PR closed without merge: proposal `closed`, no outcome.

### Wave 5
**T14. Doctor and docs.** Files: `doctor.py` (the `self-hosting` line), `switchboard/README.md`, deploy README (a sample self repo `repos.yaml`, `BUILD_SHA`), HOW-IT-WORKS (a new section), the new `docs/superpowers/self-review-checklist.md`, followups README, and a note on 009 ("now a lane inside MSI").
- Tests: doctor E2E for pass, warn and fail; the existing `test_docs_*` tests.

**T15. Gate and final security review**
- Full suite; all old artifacts byte-identical; ruff.
- A security review focused on:
  - injection from evidence through to a sensitive change;
  - gaps in the citation check;
  - gated-path bypasses (case, symlink, rename, submodule);
  - the label op running with the gh token;
  - quota abuse through the schedule;
  - orchestrator refusal.
- Fix what it finds, write the execution record and add ledger actuals.

**Estimate for the ledger:** 15 tasks, 5 waves. By the ledger's rate (about 10–16 min per task), that's roughly 3–4 h active.

**Dependencies:** T1 → {T2, T3, T4} → {T5, T6, T7, T8} → {T9 (T5, T8), T10 (T9)} → {T11, T12, T13} → {T14, T15}.

---

## Risks

1. **Thin data.** A solo operator produces few workflows, so many detectors will sit below `min_samples` for weeks. That's acceptable, because quiet passes cost nothing.
2. **Noisy before/after.** Outcome checks have no controls, so the verdicts are hints, not proof. They are labelled "observed" and later cite 008 eval deltas where those exist.
3. **The gated-paths list goes stale** as the code moves. Doctor warns on missing deploy coverage, but source-area globs need upkeep, which is a good job for 004's docs-drift check.
4. **Label op permissions:** `gh label create` needs write access. It's non-fatal by design.
5. **Migration number collision** with 007–010. Follow the renumber rule.
6. **The LangGraph executor isn't supported for `improve` in v1.** It's pinned to python and doctor says so.

## Open questions (my default in brackets)

1. Weekly schedule on by default, or on request only? [weekly on; a quiet pass is free]
2. Caps: 3 per pass, 10 open, 1 active self-delivery? [yes]
3. Is the sensitive-area list in §1.5 item 5 complete? Should `orchestrator/` and `channels/telegram*` be added? [I'd add both]
4. A dedicated stricter reviewer persona, or the checklist file only? [checklist only]
5. Should review findings get a `category` field (a `verdict-2` schema) so that "finding classes" are real classes, not path areas? [later; path areas in v1]
6. Should Core ever write the ledger and follow-up files itself, or always through a docs delivery? [always a delivery]
7. Can approval happen from Telegram buttons, or only on the dashboard? [dashboard only in v1]
8. Order against 001/009: build MSI standalone, with 009's path allowlist added later as a proposal "lane"? [yes; MSI doesn't block on 001 and shares its detector queries with it]
