# INFRA-235 live acceptance: failure-atomic launchd installation and rollback

Captured 2026-09-03 17:59:00Z to 17:59:07Z on the operator machine, launchd domain `gui/501`, from candidate commit `51caff779bb1532b5743777e64ceb939e48d13f7` (worktree `/Users/josystem/hermes-orchestrator-issue-INFRA-235`, its own venv entry point). Every command below ran for real against the real `launchctl`; nothing was faked except the process the proof fleet runs.

Rerun 2026-09-03 21:27:11Z to 21:27:20Z from candidate commit `7267f03d0d627785b268a3bebb7c40ca76e21313` (Sol correction f7676fb1, plan-defined journal ownership) with the same disposable proof root layout: sections 1 to 10 reproduced with the same step order, the same refusal codes and the same zero-residue end state (both proof labels absent, `LaunchAgents` empty, log directory empty, bootstrap absent, no journal; serve-state digest `ca3d163bab055381…` before and after; production plist digests identical and `com.josystem.hermes-orchestrator` `state = running` throughout). Section 9c below is new in that rerun.

Rerun 2026-09-03 21:37Z from candidate commit `6f99d2e` (Sol correction b683d638, recovery bound to the plan's identity): sections 1 to 10 and 9c reproduced again with the same refusal codes and the same zero-residue end state (serve-state digest `ca3d163bab055381…` unchanged, production plists identical, production orchestrator `state = running` throughout). Section 9d below is new in that rerun.

## Isolation from the production fleet (measured, not assumed)

- Production runs `com.josystem.hermes-orchestrator` and `com.josystem.hermes-operations` in `gui/501` and serves the console through tailnet-only Tailscale Serve. The proof used `--label-suffix=-infra235-proof` (INFRA-235 P1), so both labels, plist names and the operations job's `depends_on` link were distinct.
- The plan JSON reported `"manage_serve": false` (INFRA-235 P2): no `tailscale` step in install, status or uninstall. Serve-state digest (`tailscale serve status --json`, sha256) before the proof `ca3d163bab055381…` and after uninstall `ca3d163bab055381…`: identical.
- All files lived under a disposable proof root (`<proof-root>`): rendered artifacts, install journal, state dir, log dir, a private `LaunchAgents` directory and the bootstrap destination `<proof-root>/bin/hermes-orchestrator-proof`.
- A stub `uv` first on PATH at render and install time answers `--help` and otherwise sleeps, so the proof jobs held quiet launchd slots instead of running a second daemon. The production `state.db` was never opened.

## 1. Render

`deploy-render` produced `com.josystem.hermes-orchestrator-infra235-proof.plist`, `com.josystem.hermes-operations-infra235-proof.plist`, `hermes-bootstrap`, `hermes-newsyslog.conf`, `serve-plan.json` and `OPERATOR.md` (exit 0).

## 2. Plan

`deploy-install` without `--execute` printed 14 steps, labels `['com.josystem.hermes-orchestrator-infra235-proof', 'com.josystem.hermes-operations-infra235-proof']`, `manage_serve=False`:

    probe_entrypoint, probe_entrypoint, probe_plutil_lint, probe_plutil_lint, probe_plist_absent, probe_plist_absent, probe_label_absent, probe_label_absent, probe_bootstrap_state, mutate_install_bootstrap, mutate_install_plist, mutate_bootstrap, mutate_install_plist, mutate_bootstrap

## 3. Forced kill between journal claim and apply

`deploy-install --execute` ran with a PATH shim that blocks `cp` on a hold file. When the journal held its first write-ahead entry the process was SIGKILLed (rc 137) and the blocked in-flight `cp` was killed before the hold was released. Journal at the kill:

    [{"code": "mutate_install_bootstrap", "resource": "<proof-root>/bin/hermes-orchestrator-proof", "state": "claimed"}]

State after the kill: bootstrap destination absent, both labels absent, `LaunchAgents` empty. The mutation never applied; only the claim survived.

## 4. Recovery completes before any fresh mutation

The next `deploy-install --execute` reconciled the claimed entry first (`reconcile_install_bootstrap=1`: resource provably absent, entry marked unapplied), then ran the fresh plan to completion (`completed: true`):

    reconcile_install_bootstrap=1, probe_entrypoint=0, probe_entrypoint=0, probe_plutil_lint=0, probe_plutil_lint=0, probe_plist_absent=1, probe_plist_absent=1, probe_label_absent=113, probe_label_absent=113, probe_bootstrap_state=1, mutate_install_bootstrap=0, mutate_install_plist=0, mutate_bootstrap=0, mutate_install_plist=0, mutate_bootstrap=0

Both labels loaded in `gui/501`; the journal held five `installed` entries with identities:

    mutate_install_bootstrap <proof-root>/bin/hermes-orchestrator-proof 6d07ba5e9d6d31a7…
    mutate_install_plist <proof-root>/LaunchAgents/com.josystem.hermes-orchestrator-infra235-proof.plist fb70c3937f1cc355…
    mutate_bootstrap gui/501/com.josystem.hermes-orchestrator-infra235-proof fb70c3937f1cc355…
    mutate_install_plist <proof-root>/LaunchAgents/com.josystem.hermes-operations-infra235-proof.plist 021f25254d18c995…
    mutate_bootstrap gui/501/com.josystem.hermes-operations-infra235-proof 021f25254d18c995…
    mutate_install_log <proof-root>/logs/com.josystem.hermes-orchestrator-infra235-proof.out.log fb70c3937f1cc355…
    mutate_install_log <proof-root>/logs/com.josystem.hermes-orchestrator-infra235-proof.err.log fb70c3937f1cc355…
    mutate_install_log <proof-root>/logs/com.josystem.hermes-operations-infra235-proof.out.log 021f25254d18c995…
    mutate_install_log <proof-root>/logs/com.josystem.hermes-operations-infra235-proof.err.log 021f25254d18c995…

launchd created the services' log files under the proof log directory once the jobs ran:

    0 Sep 3 12:59 com.josystem.hermes-operations-infra235-proof.err.log
    0 Sep 3 12:59 com.josystem.hermes-operations-infra235-proof.out.log
    0 Sep 3 12:59 com.josystem.hermes-orchestrator-infra235-proof.err.log
    0 Sep 3 12:59 com.josystem.hermes-orchestrator-infra235-proof.out.log

## 5. Status

`deploy-status --execute` (`probe_service_status=0, probe_service_status=0, probe_bootstrap_absent=0, probe_log_absent=0, probe_log_absent=0, probe_log_absent=0, probe_log_absent=0, probe_journal_absent=0`): both labels loaded; the bootstrap, both logs and the journal reported present.

## 6. Re-install refuses before any mutation

A second `deploy-install --execute` refused `plist_preexisting` after only read-only probes (probe_entrypoint=0, probe_entrypoint=0, probe_plutil_lint=0, probe_plutil_lint=0, probe_plist_absent=0); no mutation, no compensation.

## 7. Production labels refuse (read-only probes only)

`deploy-install --execute` rendered WITHOUT a suffix against `~/Library/LaunchAgents` refused `plist_preexisting` after `probe_entrypoint=0, probe_entrypoint=0, probe_plutil_lint=0, probe_plutil_lint=0, probe_plist_absent=0`. Production plist digests before and after:

    before 0e3cb8b1925714fadef644eca60ca165f9769e9e411516df495a83f33726ac6d  /Users/josystem/Library/LaunchAgents/com.josystem.hermes-orchestrator.plist
    before eeea1a80887120b9a15c9e8b8093b8f022c99fd89b5ac216bc4f153c4d109a8c  /Users/josystem/Library/LaunchAgents/com.josystem.hermes-operations.plist
    after  0e3cb8b1925714fadef644eca60ca165f9769e9e411516df495a83f33726ac6d  /Users/josystem/Library/LaunchAgents/com.josystem.hermes-orchestrator.plist
    after  eeea1a80887120b9a15c9e8b8093b8f022c99fd89b5ac216bc4f153c4d109a8c  /Users/josystem/Library/LaunchAgents/com.josystem.hermes-operations.plist

Production `com.josystem.hermes-orchestrator` stayed `state = running` (pid 24339) throughout.

## 8. Foreign journal entry refuses with zero commands

With the journal replaced by an entry naming `/nonexistent/foreign.plist`, `deploy-install --execute` refused `journal_foreign_entries` and recorded no command at all (`records: []`).

## 9. Identity mismatch never compensates

With the installed orchestrator plist present (sha256 `fb70c3937f1cc355…`) and a journal entry `applied` for it carrying identity `000…0`, recovery refused `journal_identity_uncertain` (`reconcile_install_plist=0, identity_install_plist=0`); the plist digest afterwards was `fb70c3937f1cc355…` (unchanged) and no compensation ran.

## 9b. A present resource that is only claimed is uncertain, never owned

With the installed bootstrap present (sha256 `6d07ba5e9d6d31a7…`) and a journal entry only `claimed` for it, recovery refused `journal_claim_uncertain` (`reconcile_install_bootstrap=0`); the file was untouched (`6d07ba5e9d6d31a7…`). The second pass of this proof hit exactly this case for real: an orphaned in-flight `cp` finished after the parent's SIGKILL, and recovery refused rather than guessing ownership.

## 9d. A self-authorizing applied entry never compensates a foreign file

With the fleet installed, the installed orchestrator plist was replaced on disk by a foreign operator plist (sha256 `3c8c838c9d954140…`) and the journal replaced by a single entry naming the expected code `mutate_install_plist` at that exact path, state `applied`, with the foreign file's own digest as its identity — the journal vouching for the file it did not create. `deploy-install --execute` refused `journal_foreign_entries` with `records: []`, `compensations: []`, `residual_codes: []` (exit 1): no reconcile or identity probe ran and nothing was removed. The foreign plist's digest was `3c8c838c9d954140…` before and after; the journal was byte-identical before and after. The original plist bytes and the unedited journal were restored before 9c and 10.

## 9c. A foreign terminal journal refuses uninstall with zero commands

Each case below started from the exact journal the recovered install wrote (nine `installed` entries with identities), edited only as stated, then ran `deploy-uninstall --execute`. Every case refused `journal_foreign_entries` with `records: []`, `compensations: []`, `residual_codes: []` (exit 1) — no probe ran, nothing was booted out, removed or compensated — and left the journal byte-identical (sha256 `d63c65a0e40cd204…` before and after case (a)); the installed orchestrator plist (`0638e64aa62af784…`) and bootstrap (`66363899cb4cf975…`) digests were identical before and after all three:

- (a) the `mutate_install_plist` entry for the installed orchestrator plist re-coded as `mutate_widget`, keeping the exact resource path, `installed` state and the real digest;
- (b) a second entry appended under `mutate_bootstrap` claiming that same plist path with its real digest, alongside the legitimate entry;
- (c) the legitimate plist entry with its identity replaced by `000…0`.

The unedited journal was restored before section 10.

## 10. Uninstall leaves zero residue

`deploy-uninstall --execute` completed (`probe_bootstrap_exists=0, probe_bootstrap_identity=0, probe_plist_exists=0, probe_plist_identity=0, probe_label_state=0, probe_log_exists=0, probe_log_exists=0, probe_plist_exists=0, probe_plist_identity=0, probe_label_state=0, probe_log_exists=0, probe_log_exists=0, mutate_bootout=0, mutate_remove_plist=0, mutate_remove_log=0, mutate_remove_log=0, mutate_bootout=0, mutate_remove_plist=0, mutate_remove_log=0, mutate_remove_log=0, mutate_remove_bootstrap=0, mutate_remove_journal=0`) with no serve reset: both jobs booted out, both owned plists removed, both services' stdout and stderr logs removed, the identity-matched bootstrap removed and the terminal journal removed. State afterwards: bootstrap `bootstrap absent`; log directory `(empty)`; both labels absent; `LaunchAgents` empty; journal `(no journal)`. `deploy-status --execute` then proved absence for every resource (`probe_service_status=113, probe_service_status=113, probe_bootstrap_absent=1, probe_log_absent=1, probe_log_absent=1, probe_log_absent=1, probe_log_absent=1, probe_journal_absent=1`, exit True).

## Notes

- Sol correction 095ee824: the install journal is the single authority for every removal. The bootstrap and each plist are removed only when present, journal-owned and matching both the journaled and the rendered identity; each service's stdout and stderr logs are journaled as owned resources when its job is bootstrapped and removed only when present and journal-owned with a proven plist identity (`probe_log_exists` for all four logs precedes the first mutation above); an unowned present file refuses (`bootstrap_unowned`, `plist_unowned`, `log_unowned`).
- Sol correction c810489b: each service's label is probed (`probe_label_state`) before any mutation and booted out only when the loaded job is backed by the owned installed plist with the journaled installed identity; an absent label is skipped and a foreign, replaced or unevidenced label refuses (`label_unowned`, `label_foreign`, `plist_foreign`, `label_uncertain`). The executed order above shows the probe for both services preceding the first bootout.
- Sol correction 8d109fa5: `plan_uninstall` now probes the journal, the bootstrap (existence, then identity) and every installed plist (existence, then identity) before the first mutation, including the standard fleet's serve reset; a failed or unparseable identity probe refuses as uncertain instead of being read as absence. The step order above is the executed one.
- Sol correction c78f28d9: the first pass of this proof left the installed bootstrap behind; `plan_uninstall` now probes the bootstrap and every installed plist identity before any mutation, refuses closed on a foreign or modified file, and removes the owned plists, logs, bootstrap and journal. This document records the rerun against that fix.
- A fresh install attempt clears a journal whose entries are all terminal before re-planning, so a refused re-install leaves an emptied journal; that is the documented behaviour.
- Sol correction f7676fb1: the install plan, not the journal, defines ownership. `expected_ownership_claims` derives the exact `(code, resource) -> identity` set from the same `plan_install` steps this deployment runs; `validate_journal_claims` refuses any entry outside it, any resource claimed under two codes, and (on the uninstall evidence path) any `installed` entry without the plan's own identity, as `journal_foreign_entries` before any command. Section 9c records the three live refusals and section 10 the unedited journal still uninstalling to zero residue, both from `7267f03`.
- Sol correction b683d638: install recovery binds an unresolved `applied` entry to the plan's identity. `_recover_prior_attempt` validates every entry with the plan's exact identities before any probe, and the identity a present resource must match is the plan's own, never a digest the journal supplies about itself. Section 9d records the live refusal from `6f99d2e`; sections 3 and 4 in the same rerun show a genuinely interrupted attempt of the same render still recovering and completing.
