# INFRA-180 delegation plan — monthly-spend cap classification and recovery

Lead: Fable (cell 83b52ed1, session ff2f5cc6). Branch `feature/infra-180`.

## Live defects this plan closes

1. **Persistence gap.** Every capacity writer records only `limit_kind ==
   "fable"`; a monthly-spend cap leaves the profile's newest
   `profile_capacity_observations` row `available` (max-d 2026-09-02,
   max-c 2026-09-04). The replacement path even records a monthly-spend cap
   as a one-hour *fable* observation (`_record_replacement_cap`), which a
   later probe then clears.
2. **No ingestion for classic seats.** In classic-seat mode the daemon
   consumes no Claude stream, so the interactive lead's authoritative
   `You've hit your monthly spend limit` is never classified; Hermes exposes
   no control transition that can record it.
3. **Reset-time inference.** The probe parser turns any "limit ... resets
   HH:MM" text into a `resets_at` horizon; the quoted *session* reset must
   never clear a monthly-spend cap.
4. **Rotation refused on a dirty worktree** exactly when the capped model
   can no longer checkpoint its own work.

## Fix (narrow; no new rotation protocol, no direct DB edits)

* Migration 0065: additive `limit_kind TEXT` on
  `profile_capacity_observations` (NULL = existing weekly-fable family).
* One shared classifier (`claude.classify_limit_text`) decides the family;
  a monthly-spend cap is recorded as `state=capped, resets_at=NULL,
  limit_kind=monthly_spend` — it clears only through a newer authoritative
  provider observation (a fresh `provider-probe --fable-capacity` that
  returns `CAPACITY_OK`). `ProfilePool` already fails closed on a capped row
  without a horizon, so reseating is blocked with no new selection rule.
* New hermes-command intent `report_provider_limit {cell_id, session_id,
  observed_text}`: fails closed unless the cell/session is the bound live
  seat and the text classifies as the monthly-spend family; then runs the
  EXISTING cap path (`_require_handoff` → lease capped, hard observation,
  machine-formed capped-seat handoff, `provider_capped` terminal wake) so
  the first-class `rotate-lead` becomes reachable.
* `rotate-lead`: for a provider-capped incumbent with a dirty bound lane,
  take the existing custodian mechanical WIP checkpoint (commit + push,
  journaled on the lease) before the clean-worktree gate, then proceed;
  any other dirty case keeps today's refusal verbatim. No model is needed
  for the checkpoint or the handoff.
* Dashboard: the capacity row renders the monthly-spend classification as
  "capped · account action required" and never a reusable session reset.

## Packets (disjoint files)

| id | tier | files | depends on |
|----|------|-------|------------|
| P1 evidence model | sonnet | migrations/0065, profiles.py, provider_routes.py, claude.py, tests/test_provider_routes.py, tests/test_profile_rotation.py, tests/test_claude.py | — |
| P3 rotation checkpoint | sonnet | lead_rotation.py, tests/test_lead_rotation.py | — |
| P2 cap writer + intent | sonnet | cells.py, hermes_tools.py, cli.py (`_hermes_handlers` + probe INSERT), tests/test_cells.py, tests/test_hermes_tools.py | P1 |
| P4 dashboard | sonnet | dashboard_sources.py, dashboard_render.py, tests/test_dashboard_sources.py, tests/test_dashboard_render.py | P1 |
| lead | fable | cli.py `_compose_lead_rotation` wiring, docs, integration, full suite | P2, P3 |

## Acceptance

Exact live fixture text (sanitized): `You've hit your monthly spend limit ·
your session limit resets 12:20am (America/Chicago) · /usage-credits to
adjust your monthly spend limit.` Regressions prove: classification =
monthly_spend; observation has no horizon; reseating refused until a newer
`available` row; session-limit and rate-limit texts record nothing, cool
nothing down, hand nothing off; a dirty capped lane rotates after one
mechanical checkpoint.
