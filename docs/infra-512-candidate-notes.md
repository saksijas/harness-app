# INFRA-512 candidate notes

Fix for the 5 tests failing on `origin/main` (confirmed still failing on the
rebased tree at `af2a1a69`, same 5/5 as reported on `1cd72c30`):

```
uv run pytest -q tests/test_command_surface_names.py tests/test_roles_status_review_seat.py tests/test_dashboard_sources.py
```

## 1. `test_command_surface_names.py::test_no_printed_command_starts_with_bare_harness`

**Introducing commit:** INFRA-353 (7a943610's sibling merge; the exact adopt
instruction landed with the project-registry dashboard work).

**Cause:** `src/hermes_orchestrator/project_registry.py:328` (`ADOPT_INSTRUCTION`)
built its printed remedy with a hand-written f-string starting `` `harness
config-adopt ...` `` -- a bare `harness` command, which
`command_surface_names` forbids anything printed from spelling (bare
`harness` on every seat today is the INFRA-341 bring-up script, not the
CLI).

**Fix:** render the command through `hermes_orchestrator.command_names.render`
(the same launcher-name indirection every other printed command in this
package uses), so it prints `hermes-orchestrator config-adopt ...` until
stage 5 flips `CLI_LAUNCHER`.

`src/hermes_orchestrator/project_registry.py`: added `from
hermes_orchestrator import command_names` and rebuilt `ADOPT_INSTRUCTION`
with `command_names.render("config-adopt", "--runtime-sha", "<active sha>",
"--path", "config/projects.yaml", "--path", "config/roles.yaml", "--apply")`.
No test pins the literal `ADOPT_INSTRUCTION` text (only
`tests/remote/test_project_console.py::...` checks the substring `"not in
desired configuration"`, which is preserved).

## 2. `test_roles_status_review_seat.py::test_a_codex_routed_merger_row_is_byte_identical_to_before`

**Introducing commit:** INFRA-474 (`cli.py` `roles status --json`'s
per-role `pending_push` / `pending_push_total` fields, `609a4c16` and its
stack).

**Cause:** the pin asserted the row's `as_dict()` keys were exactly the
pre-slice eight fields (`project_key` ... `observed`), and the exact JSON
text for those eight fields. INFRA-474 appends two more keys,
`pending_push` and `pending_push_total`, to every role payload.

**Fix (deliberate, not weakened):** updated the pin to the new ten-key
order and added the two fields' values to the expected JSON. For this
specific row (a Codex-routed merger whose `observed.session_id` is
`None`), `pending_push_counts_by_session` has nothing keyed off `None`, so
the correct, checked values are `"pending_push": {}` and
`"pending_push_total": 0` -- asserted literally, not read back from `row`,
so the pin still catches a regression in either field.

## 3 & 4. `test_roles_status_review_seat.py::test_a_channel_that_does_not_name_the_active_seat_is_seat_generation_stale` and `::test_the_seat_words_and_remedies_are_the_ones_duo_check_prints`

