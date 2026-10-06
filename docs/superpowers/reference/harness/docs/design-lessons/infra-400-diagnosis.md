# INFRA-400: model and tool names in durable identifiers

Diagnosis, slice plan, slice 1 (INFRA-400, merged as `1d5aa733`) and
slice 2 state A (INFRA-514). Base: `origin/main` 2cc7f9b3.

**Status (2026-09-24).** Slice 1 is done. Slice 2 is done in rollout
state A (section 4); the flip to the role-named spelling (state B) is a
later deploy step. Slice 3 is done in both rollout states (section 5).
Slice 8 is done in both rollout states (section 7) -- INFRA-522 (state
A: rename `SOL_MODEL`/`SOL_PROVIDER`, prompt/docs display pass) and
INFRA-529 (state B: retire the deprecated aliases); the migration-env
marker-file rename this slice's plan row also named
(`.fable-isolated-worktree`/`.fable-provision-record` -> `.builder-*`)
is durable, on-disk state that needs its own dual-read rollout and was
not part of either state -- see section 7. Slices 4-7 remain open under
**INFRA-514**, which holds the remaining work and must stay open until
they land.
Live evidence came from read-only queries (`mode=ro`) against
`~/.local/share/hermes-orchestrator/state.db` at schema 131, taken on
2026-09-23. Main's newest migration is
`0131_aggregate_integration_authority.sql`; `tests/test_db.py` probes a
lower-numbered `0132`, so any migration below uses **0133 or later**,
renumbered at merge time to one past main's max.

## 0. Durable identifier vs. display text

A **durable identifier** is a value that is persisted and then compared
by code (a CAS predicate, a `WHERE` filter, a dedup key, an id embedded
in another id, a digest-sealed document, a file path, or a CLI/config
key that seats or operators type). If you rename one, you need a
migration, readers that accept both spellings, or a statement that the
old value is historical and never re-read.

**Display text** is prose in docstrings, comments, log/refusal messages,
prompt wording ("Sol", "Fable") and rendered dashboards. No code
compares it, so it can change at any time without a compatibility read.
Refusal *messages* that include `writer is 'sol'` are display text. The
value they print is not.

Some values are **legitimately model- or tool-scoped** and are not
renamed. They record a fact about a model or an external process, not a
role:

- `profile_capacity_observations.model/limit_kind = 'fable'`, the
  `fable:session` capacity key and `provider-probe --fable-capacity`:
  these measure the Fable model's own quota windows.
- `subagent_packets.model_tier` (`fable` 4, `sonnet` 80) and
  `config/model-tiers.yaml`: a model-tier policy by design.
- `reviewer_channels.model`, `project_teams.sol_model` *values*,
  `frozen_replacement_packages.model`, `config/roles*.yaml` `model:`:
  real model selectors.
- `process_leases.kind = 'codex_app_server'` (3183 rows) and
  `executable = /Applications/Codex.app/...`: the identity of an external
  Codex process that the codex adapter owns.
- `dispatch_windows.runtime` / `frozen_replacement_packages.runtime =
  'claude-code'`: the runtime adapter name, which is the INFRA-393 design.
- Git branch names such as `codex/agent-centered-design` (1 to 4 rows in
  several tables) are user-chosen external data, not our protocol.

## 1. Inventory of persisted model-named values

Row counts are live. "Writers/matchers" lists every src site that writes
or compares the value. "Ext." marks an external contract.

### 1.1 Wake event ids: `fable_ready-*`, `fable_rework_ready-*`

| Where | Live rows |
| --- | --- |
| `wake_deliveries.event_id` | 637 `fable_ready`, 40 `fable_rework_ready` |
| `reviews.event_id` / `submitted_verdicts.event_id` | 550+40 / 547+40 |
| `candidate_provenance.event_id` / `_attempts.event_id` | 686+35 / 704+3 |
| `ci_reconciliation_claims.event_id` | 925+21 |
| `merge_settlements.event_id` | 203+20 |
| `reviewer_fixes.event_id` | 43 `fable_rework_ready` |
| `candidate_pull_requests.first_event_id` | 277 |
| `unavailable_sol_replacements.event_id`, `reviewer_channels.last_delivered_event_id` | 1, 3 |
| **Embedded** in `events.event_id` / `aggregate_id` / `correlation_id` | 781 / 46 / 6138 |
| **Embedded** in `reviews.review_id`, `merge_settlements.settlement_id`, `github_merge_effect*.effect_id`, `aggregate_*.review_id`, `seat_packets.subject_ref` (`wake:<project>:<event_id>`) | all rows derived from a wake |
| `operator_decisions.paused_scope/delay_impact/next_action` (text naming exact events) | 36 / 36 / 8 |
| **On disk**: `manifests/<event_id>.json`, digest-sealed and immutable | 917 `fable_ready`, 43 `fable_rework_ready` |

- Minted at `emission.py:724` (`f"{status.lower()}-..."`) and
  `reviewer_fix.py:555` (fresh intent) and `:714` (re-derivation of a
  schema-36 row with no stored id).
