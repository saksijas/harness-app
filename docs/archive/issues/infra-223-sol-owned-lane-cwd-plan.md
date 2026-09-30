# INFRA-223 — owner-registration cwd from the Sol-owned lane (2026-09-04)

Lead: Fable (cell 83b52ed1, session ff2f5cc6). Branch `feature/infra-223`,
reset onto `origin/main` b6e11a8 (the previous branch commits were the
squash-merged content of PR #121).

## Observed seam

`CodexQueueDelivery.deliver` starts the owner-routed turn with
`cwd=self._cwd_for(project_key)`, which `build_merge_flow` composes as
`settings.projects[project_key].repo_path` -- the generic project checkout.
For the pending INFRA-180 wake the exact issue worktree lease
(`/Users/josystem/hermes-orchestrator-issue-INFRA-180`, `writer_role=sol`,
`submitted_candidate_sha=91074d0…`) had already been transferred to Sol, but
the generic workspace produced no owning window (`owner_not_found`).

## Fix (narrow)

* `CodexQueueDelivery` gains an optional `cwd_for_event(project_key, event)`
  resolver consulted before `cwd_for_project`; exceptions and `None` fall
  back to the project checkout exactly as today.
* `build_merge_flow` composes it from the database: the newest ACTIVE
  `worktree_leases` row for the wake's project/issue with `writer_role='sol'`
  and `submitted_candidate_sha == event.candidate_sha` whose path is an
  existing directory. Anything else yields `None`.
* No protocol, transport, or persistent helper. The existing
  `codex app <workspace>` + deep link + IPC owner proof is unchanged.

## Packet

One Sonnet packet: `codex_queue.py`, `merge_flow.py`,
`tests/test_codex_queue.py`, `tests/test_merge_flow.py`.

## Acceptance

Unit: owner start receives the lease path for an exact Sol-owned lease and
falls back for a missing, foreign-candidate, non-Sol, or non-existent lane.
Live: after activation Hermes retries the pending INFRA-180 wake and the
Harness Merger task opens in a window rooted at the INFRA-180 lane, proves
its owner, and starts the turn.
