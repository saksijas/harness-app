# INFRA-418 notes: adopting the agent-centered Harness design spec

The orphaned branch `codex/agent-centered-design` held one operator-authored
commit, `55cb69a5` ("docs: redesign Harness around agent-led work and
resumable operations", 2026-09-12, 16 files, +1023/-198). `origin/main`
contained none of its files and no merged pull request covered it, so closing
it with evidence was not available: the supported disposition was to
integrate it. This page records what was adopted, what was corrected on
adoption, what is a dated snapshot, and what is left for the operator.

The design authority in the adopted documents is the operator's and is
unchanged. Nothing here softens or re-argues it; the one amendment recorded
below ("Operator amendment on adoption") is the operator's own decision,
recorded here, not authored here.

## What was adopted

* `docs/superpowers/specs/2026-09-12-agent-centered-harness-contract.md` —
  the v2 contract, the controlling **target design** for new Harness work.
* `docs/superpowers/plans/2026-09-12-agent-centered-harness-migration.md` —
  phases M0–M5 and the complete 2026-09-12 Linear disposition.
* `docs/superpowers/plans/2026-09-12-harness-implementation-refactoring-audit.md` —
  refactoring opportunities R1–R8, pinned to main `f8f44c9370fbbd`.
* `docs/superpowers/plans/2026-09-12-design-publication.md` and
  `docs/superpowers/plans/2026-09-12-linear-plan-alignment.json`.
* Rewrites of `README.md`, `docs/README.md`,
  `docs/superpowers/plans/README.md` and the three 2026-09-06 workstream
  plans; "Historical specification — target superseded 2026-09-12" banners on
  the three predecessor specs, including the v1 canonical contract.

`origin/main` was merged into the branch before adoption (merge commit on top
of `e2075d4e`), 110 commits (`git rev-list --count 55cb69a5..e2075d4e`), with
no textual conflict. Both of main's
post-09-12 additions to the rewritten files survive the merge intact and were
re-verified by hand: the display-title-drift paragraph plus the `duo-check`
step and runbook link in `README.md` (`b33cca37`), and the
`administrative-wake-delivery` runbook entry in `docs/README.md`
(`2deb2705`). The branch's rewrites touch different regions of both files, so
nothing main added was dropped or contradicted.

## Corrected on adoption

1. `docs/superpowers/specs/2026-09-12-agent-centered-harness-contract.md`,
   "Sessions, resources and custody" (now line 149).
   Old: "configured pressure thresholds and the existing configurable 6 GiB
   emergency group ceiling".
   New at adoption: "configured pressure thresholds and the existing
   configurable light/heavy descendant-tree RSS classification bounds".
   Correction 471bc888 split that sentence further so the bounds are
   described as labeling evidence, not enforcement — see "Delta 910725f2 ->
   this head" below.
   No 6 GiB ceiling exists, and none existed at the `f8f44c9370fbbd`
   snapshot either. `VerificationClassification`
   (`src/hermes_orchestrator/config.py:505`) configures `light_rss_gib`
   (default 1.0), `light_process_cap` (8) and `heavy_rss_gib` (default 2.0);
   `ResourcePolicy` (`src/hermes_orchestrator/config.py:473`) configures the
   yellow/red memory, disk and swap pressure thresholds already named in the
   same sentence — this page previously misnamed that class by joining
   "Resource" and "Thresholds", a name that has never existed in this file;
   corrected by 471bc888. Nothing in the package enforces a group ceiling at
   6 GiB.
   The same phrase survives verbatim in
   `docs/superpowers/plans/2026-09-12-linear-plan-alignment.json` (line 227,
   INFRA-296 scope); that file is an unedited record of what was published to
   Linear on 2026-09-12 and was deliberately left alone.
2. `docs/superpowers/plans/2026-09-12-design-publication.md`,
   "Repository changes and limits" (now lines 32–34).
   Old: "The documentation changes live on `codex/agent-centered-design` in an
   isolated state-root worktree. They are not merged into main or deployed
   merely by publishing the Linear plan."
   New: the same sentence stating that they were authored there and adopted
   into main on 2026-09-21 under INFRA-418, and that adopting them deploys no
   runtime change. The old wording became false at adoption.

No other present-tense statement of runtime fact in the 16 files was found to
be false. Checks that passed unchanged:

* `ThroughputPolicy.max_slices` (`src/hermes_orchestrator/config.py:575`) is
  `default=6, ge=1, le=6`, matching both the contract's "Six is the default
  sub-agent ceiling" and the PR2 plan's "The six-Slice setting is the
  default ceiling" — both reworded by the operator amendment below and by
  correction 910725f2; this bullet previously quoted the pre-amendment
  wording as current, which correction 471bc888 fixes.
* "Managed worktrees belong under the configured state root" — INFRA-298 is
  merged and state-root allocation is in force.
* "The existing INFRA-314/316/317 transitions remain narrow incident bridges"
  — `legacy_wake_requeue.py`, `PendingWakeAdmissions` and
  `completed_turn_stall.py` are all present and still bounded.
* Every file path and every symbol named in the audit (`build_merge_flow`,
  `owner_endpoint_available`, `_owner_endpoint_blocked_reason`,
  `bound_seat_at_explained`, `durable_lead_cwds`, `_work_context`,
  `graph_snapshot`, `select_dispatch`, `find_fresh`, `validate_for_tree`,
  `WorkClaims`, `WorkerBindings`, the three Verdict helpers, and the rest)
  still resolves on 2026-09-21 main.
* Every relative link and heading anchor in all 16 files resolves, and
  `2026-09-12-linear-plan-alignment.json` parses.

## What is a 2026-09-12 snapshot

* **The audit's measurements and line numbers.** It pins itself to remote
  main `f8f44c9370fbbd` and its numbers are exact for that commit (151 Python
  files under `src/`; `cli.py` 14,800 lines; `cells.py` 5,809; `reviews.py`
  5,699; `codex_merger.py` 5,280; `merger_turns.py` 3,983). On this tree at
  `dbeb336c` (2026-09-22, after correction 471bc888's origin/main merge)
  those are 196 files; `cli.py` 24,578; `cells.py` 7,014; `reviews.py`
  13,973; `codex_merger.py` 8,400; `merger_turns.py` 5,921. The symbols
  still exist; the line numbers no longer point at them. Revalidate against
  the then-current commit before acting on R1–R8, as the plan's
  "Implementation discipline" section already requires.
* **`2026-09-12-linear-plan-alignment.json`.** A verbatim record of the
  directives published to Linear on 2026-09-12. Nothing was added to it and
  no Linear state was refreshed — this work had no Linear access.
* **The migration plan's 28-issue disposition table.** It is a 2026-09-12
  snapshot of open work, not current status. Of the issues it lists as open,
  INFRA-280, 284, 288, 293, 296, 298, 313, 314, 315, 316, 317, 318 and 319
  have since landed on main. The table states that rows are planning
  dispositions and not statuses; it was not rewritten here, because issue
  state belongs to Linear and to the work graph, not to this document.

## What has landed since that moves toward v2

Each item below was verified by reading both the v2 text and the landed
change; issues whose link could not be verified from source are not named.

* **INFRA-318** (`docs/infra-318-owner-only-admission.md`, the owner-only
  branch in `codex_queue.py`) is the direct repair of audit R1. R1's
  consequence — "the system can correctly report that an owner start endpoint
  exists while still being unable to prove admission", with the September 12
  `admission_unprovable` result as its evidence — is exactly the blocker that
  document opens with. `owner_endpoint_available` still returns true for a
  start-only endpoint, but delivery now proves admission from the owner
  transcript instead of refusing, and refuses only when neither proof-capable
  surface exists. R1's composition gap is narrowed, not closed: the single
  typed owner adapter it asks for does not exist yet.
* **INFRA-393** (`runtime_adapters.py`, `docs/operations/roles-topology.md`)
  makes a runtime adapter one thing per runtime rather than per role, keyed by
  runtime alone after the operator's 2026-09-20 correction. That is the
  contract's Seat/Run split — a Seat is "not a provider task, pane, runtime
  process, or checkout", a Run "links provider session/turn, runtime/model" —
  and its rule that "provider-specific transport states remain adapter
  detail".
* **INFRA-404** (`docs/operations/candidate-queue.md`,
  `docs/infra-404-candidate-notes.md`) queues a candidate registered while the
  pull-request slot is occupied instead of refusing it. That is the
  contract's "an uncertain old publication should block only its exact
  conflicting Candidate/branch or resource, not every future review in a
  project", and its rule that a refusal must not be a permanently cached
  transient state.
* **INFRA-315** (`impact_testing.py`) is the impact-selected testing and
  SHA-bound verification reuse that the contract's "Evidence, validation and
  review" section and audit R8 both name by issue number.
* **INFRA-410** (`docs/infra-410-candidate-notes.md`) makes a project pause
  durable and distinct from idle, which is the pause boundary the contract's
  division-of-responsibility table requires deterministic enforcement to
  preserve.

## Pointers left for the operator's decision

Nothing on main names the superseded specs as an authority the new banners
contradict, but the following point at them and should be read with the
supersession in mind. **None was edited.** The three navigational indexes
that did need updating — `README.md`, `docs/README.md` and
`docs/superpowers/plans/README.md` — were already rewritten by the adopted
commit itself.

Runtime-loaded or source-embedded (do not change without an operator
decision; changing what a running role treats as authority is the operator's
call):

* `src/hermes_orchestrator/role_bindings.py:4` — module docstring cites
  `2026-09-06-role-runtime-experimentation-design.md` as its spec.
* `src/hermes_orchestrator/role_topology.py:8` — same spec.
* `src/hermes_orchestrator/role_packages.py:4` — same spec, section
  "Assignable role packages".
* `src/hermes_orchestrator/migrations/0067_candidate_attribution.sql:5` —
  same spec. A migration; its text is history and should not be rewritten.

Operator runbooks citing the v1 canonical contract. Every one of these cites
it for **vocabulary and the projection table**, which v2 explicitly preserves
("No completed issue title, existing command, table, roadmap node, Candidate
or historical evidence is renamed merely to adopt this vocabulary"), so none
is contradicted by the new banner. Listed for completeness:

* `docs/operations/remote-access.md:10` — Section 2 (Console). This file is
  generated by `render_runbook`; a regeneration carries the line forward.
* `docs/operations/photon.md:13` — Section 2 (Connectors).
* `docs/operations/work-graph.md:11` — Section 5 and Section 14.
* `docs/operations/verdict-skew-recover.md:9` — Section 3 and Section 5.
* `docs/operations/provider-caps.md:6` — Section 3 and Section 14.
* `docs/operations/packet-boundaries.md:8` — Section 5 and Section 6.
* `docs/operations/config-adoption.md:7` — Section 7.
* `docs/operations/role-runtime-switch.md:7` — Section 3 and Section 5.
* `docs/operations/channel-trust.md:11` — Section 3 and Section 7.
* `docs/operations/roles-topology.md:10-11` — Section 3 and Section 14.

One authority conflict, now resolved by the operator, between a landed
runtime prompt and the adopted contract:

* `prompts/claude-lead.md:102-103` (INFRA-407, landed 2026-09-20) instructs
  the Builder to "Use all your sub-agent slots (six by default) for
  parallelizable work, and orchestrate rather than doing single items
  directly while slots sit idle." The adopted v2 contract originally said
  six "is an existing configurable ceiling where applicable, never a target
  occupancy. Do not create fake work to use capacity", listed "Always fill a
  configured Slice ceiling" among its intentional deletions, and the
  adopted PR2 plan originally repeated that the six-Slice setting is "not a
  utilization target" — a genuine conflict with INFRA-407 at adoption. The
  clause is pinned by `tests/test_operating_model_prompts.py:33`
  (`BUILDER_CLAUSES`), so changing the prompt would mean changing that test
  too. The operator resolved the conflict the same day by amending the
  contract and PR2 plan instead (see "Operator amendment on adoption"
  below); the prompt and its test were left unchanged, so this is no
  longer an open conflict.

Not a pointer, despite the wording: `src/hermes_orchestrator/seat_packages.py:470`
and `tests/test_seat_packages.py:999` say "the one canonical contract". That is
`prompts/review-contract.md` / `docs/review-contract.md` (INFRA-304), a
different document from the 2026-09-08 canonical Harness contract. Neither is
affected by this adoption.

## Verification

* `git diff --stat origin/main...HEAD` touches only `README.md` and `docs/`.
  No file under `src/` or `tests/` was changed.
* Relative links and heading anchors in all 17 changed Markdown files
  resolve; `2026-09-12-linear-plan-alignment.json` parses.
* No repository test pins text that this branch rewrote. The tests that read
  checked-in documentation all read files this change does not touch:
  `tests/test_operating_model_prompts.py` (`prompts/*`,
  `docs/review-contract.md`), `tests/test_review_contract.py`
  (`docs/review-contract.md`), `tests/test_reviewer_seat_flip.py:1753`
  (`docs/operations/role-runtime-switch.md`), `tests/test_graph_lifecycle.py:10187`
  (`docs/graph-lifecycle-implementation.md`) and `tests/test_cli.py:14856`
  (`docs/roadmap/agent-orchestration.work-graph.json`).

## Operator amendment on adoption (2026-09-21)

The adopted text said "Six is an existing configurable ceiling where applicable, never a target
occupancy" and listed "Always fill a configured Slice ceiling" among its intentional deletions.
The INFRA-407 lead prompt (`prompts/claude-lead.md`, pinned by
`tests/test_operating_model_prompts.py`) says to use all six sub-agent slots for parallelizable
work. Asked which governs, the operator answered that six sub-agents is the ideal throughput and
approved amending the spec rather than the prompt. The contract now says six is the default
ceiling and the target occupancy whenever that much useful independent work exists, that idle
slots beside ready independent work are a fault, and that work is never invented or over-split to
reach it; the deletions-table row was reworded to match. The prompt and its test are unchanged,
so the runtime-loaded pointer listed above is no longer a conflict.

## Delta 910725f2 -> this head

Between the amendment commit above (`23e5665d`) and correction 910725f2, two files still
contradicted it: `docs/superpowers/plans/2026-09-06-pr2-controls-validation.md:11` was rewritten
from "The six-Slice setting is a configurable ceiling where applicable, not a utilization target or
acceptance assertion" to "The six-Slice setting is the default ceiling and the target occupancy
whenever that much useful independent work exists; idle Slices beside ready independent work are a
fault. It is not an acceptance assertion, and work is never invented or split finer than its
integration cost justifies to reach it."; and
`docs/superpowers/plans/2026-09-12-agent-centered-harness-migration.md:73` was rewritten from
"Preserve one heavy Node/TypeScript group, configurable thresholds and the existing emergency
ceiling" to name "the existing configurable light/heavy descendant-tree RSS classification bounds"
instead of the never-existent 6 GiB ceiling, matching the contract correction recorded above.
Neither edit was recorded on this page until now.

Correction 471bc888 (this delta) made five further fixes, none of which change runtime behaviour:

1. **Coverage.** `docs/superpowers/plans/README.md:6` and `docs/README.md:12` claimed "every open
   Agent Orchestration issue" / "all 28 open issues"; both were false — the 2026-09-12 disposition
   table is a dated snapshot, not current coverage. Both now state the true, dated coverage: 28
   issues were open on 2026-09-12, of which 5 (INFRA-241, INFRA-253, INFRA-275, INFRA-281,
   INFRA-282) are still open of the project's 53 open issues as of 2026-09-22.
2. **Naming.** This page misnamed `ResourcePolicy` (`src/hermes_orchestrator/config.py:473`) by
   joining "Resource" and "Thresholds", a name that has never existed in `config.py`. Corrected in
   "Corrected on adoption" item 1 above.
3. **Counts and line references.** The origin/main merge-commit count was stated as "111 commits";
   it is 110 (`git rev-list --count 55cb69a5..e2075d4e`). The audit-measurements bullet under "What
   is a 2026-09-12 snapshot" gave only five of the six 2026-09-21 numbers (the file count plus four
   module line counts, dropping `merger_turns.py`); it now gives all six, recomputed on this tree at
   `dbeb336c` (2026-09-22). `docs/superpowers/specs/2026-09-12-agent-centered-harness-contract.md`'s
   "Sessions, resources and custody" section was cited as "now line 147"; it is line 149. Five other
   file:line references had drifted with the intervening origin/main merges and are corrected
   above: `prompts/claude-lead.md:90-92` -> `:102-103`,
   `tests/test_operating_model_prompts.py:34-35` -> `:33`,
   `src/hermes_orchestrator/seat_packages.py:425` -> `:470`,
   `tests/test_reviewer_seat_flip.py:1586` -> `:1753`, and `tests/test_cli.py:13836` -> `:14856`.
4. **Self-description.** The opening paragraph's "Nothing here softens or re-argues [the operator's
   design authority]" sat directly above a section that itself amends the design; it now excepts
   that one recorded amendment.
5. **RSS classification bounds are evidence labels, not enforcement.** Both
   `docs/superpowers/specs/2026-09-12-agent-centered-harness-contract.md:149` and
   `docs/superpowers/plans/2026-09-12-agent-centered-harness-migration.md:73` said host controls
   "enforce ... the existing configurable light/heavy descendant-tree RSS classification bounds",
   grammatically extending "enforce" to the bounds themselves. `VerificationClassification`'s
   docstring (`src/hermes_orchestrator/config.py:511`) already said the opposite: "The bounds only
   label evidence rows; nothing here relaxes any limit." Both sentences now say admission
   serialisation is what is enforced, and the bounds only label evidence rows.

Verification for this delta: a whole-tree grep for the joined "Resource"+"Thresholds" name above
returns nothing; `grep -n -i 'every open\|all 28 open' docs/superpowers/plans/README.md
docs/README.md` returns nothing.