- **Matchers: none.** No code parses the prefix (no `startswith`,
  `split`, or pattern on it). The only validator is the generic
  `manifests._EVENT_ID_PATTERN` (64 characters, `[A-Za-z0-9._-]`).
  Dedup is by candidate identity, and replay reuses a recorded id:
  `merge_flow.waiting_event_id` for a waiting wake (INFRA-404) and
  `reviewer_fixes.event_id` / `manifest_json` for a fix intent.
- Ext.: seats receive event ids in wake text and pass them back to the
  CLI verbatim (`verdict submit`, `candidate ready`). This is opaque, so
  both spellings work. No prompt asset names the prefix.
- **Conclusion:** old ids are permanent identities and can never be
  rewritten (the manifests are sealed, and the ids are embedded in other
  ids). Only *new* mints change. **No migration.** This is slice 1.

### 1.2 Wake/manifest status: `FABLE_READY`, `FABLE_REWORK_READY`, `FABLE_BLOCKED`, `FABLE_COMPLETE`

| Where | Live rows |
| --- | --- |
| `wake_deliveries.status` | 637 `FABLE_READY`, 40 `FABLE_REWORK_READY` |
| Manifest documents (`status`, inside the digest) | 960 files |
| `events.payload_json` containing either status | 4327 |

- Writers: `emission.emit(status="FABLE_READY")`, `cli.py:1255`
  (`candidate --status` default) and `cli.py:1291`, `reviewer_fix.py:562,727`.
- Matchers: `manifests.WAKE_STATUSES` / `_READY_STATUSES` (reader
  validation), `manifests.py` `FABLE_BLOCKED` rule, `merger_turns.py:5909`,
  `ci_window.py:2656`, `merge_flow.waiting_event_id` (`AND status = ?`),
  `emission.py:625`.
- Ext.: the `candidate --status` CLI value (seats and runbooks), and the
  sealed manifest schema.

### 1.3 `worktree_leases.writer_role`: `fable` / `sol`

| Value | Live rows |
| --- | --- |
| `fable` | 24 active, 195 reclaimed |
| `sol` | 7 active, 1 checkpointed, 22 reclaimed |
| `relinquished` | 0 (already role-neutral) |
| `cleanup_last_reason = 'sol_writer:sol'` | 2 |
| `events` `worktree.writer_transferred` payload `from_writer_role/to_writer_role` | 1250 events, 570 with `from_writer_role: "sol"` |

- No DB CHECK. The set is enforced in code (`worktrees.WRITER_ROLES`),
  and the column DEFAULT is `'fable'` (migration 0063).
- About 130 writer/matcher sites. SQL predicates:
  `worktree_relocation.py:383,910`, `merge_flow.py:1316`,
  `candidate_withdrawal.py:2494-2498`, `cli.py:11095-11098`,
  `channel_reconnect.py:568`, `builder_seats.py:584`,
  `worktrees.py:3550-3553`. Python compares in `reviews.py` (about 40
  sites), `worktrees.py`, `emission.py:1193-1277`, `merger_turns.py:4227`,
  `codex_merger.py:1617,3861,7451`, `completed_turn_stall.py:468,977`,
  `review_holds.py:1399`, `pending_wake_admission.py:410,500`,
  `legacy_wake_requeue.py:307`, `graph_same_scope.py:405,537`,
  `issue_targeting.py:365,1830,2285`, `residual_dispositions.py:787`,
  `handoff_permits.py:69`, `cells.py:2250`, `assignment_supersede.py:875`,
  `failed_launch_reseat.py:1034`, `lead_rotation.py`, `cli.py:10968,21905,26292`.
- **Historical payload readers:** `candidate_withdrawal.py:871-873`
  requires `from_writer_role == "sol"` and `to_writer_role == "fable"`
  on a recorded transfer event. Those events are immutable, so this
  reader must accept the old spelling forever.
- Every transfer is a CAS on `(lease_id, writer_role, writer_generation)`,
  so dual spellings on *live* rows would split the CAS. See slice 4.

### 1.4 `lead_corrections.source`: `codex_review` / `claude_review`

| Value | Live rows |
| --- | --- |
| `codex_review` | 346 (168 acknowledged, 178 resolved) |
| `claude_review` | 20 (3 acknowledged, 17 resolved) |
| `codex_review_clarification`, `codex_review_clarification_followup` | 1, 1 (hand-written by an operator; no code writes or reads them) |
| `events.payload_json` containing `codex_review` | 390 |

- Writers: `reviews.py:145-147` (`CODEX_REVIEW_SOURCE`,
  `CLAUDE_REVIEW_SOURCE`) and `reviews._correction_source` (`:4028`),
  plus the default `source="codex_review"` at `lead_outbox.py:205,516`.
- Matchers: `reviews._find_review_correction_in` and
  `_deliver_review_correction_in` already read across
  `REVIEW_CORRECTION_SOURCES`. The INFRA-393 M6 pattern is the model for
  the compatibility read. `lead_outbox.find_in` / `deliver_in` dedup is
  keyed on `(project, issue, source, reviewed_sha)`.
- Role-neutral siblings already exist: `ci_failure`, `qa_rejection`,
  `graph_same_scope`.

### 1.5 `project_teams`: columns and state values

- Columns `fable_cell_id, fable_session_id, fable_profile_alias,
  fable_generation, sol_thread_id, sol_generation, sol_model,
  sol_provider` (16 rows).
