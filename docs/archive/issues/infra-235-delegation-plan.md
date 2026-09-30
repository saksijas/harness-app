# INFRA-235 delegation plan: prove failure-atomic install and rollback live

Lead-owned (Fable, cell 83b52ed1, session 72789518), base e1045b9.

## Findings

- `deploy/lifecycle.py` already plans, journals (write-ahead, fsync'd),
  recovers and compensates; every adversarial case is covered in-process
  with fake runners (`tests/deploy/test_install_lifecycle.py`).
- The two launchd labels are hardcoded (`com.josystem.hermes-orchestrator`,
  `com.josystem.hermes-operations`) and both production jobs are loaded on
  this machine, so `deploy-install --execute` can only reach the refusal path
  here. Every directory, uid and port is already a flag; the label is not.
- The runbook exists only as `OPERATOR.md` rendered by `deploy-render`.

## Packets

| # | Scope | Files | Depends |
|---|-------|-------|---------|
| P1 | `--label-suffix` threaded through `standard_inventory` and the deploy CLI (default empty, production byte-identical); public `render_runbook`; committed `docs/operations/remote-access.md` generated from canonical inputs with a drift test | deploy/launchd.py, deploy/lifecycle.py, cli.py, tests/deploy/test_launchd_plists.py, tests/deploy/test_install_lifecycle.py, docs/operations/remote-access.md | — |

Lead-direct: the live leg (render, install with suffix `-infra235-proof`,
disposable state/log/rendered directories, a stub binary so no second daemon
runs, forced kill between journal claim and apply, recovery, status,
uninstall, refusal against the production labels), recorded in
`docs/infra-235-live-acceptance.md` from the committed candidate sha.

## Correction f7676fb1 (Important, reviewed 2814214): the plan, not the journal, defines ownership

Lead-direct. Sol's finding: `FileMutationJournal.load` validated only shape,
state membership and `(code, resource)` uniqueness, and the uninstall CLI
promoted every `installed` entry with an identity into the owned mapping, so
a well-formed foreign journal could claim the configured bootstrap, plist,
label or log path with the expected digest and authorize teardown; a foreign
code could even overwrite the legitimate claim for a resource.

Fix (`deploy/lifecycle.py`, `cli.py`): `expected_ownership_claims` derives the
exact `(code, resource) -> identity` set from the same `plan_install` steps
this deployment runs (mutate steps plus their `derived_resources` log claims
under `DERIVED_LOG_CODE`); `validate_journal_claims` refuses, as
`journal_foreign_entries` before any command, any entry whose pair is not in
that set, any resource claimed under two codes, and -- on the uninstall
evidence path -- any `installed` entry without an identity or any identity
that is not the plan's own. `load_journal_evidence` builds `JournalEvidence`
only after that validation; `_deploy_journal_evidence` obtains the plan from
the shared `_deploy_install_plan` so install and uninstall can never derive
different claim sets. Install recovery validates codes and resources the same
way but keeps proving identity against the live resource, so a re-render
between an interrupted attempt and its recovery stays recoverable. No new
trust layer, no change to the per-resource uninstall probes or to unresolved
recovery semantics.

## Correction b683d638 (Critical, reviewed 59b363c): recovery trusts the plan's identity, never the journal's

Lead-direct. Sol's finding: install recovery validated an unresolved `applied`
entry's code and resource against the plan but then compensated whenever the
live resource matched the identity the journal itself supplied, so a
well-formed foreign journal naming `mutate_install_plist` at the expected path
with the digest of a foreign file already there could make recovery remove
that file. Fix (`deploy/lifecycle.py`): `_recover_prior_attempt` now validates
every entry with `require_plan_identity=True` -- a persisted identity must be
the exact identity the current plan computes for that claim -- and the
identity a present resource must match is `step.identity`, the plan's own,
never a digest read back from the journal. Claimed/residual handling is
unchanged; a genuinely interrupted attempt of the same render still
compensates and completes (the recovery fixtures now render from the same
inventory the CLI plan builds, which is what the real deploy path does); a
journal left by a differently rendered attempt refuses as
`journal_foreign_entries` for operator resolution.
