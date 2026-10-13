# 018 — Per-worktree resource isolation (ports, databases, compose stacks)

**Status:** ready.
**Added:** 2026-10-13, by the operator (research radar).
**Report:** [2026-10-13 radar](../research/reports/2026-10-13-worktree-resource-isolation.md).

## Asked for

Worktrees isolate files only. Two builders running in parallel on the same repo can still collide on a fixed port, one shared local database or one Docker compose stack. Every peer tool (Conductor, Codex app, Claude Code, worktrunk, Symphony) solves this the same way: hooks create per-workspace resources from variables the tool hands them. Switchboard has the hook phases; it lacks the variables.

## Today (checked in code, 2026-10-13)

- **Hook phases:** `after_create`, `before_run`, `after_run`, `before_publish`, `before_remove`, operator config only, with a fatal flag (M4R).
- **Hook env:** hooks already get `SB_HOOK_PHASE`, `SB_TASK_ID` and `SB_REPO` (`switchboard/src/switchboard/core/hooks.py:18`, `:88`). The radar could not see this. There is no slug, worktree path, port, DB name or compose project, and validation commands and the agent env don't get them.
- **Network namespace:** the builder netns is `sb-b-<alias>`, one per **delivery repo**, not per account as the radar inferred (`switchboard/src/switchboard/egress/render.py:12`, `:64`). Builders on the same repo therefore share a loopback, so the port collision is real.

## Done looks like (smallest first; W numbers from the report)

1. **W1 Run identity env.** Core adds `SB_RUN_ID`, `SB_RUN_SLUG` (DB-safe: `[a-z0-9_]`, ≤48 chars, hash suffix, as in worktrunk's `sanitize_db`), `SB_WORKTREE`, `SB_REPO_ROOT`, `SB_DB_NAME` and `COMPOSE_PROJECT_NAME=sb-<slug>` to every workspace hook, validation command and agent env. No behaviour change.
2. **W2 + W6 Port lease.** `SB_PORT_BASE`: a block of 10 ports leased from a configured range (for example 20000–29999), stored in SQLite with the run. It is freed on terminal state, and the startup sweep frees it and runs `before_remove` for runs that ended while Core was down (fold into the 10-12 G5 sweep). Use a lease, not a hash or a probe, because those race or collide.
3. **W3 Copy-list.** `repos.yaml` `workspace.copy: [.env.test]` is copied by Core at create. The repo's `.worktreeinclude` is never used. Doctor warns when a copied file matches secret patterns.
4. **W4 Cookbook + doctor.** Hook recipes for a SQLite copy, a Postgres `TEMPLATE` DB and `compose -p`. Doctor warns on hard-coded ports in hooks or checks, and on an `after_create` that creates resources without a matching `before_remove`.
5. **W5 `concurrency: serial` per repo** for repos with a resource that can't be isolated.
6. **Teardown kills the process group or cgroup,** so a dev server that changed process group can't keep its port open (Conductor's warning).

## Not now

- **W7 Docker/compose inside offline validation:** the Docker socket is root-equivalent, so it needs an M4S decision first.
- **W8 per-run netns:** touches the locked M4S design.
- Ephemeral cloud DB branches (need egress during checks), devcontainers, direnv/mise.

## Open questions

- Do the worker OS users already share the pnpm and uv caches inside bwrap, and are they writable? (Unverified.)
