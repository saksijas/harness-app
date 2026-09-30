# INFRA-481 candidate notes

The premise is corrected in `docs/infra-481-diagnosis.md`. The incident
was INFRA-287's fail-closed `load_settings` branch: roles.yaml named
projects that projects.yaml does not declare. It escaped as a traceback
from every CLI command. It was not correction lookup.

## Changes

1. **Settings load refuses, never crashes**
   (`src/hermes_orchestrator/config.py`, `src/hermes_orchestrator/cli.py`).
   * New `SettingsLoadError(ValueError)`. It carries `repo_root` and
     `detail`. `load_settings` wraps its body (now `_load_settings`) and
     re-raises any `ValueError`/`yaml.YAMLError` as `SettingsLoadError`.
     It is still a `ValueError`: every fail-closed branch still refuses,
     and every existing `except ValueError` caller and test is unchanged.
   * The INFRA-287 branch now says what is wrong first:
     `config/roles.yaml assigns project(s) <keys> that config/projects.yaml
     does not declare; declare them in config/projects.yaml or remove their
     assignments from config/roles.yaml, then check with
     `harness roles validate --repo-root <root>``. The raw diagnostics
     follow in parentheses.
   * `cli.main` catches `SettingsLoadError` only. It prints ONE line,
     `settings_load_refused: repo_root <root>: <detail>`, to stderr (with
     whitespace collapsed, so a multi-line pydantic error stays one line)
     and returns exit 2, the CLI's existing configuration-refusal code.
     The old body is `_main`. Every other exception is untouched.
   * `roles validate` already reported this mismatch, because it
     cross-checks against projects.yaml without loading settings. A test
     now pins that behaviour. No code change was needed there.

2. **`--correction` prefix resolves when unambiguous**
   (`src/hermes_orchestrator/lead_outbox.py`, `prove_correction_binding`).
   * An exact id behaves as before.
   * When no row has the exact id, the argument resolves if it prefixes
     exactly one *unresolved* correction on this project/issue/branch.
     That is the same set `correction_binding_required` lists as the only
     legitimate parents. The foreign/state/stale proofs, reservation and
     manifest then all run on the resolved full id, and the returned
     binding is byte-identical to the one the full id produces.
   * Zero or several matches refuse with `correction_binding_absent`.
     The message says the full 32-character id is required (or a prefix
     of exactly one unresolved correction) and lists the unresolved ids
     for that issue/branch.
   * Why resolve rather than refuse: the operator rule is queue over
     refuse, simple and agent-repairable. Matching only against this
     issue's unresolved corrections means a unique prefix can't pick a
     correction the full id could not already bind, and an ambiguous one
     still refuses with the ids needed to fix it. A prefix of an
     already-resolved correction does not resolve, so the idempotent
     full-id replay path is unchanged.

## Tests

* `tests/test_settings_load_refusal.py` (new) covers:
  * `load_settings` still raising (as a `ValueError`) on the incident's
    `pr2` / `pr2-reboot` mismatch with a Coordinator workspace identity.
  * `cli.main status` exiting 2 with one refusal line, no traceback, and
    no state dir created.
  * The real console entry (`cli.entrypoint`) run as a subprocess for
    `candidate submit ... --correction <32 hex>`: exit 2, one line, no
    traceback.
  * `roles validate` naming `unknown project 'pr2-reboot'`.
* `tests/test_correction_id_prefix.py` (new) uses real `lead_corrections`
  rows through `LeadCorrectionOutbox.deliver_in` to cover:
  * a unique prefix resolving to the full-id binding
  * an ambiguous prefix refusing with both ids
  * an unmatched prefix refusing with the full-id requirement
  * a prefix of a resolved correction not resolving

  Without the fix (the src diff reverse-applied), all four prefix tests
  and the three settings-refusal tests fail. The `roles validate` test
  passes on unfixed code by design, since it pins existing behaviour.

## Out of scope

* The `pr2` vs `pr2-reboot` naming mismatch between main's `roles.yaml`
  and the live `projects.yaml`, which the ticket says to reconcile
  separately.
* A startup-time config-pair check beyond the load refusal.