- `state` CHECK constraint (migration 0058) includes `'fable_bound'` and
  `'sol_bound'`. Live: 3 `sol_bound`, 0 `fable_bound`.
- Code: `project_teams.py` (throughout), `reviewer_seats.py:83,147,184`,
  `project_decommission.py:83,699`, `builder_seats.py:612`.
- Renaming the state requires **rebuilding the table** (SQLite cannot
  alter a CHECK). That is not additive.

### 1.6 Table names, event types, and aggregate types with `sol`

- Tables `sol_task_reconciliations` (1 row), `sol_task_retirements` (1),
  `unavailable_sol_replacements` (1).
- `events.event_type`: `sol_task_reconcile.completed` 4,
  `.refused` 1, `.retry_pending` 1, `operator.sol_task_reconcile.*` 2,
  `sol_task.retired` 1, and `sol_task.retirement_intended`.
  `aggregate_type`: `sol_task_reconcile` 6, `sol_task` 1,
  `sol_task_retirement`.
- Writers: `sol_task_reconcile.py:553-1288`,
  `project_decommission.py:137,943`. `ExternalClose` kind `"sol_task"`
  is matched at `project_decommission.py:1216-2066`, and
  `project_teams.py:1334` and `codex_merger.py:3198` use
  `kind="sol_task"`.

### 1.7 Actor and decided-by provenance strings

- `events.actor`: `codex_merger` 2106, `codex_queue` 1850, `claude` 50,
  `sol` 11, `codex` 3.
- Writers: `actor="codex_merger"` in `reviews.py` (9 sites),
  `codex_merger.py` (14), `reviewer_fix.py:631`;
  `actor="codex_queue"` in `merge_flow.py:1349` and
  `coordinator_actions.py:972`; `actor="claude"` in `native_intent.py:1724`.
- **Matchers: none.** The only actor filters are `'operator'`,
  `'harness'` and `'candidate_withdrawal'`. Provenance only, so new
  writes can change without a compatibility read.
- `residual_dispositions.decided_by`: `codex_merger:<thread>` 3,
  `codex-merger:...` 2, `sol-reconciliation:...` 1. This is
  operator/CLI-supplied free text (`cli.py:8113`) and is never matched.

### 1.8 Other small durable values

| Value | Where | Rows | Notes |
| --- | --- | --- | --- |
| `work_nodes.owner_role = 'fable'` | work graph | 17 | Free-form. `work_graph_render._role_class` buckets on `lead*` / `implementer*` / `merger`, so `fable` renders as "other". It is written by operators/coordinators, not by src. |
| `sol_writer:<role>` cleanup reason | `worktrees.py:5979` (`cleanup_last_reason`) | 2 | Reason code. Rename to `reviewer_writer:` together with slice 4. |
| `lease_not_fable` | `issue_targeting.py:2114` | 0 persisted | Returned reason code only. |
| `fable_rework` | `ci_window.py:1940` | 0 | In-memory lineage kind, never persisted. Display-level. |
| `.fable-isolated-worktree`, `.fable-provision-record` | `migration_env.py:48,172` | on-disk marker files | Path contract for migration rehearsals. |
| `fable_share` key | `service.py:358` stats JSON | n/a | Dashboard API key. Its value really is Fable-model usage, so it is legitimately model-scoped. |
| `SOL_MODEL` / `SOL_PROVIDER` | `project_teams.py:70-73` | n/a | Already derived from the codex adapter's `identity_policy`. Only the Python constant name is model-named, so it is not durable. |

### 1.9 Prompt assets and other repos

- Prompt asset **file names** `prompts/codex-merger.md`,
  `claude-merger.md`, `claude-lead.md`, `claude-coordinator.md`,
  `claude-harness.md` are adapter-scoped by design (one prompt per
  runtime adapter). `role_package_snapshots.canonical_json` records
  `codex-merger.md` in 7 merger snapshots, and snapshots are
  content-hashed and immutable.
- Prompt **wording**: "Sol" and "Fable" appear in
  `hermes-orchestrator.md` (6), `claude-lead.md` (5), `codex-merger.md`
  (6), `claude-merger.md` (4), `claude-coordinator.md` and
  `claude-harness.md`. This is display text; changing it re-hashes role
  packages, which is expected.
- Linear and GitHub: no Harness-authored title or label carries a model
  name. `external_effects.effect_id` prefixes are `linear` and
  `completion_held`.
- Other repos and seat memory: seats echo event ids from wake text and
  never construct them, so they are opaque.

## 2. Slice plan

Rules for every slice: new writes use role names; readers accept the old
spelling forever where history is immutable (sealed manifests, event
payloads, embedded ids); migrations are additive only; each slice must
be mergeable alone and must roll back to the previous binary safely.

