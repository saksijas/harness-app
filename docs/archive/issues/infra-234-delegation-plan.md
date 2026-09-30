# INFRA-234 delegation plan: wire or retire the unexecutable console intents

Lead-owned (Fable, cell 83b52ed1, session 72789518), base e1045b9.
Review unit R1 of docs/infra-183-remote-control-decomposition.md.

## Findings

- No durable per-project pause primitive exists; `pause`/`resume` have typed
  commands in the strict boundary but no handler anywhere, so even the local
  `hermes-command` cannot execute them. Only issue-level `IssueState.PAUSED`
  exists (stall playbooks), and `list_ranked` already hides paused issues.
- `request_cleanup` already has a local handler that delegates to
  `WorktreeCustodian.reclaim_completed`, which mints its own `RemoteProof`
  and refuses without it; the console simply never builds the custodian
  (ProcessRegistry and WorktreeGit are zero-argument constructible).
- `approve_handoff` has no service method behind it anywhere.

## Packets

| # | Scope | Files | Depends |
|---|-------|-------|---------|
| P1 | migration 0064 `project_pauses`; `project_pauses.py`; scheduler/dispatch honour a paused project; local `pause`/`resume` handlers | migrations/0064, project_pauses.py, scheduler.py, cli.py, runtime.py, tests/test_project_pauses.py, tests/test_scheduler.py, tests/test_cli.py, tests/test_db.py, tests/test_legacy_upgrade.py | — |
| P2 | console wiring: pause/resume/request_cleanup executors, custodian built in `build_console_dependencies`, `approve_handoff` retired from policy/specs/console; console table equals `available()` | remote/serve.py, remote/policy.py, remote/commands.py, remote/console.py, tests/remote/*, tests/deploy/test_serve_console.py | P1 |
| P3 | retire `ApproveHandoffCommand` from the local boundary; README operator section for `remote-auth-init`, `serve-console`, the action set and the command boundary | hermes_tools.py, tests/test_hermes_tools.py, README.md | — |
