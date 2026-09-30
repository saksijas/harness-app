# INFRA-481 diagnosis

## What happened

The ticket's first premise (a shortened `--correction` id raising
`ValueError`) is wrong. The Builder's `candidate submit` used the full
32-character correction id. The Coordinator confirmed the real cause in
the ticket comment:

* At about 18:05Z on 2026-09-22 the repo_path checkout's untracked
  `config/roles.yaml` was deleted during a fast-forward to main.
* The tracked `config/roles.yaml` from main then applied. It assigns
  projects (`harness-runtime-environments`, `harness-delivery-migration`,
  `pr2-reboot`) that the checkout's `config/projects.yaml` does not
  declare.
* That roles.yaml carries an explicit Coordinator `workspace:` block,
  so `load_settings` took INFRA-287's deliberate fail-closed branch
  (`src/hermes_orchestrator/config.py`, the `declares_workspace` raise)
  and raised a bare `ValueError`.
* Every command on that `--repo-root` calls `load_settings`, and
  `cli.main` / `cli.entrypoint` have no handler, so every command
  printed a Python traceback. The operator saw a crash, not the thing to
  fix.

## Defects that remain

1. **Presentation, not semantics.** INFRA-287 is right to refuse: an
   explicit Coordinator identity must never silently fall back to the
   legacy default. The defect is that the refusal is a traceback, doesn't
   name the unknown projects plainly, and gives no fix. Every config
   load failure (not only this branch) has the same problem.
2. **Short correction id.** `prove_correction_binding`
   (`src/hermes_orchestrator/lead_outbox.py`) matches exact ids only. A
   prefix gets `correction_binding_absent: no correction '<prefix>'
   exists`, which says neither that the full id is needed nor which ids
   exist, so the natural next step is to retry the same prefix.

`roles validate` already cross-checks roles.yaml against projects.yaml
(it calls `load_topology` with the known projects from
`topology_known_lists`, independent of `load_settings`), so it already
reports `unknown project '<key>'` for this pair. No change is needed
there. The new refusal names it as the check command.

## Plan (smallest change)

1. `config.SettingsLoadError(ValueError)`. `load_settings` wraps its body
   and re-raises any `ValueError` (including pydantic validation errors
   and `TopologyError`) as `SettingsLoadError` carrying the repo_root.
   The INFRA-287 branch builds its message from the topology
   diagnostics. When the cause is unknown projects, it names the
   projects, `config/roles.yaml`, `config/projects.yaml`, and the
   clearing step: declare them in projects.yaml or drop their
   assignments from roles.yaml, then run `harness roles validate`. It is
   still a `ValueError`, so existing `except ValueError` callers and
   tests are unchanged, and it still refuses.
2. `cli.main` catches `SettingsLoadError` only. It prints one line,
   `settings_load_refused: <message>`, to stderr and returns exit code 2
   (this CLI's existing configuration-refusal code). Other exceptions are
   untouched.
3. `--correction` prefix: **resolve** a prefix when it matches exactly
   one *unresolved* correction on this project/issue/branch. That is the
   same set `correction_binding_required` already lists as the only
   legitimate parents. A unique match among those can't bind the wrong
   parent, and every later step (foreign/state/stale proofs, reservation,
   manifest) runs on the resolved full id and the returned binding. Zero
   or several matches refuse with `correction_binding_absent`, saying the
   full 32-character id is required and listing the unresolved ids for
   the issue. This follows the operator rule (queue over refuse, simple
   and agent-repairable). An exact full id behaves as before.
