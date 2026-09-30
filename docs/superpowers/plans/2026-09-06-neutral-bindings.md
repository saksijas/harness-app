# Neutral role bindings implementation plan

Updated: 2026-09-12. This plan implements the [agent-centered contract](../specs/2026-09-12-agent-centered-harness-contract.md), within M1 of the [migration plan](2026-09-12-agent-centered-harness-migration.md). The original facade-first plan is superseded; historical delivery evidence remains unchanged.

## Goal and existing implementation

Make the exercised role/runtime configuration usable end to end without exposing provider identity plumbing to the agent. Existing [role_bindings.py](../../../src/hermes_orchestrator/role_bindings.py), [role_packages.py](../../../src/hermes_orchestrator/role_packages.py), [runtime.py](../../../src/hermes_orchestrator/runtime.py) and [merge_flow.py](../../../src/hermes_orchestrator/merge_flow.py) already contain bindings, package snapshots and composition. Verify them before adding anything.

Relevant Linear owners: INFRA-281/282, with INFRA-280/283 for the complete operation. See audit R1/R3/R6 for the actual composition and identity gaps. This document is not an instruction to redo completed code or retarget a live assignment.

## Task 1: Resolve capabilities at the production boundary

- [ ] Inventory the exact configured Builder/Reviewer path and native owner capabilities.
- [ ] Compose start, exact observation, admission proof and completion capabilities coherently; a start-only endpoint cannot claim the full review operation is available.
- [ ] Preserve legacy configured defaults, current role authority, immutable package attribution and existing channel ownership.
- [ ] Test production composition with fake native I/O for supported, partial and absent capabilities. Cover both new delivery and continued review; do not prove wiring solely by injecting a factory the real composition does not supply.

Use existing adapter implementations. No requirement to build all possible provider combinations, rename tables, or create a universal environment registry.

## Task 2: Carry one authenticated Seat context

- [ ] Resolve authenticated identity once at the tool boundary and carry it into context and operations.
- [ ] Separate Seat responsibility, temporary Run attachment and resource-specific capabilities.
- [ ] Prove read/continuation survives valid checkout custody transfer and daemon restart, while foreign identity and unauthorized write/process actions refuse.
- [ ] Remove duplicate caller-side identity reconstruction only after all touched consumers use the supported authority boundary.

The generated Brief must be sufficient to resume useful work. Notes and linked evidence may supplement it, but never grant authority. Explicit-session context must not block on stdin (INFRA-275).

## Exit and later substitution proof

The ordinary configured path completes the M1 acceptance flow without manual identity assembly or a second owner. M4 subsequently demonstrates at least two configured runtime/model or policy variants with immutable attribution and no workflow/schema rewrite. Report unsupported capabilities before admission.

Preserve the current PR2 isolation, active Candidates, leases and seats. This plan does not authorize production activation or waive existing review gates merely because documentation was updated.