| # | Slice | Files | Migration | Depends on / blocked by |
| --- | --- | --- | --- | --- |
| **1** | **Fresh wake event ids use `candidate_ready-` / `rework_ready-` (this candidate).** Old ids stay as they are. | `manifests.py`, `emission.py`, `reviewer_fix.py` | none | none |
| 2 (state A done, INFRA-514; state B done, INFRA-523) | Wake status `CANDIDATE_READY` / `REWORK_READY` / `CANDIDATE_BLOCKED` / `CANDIDATE_COMPLETE`. `WAKE_STATUSES` accepts both spellings. A `canonical_wake_status()` is used by every matcher (`_READY_STATUSES`, the blocked rule, `merger_turns:5909`, `ci_window:2656`). `waiting_event_id` matches `status IN (old, new)` so a resubmit across the flip replays. The CLI `--status` accepts both. | `manifests.py`, `emission.py`, `reviewer_fix.py`, `merge_flow.py`, `merger_turns.py`, `ci_window.py`, `cli.py` | none (sealed manifests keep the old value) | `cli.py` is in review (INFRA-493/458/...). Land after those. |
| 3 | **State A done (INFRA-517); state B done (INFRA-524).** Correction source label from the adapter: `review` (role) for new rows. `REVIEW_CORRECTION_SOURCES` is `(codex_review, claude_review, review)` for the cross-label dedup that already exists (`ReviewService._find_review_correction_in`/`_deliver_review_correction_in`, extended not duplicated) plus a new `canonical_review_source()` helper for any other reader. `_correction_source` now mints only `review`, regardless of the project's configured merger runtime. | `reviews.py` (done) | none | `reviews.py` is in review. |
| 4 (state A done, INFRA-518; state B done, INFRA-525) | `writer_role` `builder` / `reviewer`. This is the risky one. A single migration **rewrites live rows in place** (`UPDATE worktree_leases SET writer_role = CASE ...`, with `writer_generation + 1` so any in-flight CAS taken on the old spelling loses and retries rather than half-matching) and changes the column default through code (every insert already passes the role explicitly; verify this first). One `WRITER_ROLE_ALIASES` normalizer covers readers of **historical event payloads** (`candidate_withdrawal.py:871`, `cleanup_last_reason`). All roughly 130 sites switch to constants `BUILDER_WRITER` / `REVIEWER_WRITER`. Rollback needs the inverse migration shipped in the same slice and rehearsed on a copy of live state. **As actually shipped (INFRA-518/525), this plan was not followed**: no migration, no live-row rewrite. Instead it used the same `MINTED_*` table shape as slices 2/3/7 -- `writer_roles.MINTED_WRITER_ROLES` maps each role to the spelling written, every reader accepts both spellings forever via `canonical_writer_role`/`writer_role_spellings`, and state B (INFRA-525) is the one-line flip of that table to the role names. Existing rows and sealed event payloads are never rewritten. | `worktrees.py`, `reviews.py`, `emission.py`, `cells.py`, `cli.py`, and about 20 others | none (no migration; see note above) | Most in-review files. Land last among the code slices. |
| 5 | **State A done (INFRA-519); state B done (INFRA-526).** `project_teams` state values `builder_bound` / `reviewer_bound` and columns `builder_*` / `reviewer_*`. Migration 0135 rebuilt the table with the CHECK widened to admit both spellings (columns keep their physical `fable_*` / `sol_*` names; renaming them was scoped out). `MINTED_BOUND_STATES` now mints the role name directly; rollback is a forward revert, not an inverse migration -- once 0135 applies the live schema is 135, and a state-A binary (migrations max 134) is refused by the schema gate (`activation.py`/`reconcile.py`), so the supported rollback keeps 0135 live and reverts only `MINTED_BOUND_STATES` to its legacy mapping. | `project_team_names.py` (done), `project_teams.py`, `reviewer_seats.py`, `project_decommission.py`, `builder_seats.py` | done (0135, rebuild) | Independent of 2-4. |
| 6 | `sol_task_*` event and aggregate types become `reviewer_task_*`. New types are written, and readers (`project_decommission` kinds) accept both. The tables stay as they are (renaming a table is not additive); alternatively create views. | `sol_task_reconcile.py`, `project_decommission.py`, `project_teams.py`, `codex_merger.py` | none | none |
| 7 (state A done, INFRA-521; state B done, INFRA-528) | Provenance actors `codex_merger` → `reviewer`, `codex_queue` → `review_queue`, `claude` → `builder` for new events. There are no readers. | `reviews.py`, `codex_merger.py`, `merge_flow.py`, `coordinator_actions.py`, `native_intent.py`, `reviewer_fix.py` | none | `reviews.py` in review. |
| 8 (state A done, INFRA-522; state B done, INFRA-529 -- excludes the migration-env marker files, see section 7) | Display pass: prompts, docs, refusal messages and docstrings say Builder / Reviewer / Coordinator. Rename `SOL_MODEL` → `REVIEWER_REQUIRED_MODEL`. The migration-env marker files move to `.builder-*` with a read of the old name. | prompts, docs, `project_teams.py`, `migration_env.py` | none | last |

Values that are kept on purpose (section 0): capacity `fable`,
`model_tier`, model selectors, `codex_app_server` process leases, runtime
adapter names, and prompt asset file names per adapter.

## 3. Slice 1 as implemented

**Entry points.** `CandidateEmitter.emit` (reached by `candidate submit` /
`candidate ready`) and `ReviewerFixHelper` (the `ACCEPT_WITH_REVIEWER_FIX`
path, `_manifest` at intent time).

