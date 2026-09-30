# INFRA-465 candidate notes: reclaim kill hint excludes the seat's ancestors

## Defect (reproduced)

INFRA-432 kept a registered seat's own pid out of the worktree-reclaim
refusal's `kill` line, but not the seat's parent shell or the wrapper
shim between that shell and the seat. With a fake process table of
cmux (800) -> zsh with the checkout's `.venv` active (900) -> claude
shim (950) -> registered seat (1143), plus an unregistered test runner
(872), the real `WorktreeCustodian.reclaim` gate printed

    ... for the unregistered pids that is `kill 872 900 950`

and killing 900 or 950 takes down the seat with it.

## Fix (smallest)

- `worktrees._with_seat_ancestors`: before the hint is composed, every
  bound pid (channel seat/sidecar, process-lease pid) is extended with
  its whole `ppid` chain from the same listing the gate matched. An
  ancestor is named as "an ancestor of pid N, <that seat>" with that
  seat's own release command, never offered to `kill`. The walk goes
  to the top of the chain, not only up to the surface: nothing above a
  seat is a safe `kill`, and excluding more is the safe direction.
- The `kill` line now names each process safely, in the INFRA-475
  shape: `` `kill 872`, run only if `ps -o lstart=,command= -p 872`
  still shows that start time and command for each (pid 872 started
  <lstart>, `<command>`) ``. The start time is printed exactly as
  `ps -o lstart=` prints it (local time). A pid whose start time is
  unreadable gets no `kill` at all, with a stated reason.
- Wording helper: `process_identity.lstart_text` and
  `process_identity.guarded_kill` (public). No such helper existed on
  main; INFRA-475's `_kill_after_check` is private and unmerged on
  `feature/infra-475`, so 475 should adopt `guarded_kill` when it lands
  rather than keep a second copy.
- Launcher text in this hint (rotate-lead, reviewer-seat rotate,
  reconcile, `LIVE_PROCESS_LISTING_COMMAND`) now goes through
  `command_names.render`; the printed text is unchanged today
  (`hermes-orchestrator ...`).

Reclaim behaviour is unchanged: the same holders defer, zero writes.

## Tests

- `test_the_kill_hint_excludes_a_registered_seats_ancestor_chain`:
  real reclaim path, fake table of real `ProcessCandidate` rows; asserts
  900/950 are named as ancestors with the rotate command, and the kill
  line names only 872 with its lstart and command behind the `ps`
  re-check. Failed before the fix with `kill 872 900 950`.
- `test_the_kill_hint_withholds_a_pid_whose_start_time_is_unreadable`.
- `FakeProcess` gained a default `create_time`, so existing INFRA-432
  tests (`kill 77 78`, `kill 872`, ...) pass unchanged.

Gate: `tests/test_worktrees.py tests/integration/test_worktree_cleanup.py
tests/test_process_identity.py tests/test_cli.py` -> 1067 passed, 2
failed (the known pre-existing test_cli pair:
`title_only_suffix_change`, `genuine_mismatch_after_partial_settlement`).
