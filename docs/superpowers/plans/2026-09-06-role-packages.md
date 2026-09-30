# Immutable role packages and useful continuity

Updated: 2026-09-12. Governed by the [agent-centered contract](../specs/2026-09-12-agent-centered-harness-contract.md) and M1/M4 of the [migration plan](2026-09-12-agent-centered-harness-migration.md).

## Goal and existing implementation

Preserve exact producing authority while making each new Run better informed by prior verified work. Reuse [role_packages.py](../../../src/hermes_orchestrator/role_packages.py), [work_claims.py](../../../src/hermes_orchestrator/work_claims.py), [work_context.py](../../../src/hermes_orchestrator/work_context.py), the existing evidence store and [stalls.py](../../../src/hermes_orchestrator/stalls.py). Do not create another snapshot registry or generic memory service.

Relevant owners: INFRA-281/293/288 for attribution and continuity; INFRA-285 for ordinary variant evidence. Existing historical package bindings and producing Candidates remain immutable.

## Task 1: Complete attribution through the real producing path

- [ ] Inventory existing package snapshot/binding behavior before implementing gaps.
- [ ] Bind instructions, required policy and runtime/model inputs at the appropriate bounded Seat transition; a source edit cannot silently change a running generation.
- [ ] Carry the one authentic producing claim and package/version identity into Candidate capture and later Verdict/Delivery evidence.
- [ ] Reject incomplete provenance at protected boundaries. Resolve partial historical records through a supported append-only correction/successor with proven identity, not invented values or in-place backfill.
- [ ] Verify conflicting generation rebinding, concurrent capture/transfer, partial provenance refusal and exact replay. Remove the prior tautological snapshot assertions; prove behavior and authority.

## Task 2: Produce sufficient, compact continuation context

- [ ] Generate the Brief from goal/acceptance, owned Work, artifact/evidence links, pending operation handles, constraints, changes and next useful actions.
- [ ] Bind context revision to authenticated first use/delivery without a mandatory manual byte-echo round trip for ordinary work.
- [ ] Allow concise working notes and linked code/docs as context, with explicit separation from authoritative commitments.
- [ ] Demonstrate a fresh authorized Run continues the same work after rotation without retrieving the previous conversation or recreating Candidate/review ownership.

## Task 3: Retain useful verified lessons

- [ ] Store small evidence-linked lessons in existing docs/evidence/playbooks, with scope, version applicability, owner and invalidation conditions.
- [ ] Retrieve by relevance; deduplicate and retire stale entries. A lesson is optional context, not another completion gate.
- [ ] Keep policy authority separate from learned suggestions. Do not persist chain-of-thought or automatically expand privileges based on repeated model success.
- [ ] Compare two attributed variants on ordinary work and record a justified retain/rollback decision, including workload and sample limitations.

Run targeted behavioral checks for actual implementation changes and reuse applicable final verification. Publication of this plan is not proof that its unchecked implementation or live evidence exists.