**State change.** A fresh event id is now
`{EVENT_ID_PREFIXES[status]}-{issue}-{sha12}-{stamp}`, with
`FABLE_READY` → `candidate_ready`, `FABLE_REWORK_READY` → `rework_ready`,
`FABLE_BLOCKED` → `candidate_blocked`, `FABLE_COMPLETE` → `complete`.
Every other row, event and manifest is unchanged, and the status stays
`FABLE_READY` until slice 2. `complete` is short on purpose:
`candidate_complete-` plus the longest issue id the Linear grammar admits
(`XXXXXXXXXX-999999`) would be 65 characters, over the 64-character
event-id limit. A test checks the worst case for every status.

**Identity and replay.** The id is opaque, and nothing parses the prefix
(`grep` of `startswith` / `split` / pattern across src). Replay never
re-mints:

- A waiting wake is replayed through `waiting_event_id` (keyed on issue,
  status, candidate, base and branch, not on the id), so a candidate
  submitted by a pre-change seat keeps its `fable_ready-` id after the
  upgrade.
- A reviewer-fix intent stores its id and manifest before the push.
- The schema-36 re-derivation path (`_legacy_manifest`, a row with no
  stored id) deliberately keeps `LEGACY_EVENT_ID_PREFIXES`, because it
  reconstructs the identity the old runtime minted.

**Rollback.** The old binary mints `fable_ready-` again and reads
`candidate_ready-` ids as opaque strings. A queued candidate resubmitted
after rollback replays its `candidate_ready-` id.

**Cases tested** (review contract section 2):

| Case | Test |
| --- | --- |
| Normal success | `test_emission.py::test_emits_immutable_manifest_and_delivers_typed_wake` (`candidate_ready-`); `test_reviewer_fix.py::...test_the_happy_path_orders_gate_intent_push_finalize` (`rework_ready-`) |
| Duplicate/replay across spellings (upgrade and rollback) | `test_candidate_queue_slot.py::test_a_resubmit_across_the_event_id_rename_replays_the_same_wake[upgrade/rollback]`: real submit path, same event id, one wake row, no second manifest |
| Legacy identity re-derived | `test_reviewer_fix.py` schema-36 suite (`test_a_legacy_intent_whose_push_landed_finalizes` and others) still finalizes `fable_rework_ready-...` |
| Both spellings are valid manifests | `test_manifests.py::test_both_event_id_spellings_round_trip_as_opaque_identities` |
| Id-length bound | `test_manifests.py::test_fresh_event_id_prefixes_name_roles_not_models` |

Skipped cases: stale input, competing mutation and interrupted external
action. The change is confined to the id string, which is computed
before any write and is guarded by the unchanged CAS and dedup.

**Pre-existing failures on 2cc7f9b3** (each reproduced with the slice's
src diff removed): `test_stacked_candidates.py` preview-provider tests
(16),
`test_reviewer_seat_flip.py::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`,
`test_coordinator_actions.py::test_dispatch_project_busy_files_no_coordinator_action`
and `::test_packet_admission_failed_unexpectedly_files_coordinator_action`,
`test_roles_status_review_seat.py::test_a_codex_routed_merger_row_is_byte_identical_to_before`,
`test_same_sha_retry.py::test_attested_administrative_condition_recovers_the_exact_legacy_shape`,
`integration/test_fable_ready_acceptance.py::test_next_wake_reconciles_prior_ci_once_and_failure_blocks_intake`
(`graph_blocked` / `issue_terminal`),
`test_merger_turns.py::test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle`,
`test_cli.py::test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`,
and `test_cli.py::test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`.

## 4. Slice 2 as implemented: rollout state A (INFRA-514)

Slice 2 ships in two deploy steps, because a wake status is sealed into
every manifest's digest and a pre-slice-2 binary validates against the
old four-value `WAKE_STATUSES`: it **raises** on a role-named row or
manifest (`WakeEvent.__post_init__`, `manifests._validate`). So:

- **State A (this candidate).** Every reader accepts both spellings;
  every writer still writes the legacy `FABLE_*` spelling
  (`manifests.MINTED_WAKE_STATUSES`). Nothing a pre-slice-2 binary can
  read changes, so rolling A back is the ordinary rollback.
- **State B (later).** Flip `MINTED_WAKE_STATUSES` to the role-named
  values. Safe only once state A is the oldest binary that can reach the
  state dir. Rolling B back to A is safe: A reads both spellings.

**Vocabulary** (`manifests.py`). `CANDIDATE_READY`, `REWORK_READY`,
`CANDIDATE_BLOCKED`, `CANDIDATE_COMPLETE`; `LEGACY_WAKE_STATUSES` maps
each `FABLE_*` spelling to its role-named status; `WAKE_STATUSES` is
all eight spellings. Every matcher goes through
`canonical_wake_status()` (the ready/blocked/complete manifest rules,
`ci_window.close_failure_for_rework`, `merger_turns._close_bound_failure`);
queries that must find one candidate's wake use `wake_status_spellings()`.
`EVENT_ID_PREFIXES` / `LEGACY_EVENT_ID_PREFIXES` are now keyed by the
role-named status. The reviewer-fix schema-36 re-derivation keeps the
literal `FABLE_REWORK_READY`, because it reconstructs a sealed identity.

**Entry points.** `candidate submit` / `candidate-ready` (`--status`
accepts either spelling, default `CANDIDATE_READY`) →
`CandidateEmitter.emit` → `CodexMerger.register_wake`; the
`ACCEPT_WITH_REVIEWER_FIX` path (`ReviewerFixHelper._manifest`).

