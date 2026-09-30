# INFRA-428 slice B — the review lane's checkout under the project folder

Tracked on **INFRA-490** (Coordinator ruling 2026-09-22: INFRA-428's own
acceptance is narrowed to slice A; slices B–E moved to INFRA-490). Branch
`prep/infra-428-slice-b`, on top of slice A (`b7bd1880`, merged) and
`origin/main`.

## What changed

| Site | Change |
| --- | --- |
| `config.py` `ProjectConfig` | `project_worktree_root` is the canonical name of the project folder; `issue_worktree_root` is kept as an alias. New `review_lane_cwd`: `repo_path` while `worktree_root` is unset, else `<worktree_root>/<project>/<repo_path.name>-review`. |
| `cells.py` `ensure_lane_checkout` | `ensure_harness_checkout` generalised with a `lane_label`. Validate if registered, provision a detached worktree at `repo_path` HEAD if absent, refuse a foreign directory. `ensure_harness_checkout` and the `Harness*` names stay as thin aliases, so no harness call site changed. |
| `cells.py` `_forbidden_lane_paths` | Loops over `REVIEW_LANE` as well. |
| `cli.py` `_open_rotation_collaborators` | The review entry in `project_paths` is `project.review_lane_cwd`. `managed_repo_paths` (INFRA-396 D-1 trust union) is built from that mapping, so trust follows the lane without a second edit. |
| `cli.py` `_review_seat_lane_recovery` / `_ensure_review_checkout` | Passes `ensure_checkout` to `ReviewSeatRecovery`. This returns straight away when the lane cwd is `repo_path`; otherwise it calls `ensure_lane_checkout(..., lane_label="review")`. |
| `review_seat_lane.py` | `ReviewSeatRecovery(ensure_checkout=...)`, called first in `_relaunch`, before the lease, the launch and any write. A refusal becomes the new status `lane_checkout_refused`, which writes nothing and exits 1. `start-lane --lane review` and the daemon tick both go through this one method, so they provision the same directory. |
| `runtime.py` `open_runtime` | `cmux_lane_project_paths[(alias, review)] = review_lane_cwd`. `ProjectCellService.lane_project_paths` now receives that same mapping instead of a separate comprehension that covered the harness lane only. |
| `worktrees.py` `protected_worktree_paths` | New `review_cwd` exact slot, ordered after `lead_cwd`. Threaded through `_reclaim_untracked_worktrees`, `worktree-cleanup` and the daemon's untracked sweep. |
| `docs/operations/role-runtime-switch.md` | The step-2 prose names the review checkout. The status table has a `lane_checkout_refused` row with its clearing step. |

## New state word, and where it is registered

`lane_checkout_refused` appears in:

- `review_seat_lane.STATUSES`, in the "waiting (zero writes)" group;
- the runbook status table, with its clearing step: move or remove the named directory, then re-run `start-lane --lane review`.

It is not in `cli._REVIEW_LANE_SUCCESS_STATUSES`, so `start-lane` exits 1.

No test used to check the runbook against the vocabulary. The new test `tests/test_review_seat_lane.py::test_every_reported_status_is_documented_in_the_runbook` requires every entry in `STATUSES` to appear as a code span in the runbook. All 12 statuses pass; `review_gate_missing` is documented in prose rather than in the table.

It is a waiting state, not a durable fail-closed one. It is decided before the lease is taken, the daemon retries it every tick, and the one command above clears it.

## Naming: alias, not rename

Slice A's notes asked slice B to rename `issue_worktree_root` or give it an alias once it had a second consumer. `review_lane_cwd` is that consumer. I chose **alias with a canonical rename**:

- `project_worktree_root` holds the definition and the docstring, because the folder now holds more than issue lanes.
- `issue_worktree_root` returns it unchanged. An issue lane's parent is always the project folder, so both names are the same path by definition.

A full rename would touch 47 references in `src/` and `tests/` without changing behaviour, and it would collide with slices C, D and E, which already have prep branches off the same base. Once those land, removing the alias is a one-line follow-up.

## Verified facts from the brief