**Introducing commit:** INFRA-494 (`40962dce`, "reviewer-seat register
rebinds the channel to the new session"), specifically the "prove the
register channel-rebind and fix its test fallout" slice.

**Cause:** both tests built their "channel left stale behind a
re-registered seat" fixture by calling the `reviewer-seat register` CLI a
second time with a different session (`_register(repo, session=
REVIEWER_SESSION_2, extra=("--expected-generation", "1"))`). INFRA-494
made that CLI command self-heal exactly this shape: `register` now rebinds
a stale, seat-routed channel onto the replacement session in the same
transaction, so the second `register` call no longer leaves the channel
pointing at the old session -- the fixture produces an `adopted` channel,
not a stale one, and both tests' `stale`/`seat_generation_stale`
assertions failed. This is the SAME regression INFRA-494 already found
and fixed in its own two `test_duo_check.py` tests (`test_the_remedy_command_clears_a_stale_seat`,
`test_the_remedy_commands_clear_an_unbound_seat`) via a
`_register_leaving_channel_stale` helper that calls
`ReviewerSeatRegistry.register()` directly -- these two tests in
`test_roles_status_review_seat.py` were the ones INFRA-494's fallout pass
missed.

**Fix:** added the same `_register_leaving_channel_stale` helper (mirrors
`tests/test_duo_check.py`'s) to `tests/test_roles_status_review_seat.py`,
using `ReviewerSeatRegistry(flow.database, EventStore(flow.database)).register(...)`
directly instead of the CLI, and swapped both tests' CLI-based
re-registration call for it. The stale-shape assertions themselves
(`seat_generation_stale` / `stale`) are unchanged -- this is a fixture-
construction fix, not a weakened assertion. No behaviour regression: the
CLI's self-heal is working as INFRA-494 intended; the registry-direct path
is "the one remaining way [a stale channel] can still occur: an operator
or a script re-registering the seat without going through the CLI command
that now self-heals" (INFRA-494's own words, `tests/test_duo_check.py`).

## 5. `test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release`

**Introducing commit: `13955102` ("Make roadmap execution and completion
graph-driven with explicit evidence bindings")** -- confirmed by bisection
(`git archive <sha> | tar -x` into a scratch dir + `uv run pytest -k
test_work_graph_fact_edges_mark_prerequisite_release`, no worktree/branch
touched):

* parent commit `9f8cda07` ("Guard issue completion with scoped residual
  dispositions #214"): **passes**.
* `13955102` itself: **fails**, same assertion (`fact_after.eligible`
  never contains the roadmap node).

This is **not** one of tonight's merges (INFRA-352/437/474/357) -- it
predates all of them by roughly 20 commits. INFRA-352, the only one of
tonight's candidates that even touches `project_work_graph.py`, does not
touch the eligibility loop at all (confirmed by inspecting its diff). The
issue's "candidates tonight" list was a reasonable guess that bisection
disproves; recorded here per the acceptance criteria.

**Cause:** `13955102` (later hardened by the INFRA-336 stack, e.g.
`7e0d7a7c`) made every `roadmap` node's `dispatch_eligible` depend on an
explicit `work_node_bindings` row (`WorkGraphStore`/`graph_lifecycle.bind_node`)
naming a real execution target -- an unbound roadmap node is parked
`"missing execution binding"` forever, regardless of whether its own
prerequisite edges are satisfied. The test built a bare, unbound roadmap
node (`store.upsert_node(node_id=roadmap_id, project_key=PROJECT,
title="Gated")`, no `issue_id`, never bound) and expected it to land in
`fact_after.eligible` once its one prerequisite packet was accepted. That
expectation matches the pre-binding (`INFRA-253`) model the test was
written against, not the current one.

**Decision: fix the test, not the projection.** The execution-binding
requirement is a deliberate, heavily corrected design decision with many
downstream invariants built on it (INFRA-336 Finding 2, INFRA-338,
INFRA-339, INFRA-348, INFRA-371, ...); relaxing it so a bare unbound
roadmap node can be `dispatch_eligible` again would be a real behaviour
change outside this issue's scope and would undermine the reason bindings
exist (a roadmap node is a placeholder until something is proven to
execute it). The dashboard's own `edges` projection (`released` flag,
`dashboard_sources.py`'s `_work_graph_fact_from_graph`) is untouched and
already correct -- it is a purely informational read of `work_edges` plus
whether the source node is `done`, and is *not* implicated in this
failure (the `edge`/`edge_after` assertions on the `released` flag passed
before and after the fix).

**Fix:** updated the test to bind the roadmap node to its own executor
issue (`INFRA-2`, seeded `queued` -- not yet running, so it is itself
dispatch-eligible and can carry that eligibility onto its bound alias),
mirroring the exact pattern `tests/test_project_work_graph.py::TestUnifiedClaimVocabulary
.test_a_reserved_packet_blocks_an_overlapping_bound_roadmap_alias` already
uses: `store.upsert_node(..., issue_id="INFRA-2")` then
`graph_lifecycle.bind_node(database, node_id=roadmap_id,
execution_node=issue_node_id("INFRA-2"), completion={"kind": "manual"},
expected_revision=0, now=GRAPH_NOW)`. With the binding in place, the
test's original intent is preserved end to end: before `dep-packet` is
accepted the roadmap node is genuinely parked (not running/eligible/
blocked, edge `released=False`); after acceptance its `dependency_ready`
flips, the binding carries INFRA-2's own eligibility onto it, and
`fact_after.eligible` contains it, with edge `released=True`.

## Verification

* `uv run pytest -q tests/test_command_surface_names.py
  tests/test_roles_status_review_seat.py tests/test_dashboard_sources.py`
  -- 115 passed (110 + the 5 fixed), 0 failed.
* `uv run pytest -q tests/test_project_registry.py
  tests/remote/test_project_console.py` -- green (files touched by the
  `project_registry.py` change).
* `uv run pytest -q tests/test_project_work_graph.py` -- green (file the
  `test_dashboard_sources.py` fix borrows its bind pattern from).
* `uv run ruff check` on every changed `.py` file -- clean.