**Identity and replay.** No row, event payload or sealed manifest is
rewritten.

- `emit` canonicalizes the caller's status, then mints with
  `minted_wake_status()`. A replay that collides with a sealed manifest
  compares **canonical** statuses and reuses the manifest with its stored
  spelling.
- `merge_flow.DatabaseDurableWakeReader.waiting_event_id` matches
  `status IN (spellings)`, so a waiting candidate resubmitted across the
  flip replays its one wake.
- `wake_deliveries_candidate_unique` is `(project_key, status,
  candidate_sha)` (migration 0004) and cannot see across spellings.
  `register_wake` reads the owner on every spelling in the same
  `BEGIN IMMEDIATE` transaction before the INSERT and, on a hit, takes the
  existing duplicate-wake branch. No migration: an index over a derived
  canonical status would need a schema change a pre-slice-2 binary would
  have to carry.
- Adopting a fresh event onto a `deferred` wake (or a re-proven
  administrative `completed` one) also sets `status`, so the row keeps
  naming the manifest it now points at; the later exact row-vs-manifest
  checks (delivery, admission, `_manifest_binding_holds`) stay exact.

**Cases tested** (review contract section 2):

| Case | Test |
| --- | --- |
| Normal success, either requested spelling, legacy written | `test_emission.py::test_either_status_spelling_is_accepted_and_state_a_writes_legacy` (8 cases); `test_cli.py::test_candidate_ready_status_accepts_either_spelling_as_one_candidate` (CLI `--status FABLE_READY` / `CANDIDATE_READY`, both orders) |
| Refusal (unknown spelling, zero writes) | `test_emission.py::test_an_unknown_status_spelling_is_refused_before_any_write` |
| Replay across the flip, both directions | `test_candidate_queue_slot.py::test_a_resubmit_across_the_status_rename_replays_the_same_wake[upgrade/rollback]` (real `SlotFlow.submit`, `MINTED_WAKE_STATUSES` patched: same event, stored spelling kept, one row, no second manifest) |
| Fresh event onto an other-spelling deferred wake | `test_candidate_queue_slot.py::test_a_fresh_event_adopts_an_other_spelling_deferred_wake[upgrade/rollback]` (one row, status adopted) |
| Fresh event against an other-spelling completed wake | `test_candidate_queue_slot.py::test_a_fresh_event_never_reopens_an_other_spelling_completed_wake[upgrade/rollback]` (zero wake writes) |
| Follow-on transition under either spelling | `test_ci_window.py::test_bound_rework_passes_intake_and_closes_exactly_that_failure[FABLE_REWORK_READY/REWORK_READY]` |
| Sealed manifests keep their spelling; rules apply to both | `test_manifests.py` (`test_either_status_spelling_round_trips_unchanged`, blocked/complete/ready rule tests over both spellings, `test_state_a_still_mints_the_legacy_spelling`) |

All six queue-slot rename tests fail with the `codex_merger.py` and
`merge_flow.py` changes removed. Skipped: competing mutation (the owner
read and the INSERT share one `BEGIN IMMEDIATE` transaction, the same
fence the unique index relied on) and interrupted external action (no
external effect changed).

**Remaining for slice 2.** The state-B flip (one table) plus a test that
the flipped runtime writes role-named rows, once state A is deployed
everywhere.

## 5. Slice 3 as implemented (state A, INFRA-517; state B, INFRA-524)

**Both states done.** State A shipped every reader accepting the
role-named spelling while minting only the two legacy spellings; state
B (this candidate) flips the one writer, `_correction_source`, to mint
`review` unconditionally. See `docs/infra-517-candidate-notes.md` and
`docs/infra-524-candidate-notes.md` for the full writeups (naming
justification, reader inventory, rollback proof, tests).

**Entry points.** `ReviewService.complete_review` /
`record_verdict_in` (reached by a merger `corrections_required`
verdict) mint and dedup corrections through `_correction_source`,
`_find_review_correction_in`, `_deliver_review_correction_in`.

**State change.** `_correction_source` now returns `REVIEW_SOURCE`
(`"review"`) unconditionally -- the project's configured merger runtime
(`_merger_runtime`) is no longer consulted for the label, only stored
(existing callers/test doubles keep working unmodified). `REVIEW_
CORRECTION_SOURCES` and `canonical_review_source()` (state A) are
unchanged: readers still accept `codex_review` / `claude_review` /
`review` forever. No migration: `lead_corrections.source` has no CHECK
constraint, and no existing row is rewritten.

**Rollback.** Proven safe by
`test_state_a_readers_dedup_a_row_state_b_wrote`: state A's (INFRA-517,
merged) unmodified readers already recognize `"review"` rows written by
this slice's `complete_review`, and dedup onto them rather than
inserting a duplicate. Rollback floor (unenforced): only a state-A or
later binary may read `lead_corrections` once this slice writes a
`"review"` row -- a pre-state-A binary's `REVIEW_CORRECTION_SOURCES` has
only the two legacy entries, so its lookup misses the row and delivers
a duplicate. No migration gates this; an operator must not activate or
fall back to a pre-state-A binary once this slice is live.

**Cases tested** (review contract section 2, in `tests/test_reviews.py`):