- **Greenfield on this host.** Read-only query on 2026-09-22: `project_cells` grouped by `lane_role` returns `development|431` and `harness|1`, with no `review` row. The runtime `projects.yaml` sets no `worktree_root`, so `review_lane_cwd == repo_path` for every live project. **Merging this slice is a production no-op:**
  - `_ensure_review_checkout` returns before any git call;
  - trust, the forbidden set and the protected set all get `repo_path`, which is already in each of them.
- **Folder trust (D-1).**
  - `test_cli.py::test_open_rotation_collaborators_pre_accepts_trust_for_the_review_checkout` asserts that `ProfileBootstrap` receives exactly `(lead_cwd, review_lane_cwd)` and that the moved path differs from `repo_path`.
  - The daemon union is built from `cmux_lane_project_paths.values()`, which `test_runtime.py::test_live_runtime_seats_the_review_lane_in_the_project_folder` pins.
- **`review-context`** does not depend on the checkout directory, as the diagnosis §2 says. `test_cli.py::test_review_context_resolves_for_a_seat_in_the_moved_review_checkout` proves it resolves with no writes.
- **One provisioning path.** Harness and review both run through `ensure_lane_checkout`. `test_cells.py` covers the provision, no-op and foreign-directory refusal cases for the review label.

## Correction to the diagnosis (§2 item 4)

The diagnosis says that once the review lane leaves `repo_path`, "an issue lane could lease the Reviewer's checkout" unless `REVIEW_LANE` joins `_forbidden_lane_paths`. **That path cannot happen.**

An issue lane's path is derived by `dedicated_issue_path`, giving `<root>/<repo>-issue-<ID>`. Both `prepare_issue_worktree` and `validate_issue_worktree_lease` check that derived path before they consult the forbidden list. No issue id can derive `<root>/<repo>-review`.

`test_worktrees.py::test_an_issue_lane_can_never_be_derived_at_the_review_checkout` shows this: a lease planted by hand at the review checkout is refused with `dedicated path` before the forbidden list is ever read.

- **The forbidden entry was still added.** It is a second safeguard, exactly like the existing harness entry, and it keeps the rule from depending on a naming convention. It is pinned by `test_cells.py::test_forbidden_lane_paths_denies_the_review_checkout` and `test_runtime.py::test_the_review_lane_checkout_is_in_the_forbidden_lane_set`.
- **The protection that really was missing** is the untracked sweep. Without the `review_cwd` slot, `worktree-cleanup` or the daemon sweep could classify a clean review checkout as eligible and remove it from under a live Reviewer. This is pinned by `test_worktrees.py::test_the_untracked_sweep_protects_the_review_checkout`.

## One behaviour change to know about

The daemon's `ProjectCellService` now has a `(project, review)` key in `lane_project_paths`. As a result, `_cell_cwd` and `rotation_cwd` for a **review** cell return the review checkout.

- **Before:** they fell back to `project_paths`, which is `lead_cwd`. That disagreed with the seater, which launched the Reviewer in `repo_path`, and with the one-shot CLI rotation, which already used `repo_path`.
- **Now:** the daemon matches the other two.

This affects no live cell, because no review cell exists on this host. Development resolution does not change: there is still no development key.

## Not done here / left for INFRA-490

- INFRA-490 slice B asks for "a live lease proving it". That needs the operator to add `worktree_root` to the live `projects.yaml` (slice A's paste blocks) and then run `start-lane --project P --lane review`. It is an operator step on a running host and cannot be done from a branch.
- Slices C, D and E are untouched.
- No candidate submit was run.

## Tests

Command: `pytest -q tests/test_cells.py tests/test_worktrees.py tests/test_review_seat_lane.py tests/test_runtime.py tests/test_config.py tests/test_cli.py`, run through the heavy-lock wrapper.

Result: **1615 passed, 3 failed**.

- Two of the failures are the known pre-existing ones: `test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change` and `test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`.
- The third, `test_daemon_untracked_sweep_receives_lead_cwd_and_state_dir`, was a regression caused by this slice. Its `SimpleNamespace` project had no `review_lane_cwd`, so the daemon sweep raised and never recorded the call. The fixture now carries the attribute, and the test asserts that `review_cwd` is threaded through. It passes, along with the new runbook-vocabulary test (2 passed).

`ruff check` reports no problems on the changed `.py` files. No existing file was reformatted.