| Case | Test |
| --- | --- |
| Normal success (state B mints only `review`, any/no merger runtime) | `test_correction_source_reads_the_projects_configured_merger_runtime`, `test_correction_source_defaults_to_codex_review_with_no_resolver_wired`, `test_correction_source_always_mints_the_role_named_spelling` |
| Canonicalization, every accepted/non-accepted spelling | `test_canonical_review_source_normalizes_every_accepted_spelling`, `test_canonical_review_source_passes_through_every_non_reviewer_source` (includes the two live operator clarification labels) |
| Duplicate/replay across a runtime flip (pre-existing, unchanged) | `test_corrections_required_replay_after_a_runtime_flip_delivers_no_duplicate` |
| Fresh mint through the real entry point writes `review` | `test_complete_review_mints_the_role_named_source_for_a_fresh_correction` |
| Legacy-spelling rows still dedup (a row minted before this slice) | `test_complete_review_still_dedups_onto_a_row_minted_under_a_legacy_spelling` |
| Rollback: state-A readers dedup a row state B wrote | `test_state_a_readers_dedup_a_row_state_b_wrote`, through `ReviewService.complete_review` |

Skipped cases: stale input, competing mutation and interrupted external
action -- unchanged from the pre-existing `_correction_source`/
`_find_review_correction_in` behavior this slice extends rather than
rewrites; INFRA-393 critique M6 already covers those for the reviewer
lookup itself.

**Additional pre-existing failures observed at this slice's base**
(main `af2a1a69` after rebase; none exercises `lead_corrections.source`,
`_correction_source`, or `canonical_review_source`, and none is touched
by this slice's diff, which is `reviews.py` and `tests/test_reviews.py`
only): `test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release`
(fails in isolation; roadmap prerequisite-release edges,
`project_work_graph.py`), and six failures in `test_intent_continuity.py`
(e.g. `test_september_13_stale_goal_sequence_cannot_resume_superseded_work`)
exercising `control_operations`/`children.completed` refresh and
goal-sequence continuity. `test_reviewer_seat_flip.py::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`
reproduces the same pre-existing failure section 3 already lists.

## 6. Slice 7 as implemented (state A, INFRA-521; state B, INFRA-528)

**Both states done.** State A shipped every reader accepting the
role-named spelling while minting only the legacy model/tool-named one;
state B (this candidate, INFRA-528) flips the one table, `MINTED_ACTORS`,
so every writer mints the role name. See `docs/infra-521-candidate-notes.md`
for the state-A writeup (naming justification, reader inventory, tests).

Section 1.7's "Matchers: none" was re-verified rather than taken on
trust (grep for `actor ==`/`!=`/`in`, `row["actor"]`, and SQL
`actor = '...'`/`actor IN (...)` across `src/`). It holds for
comparisons: every `actor="<literal>"` site is a writer, and the two
readers that filter `events.actor` at all
(`baseline_scorecard._OPERATOR_ACTORS`, `task_evidence.OPERATOR_ACTORS`,
the INFRA-253 intervention definition) test membership in the
unrelated `operator`/`operator-breakglass` set, which neither old nor
new spelling touches. It does not hold for *display*:
`task_evidence.HistoryEntry.actor` shows the raw value verbatim,
returned by `GET /api/tasks/{project}/{issue}/evidence` and rendered
on the console task page.

**State change (state A, INFRA-521).** `hermes_orchestrator.events`
gained `LEGACY_ACTOR_NAMES` (`codex_merger`/`sol` -> `reviewer`,
`codex_queue` -> `review_queue`, `claude` -> `builder`) and
`canonical_actor()`, which accepts either spelling and passes every
other actor through unchanged, matching slice 2's shape
(`manifests.LEGACY_WAKE_STATUSES` / `canonical_wake_status`). A parallel
`MINTED_ACTORS` table (role -> spelling currently written) is what every
writer literal mints through (`reviews.py`, `codex_merger.py`,
`reviewer_fix.py`, `merge_flow.py`, `coordinator_actions.py`,
`native_intent.py`). `task_evidence._history()` displays
`canonical_actor(raw_actor)` instead of the raw value; the
`intervention` classification is unchanged. No migration; no row is
ever rewritten.

**State change (state B, INFRA-528).** `MINTED_ACTORS` now maps every
role to itself (`"reviewer": "reviewer"`, `"review_queue":
"review_queue"`, `"builder": "builder"`) instead of the legacy spelling.
No other file changed: every writer already mints through
`minted_actor()`, so the flip is the one table, exactly like slice 2's
`MINTED_WAKE_STATUSES` (INFRA-523). `LEGACY_ACTOR_NAMES` and
`canonical_actor()` are unchanged, and existing rows are never rewritten.

**Rollback.** A pure code revert -- nothing durable changed shape.
Landing the reader helper and the `MINTED_ACTORS` writer table in state
A before state B mints the new spelling is what makes state B's own
B->A rollback safe on its first deploy: a state-A (INFRA-521,
`1b15caa4`) or later binary reads a role-named actor B wrote through
its own unmodified `canonical_actor()`. Rollback floor (unenforced): an
operator must not fall back to a pre-state-A binary once state B is
live.

**Cases tested** (review contract section 2; see
`docs/infra-521-candidate-notes.md` for state A): a real reader
(`read_task_evidence`) shown both old and new spellings displays the
same canonical role name for each, while the raw `events.actor` column
is unchanged; a pattern test
(`test_no_raw_actor_literal_comparison_bypasses_canonical_actor`, an
AST scan of `src/`) pins down that no comparison hard-codes one
spelling; a writer test asserts every one of the six writer sites mints
the `MINTED_ACTORS` value (`tests/test_events.py::test_no_raw_legacy_actor_literal_remains_at_a_writer_site`).
State B adds `tests/test_events.py::test_state_b_mints_the_role_named_spelling`
(the flipped table), the four writer-entry-point tests
(`test_native_intent.py`, `test_reviewer_fix.py`, `test_merge_flow.py`,
`test_coordinator_actions.py`) updated to assert the role-named actor a
fresh write now produces, and
`test_state_a_reader_accepts_what_state_b_writes` (parametrized per
role), which loads state A's `events.py` from the merged commit
`1b15caa4` and proves its `canonical_actor()` reads what state B mints
-- the B->A rollback proof.

## 7. Slice 8 as implemented (state A, INFRA-522; state B, INFRA-529)

**Both states done**, except for the migration-env marker files (see
below). State A (INFRA-522) renamed `project_teams.SOL_MODEL` /
`SOL_PROVIDER` to `REVIEWER_REQUIRED_MODEL` / `REVIEWER_REQUIRED_PROVIDER`
and ran the prompts/docs display-text pass (`Fable`/`Sol` -> `Builder`/
`Reviewer`/`the Merger` wherever the word named the role); it kept
`SOL_MODEL = REVIEWER_REQUIRED_MODEL` (and `SOL_PROVIDER`) as deprecated
import-compatibility aliases so the ~90 existing call sites across eight
test files did not have to move in the same candidate. State B
(INFRA-529) removes those two aliases and moves every remaining
importer -- src and tests -- to the role-named spelling, ending this
slice's dual-spelling window. See `docs/infra-522-candidate-notes.md`
for state A's full writeup (naming justification, per-file prompt/docs
diff, what was deliberately left alone and why).

**State change (state B).** `project_teams.py` no longer defines
`SOL_MODEL`/`SOL_PROVIDER`, and they are no longer in `__all__`. Every
importer (`runtime_adapters.py`'s attribution comment aside, which only
*names* the old spelling in prose) uses `REVIEWER_REQUIRED_MODEL`/
`REVIEWER_REQUIRED_PROVIDER`. Two refusal-message writers still emitting
the legacy display spelling were also flipped, per this slice's row 8
scope ("refusal messages ... say Builder / Reviewer / Coordinator"):
`SolModelMismatch`'s two `raise` sites (`"sol reviewer channel ..."` ->
`"reviewer channel ..."`, `"sol member must be ..."` -> `"reviewer
member must be ..."`) and the `mark_uncertain` reason string minted on
that same path (`"sol model/provider mismatch"` -> `"reviewer
model/provider mismatch"`, a `project_teams.reason` value that nothing
compares by that literal -- display text per section 0, not a durable
identifier). The `SolModelMismatch` exception class name, the module's
own `Fable+Sol pair coordinator` docstring, the `_verify_sol_channel`/
`_verify_sol_identity`/`_SOL_IDENTITY_POLICY` identifiers, and the
`ProjectTeam.sol_model`/`sol_provider` dataclass fields are unchanged --
none of these is the `SOL_MODEL`/`SOL_PROVIDER` constant this slice
renames, and the fields mirror `project_teams` table columns that slice
5 (INFRA-519) owns.

**Not done: migration-env marker files.** This slice's plan row also
named moving `migration_env.py`'s `ISOLATION_MARKER =
".fable-isolated-worktree"` and `PROVISION_RECORD =
".fable-provision-record"` to `.builder-*` "with a read of the old
name." Unlike the constant rename, these are durable, on-disk state
(section 1.8's inventory: "path contract for migration rehearsals") --
moving them needs the same state-A/state-B dual-read rollout as any
other durable rename in this plan (a reader that accepts both marker
names, then a later flip of the writer), not a bare substitution.
Neither INFRA-522 nor this candidate touched them; they remain exactly
`.fable-isolated-worktree` / `.fable-provision-record` in both code and
on disk. This is the one piece of the originally-scoped slice 8 that is
still open and needs its own follow-up issue.

**Rollback.** B->A is trivially safe: display text and the
`REVIEWER_REQUIRED_MODEL`/`REVIEWER_REQUIRED_PROVIDER` constant name are
not durable (section 0/1.8 -- the value itself is derived from the codex
adapter's `identity_policy`, never persisted), so rolling back to the
state-A binary only needs the old module code back; no data was written
in either spelling that the other binary cannot read. Proven by
`tests/test_project_teams.py::test_sol_model_and_provider_aliases_are_retired`,
which pins both that the aliases are gone (`not hasattr(module,
"SOL_MODEL")`, same for `SOL_PROVIDER`, and both absent from
`module.__all__`) and that the constants' *values* are unchanged --
equal to `resolve_role_runtime_adapter("merger",
"codex").identity_policy`'s `required_model`/`required_provider`,
exactly as state A defined them.
