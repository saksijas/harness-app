# Radar: per-worktree resource isolation — 2026-10-13

Scope: the "Worktree resource isolation" row from the 2026-10-05 broad sweep (finding #5: worktrees "solve the easy half" [S13]). Already covered elsewhere, not redone here: PI/MCP 10-05, quota 10-06, private evals 10-07, improvement lane 10-08, GitHub Issues 10-09, stall recovery 10-12. M4S (egress/netns) and M4R (stall recovery + hooks) are LOCKED. Nothing below redesigns them. Every gap is framed as operator config plus Core-injected variables that flow through the existing workspace hooks.

Product facts come from `/workspace/harness-app-knowledge.md` (snapshot 2026-10-07) and `/workspace/hsrc/config.py` (`WorkspaceHook`, `ValidationCommand`). The live repo was not re-read for this report, and about 15+ PRs have landed since the snapshot.

Follow-up: [018](../../followups/README.md#018--per-worktree-resource-isolation).

**Checked in code after the report (2026-10-13):** hooks already get `SB_HOOK_PHASE`, `SB_TASK_ID` and `SB_REPO` (`switchboard/src/switchboard/core/hooks.py:88`). The builder netns `sb-b-<alias>` is per delivery repo, not per account (`switchboard/src/switchboard/egress/render.py:64`). Builders on the same repo still share one loopback, so the port finding stands. The text below is the radar as delivered.

## 1. TL;DR

- **Every tool agrees on one pattern, and Switchboard already has most of it.** The worktree isolates files. A setup hook then installs dependencies, copies gitignored files (`.worktreeinclude`) and gives the workspace its own port, database and compose project, and a teardown hook removes them. Conductor (`CONDUCTOR_PORT`, 10 ports per workspace), Codex app (local-environment setup scripts + `.worktreeinclude`), Claude Code (`.worktreeinclude`, WorktreeCreate/Remove hooks), Symphony (workspace hooks) and worktrunk (`hash_port`, `sanitize_db`) all do this. Switchboard has the hook phases (`after_create` … `before_remove`). What's missing is the variables.
- **Nobody isolates ports, databases or Docker for you automatically.** Every vendor leaves that to a script you write. The failures people report are shared fixed ports, one shared local database or Docker stack, tool config that stays tied to the main checkout (claude-code #98822, #90661, #100497), and setup scripts that fail silently (Codex).
- **Switchboard's specific risk:** builder netns is per account (`sb-b-<alias>`), not per run, so two builders on the same account share a loopback and can still collide on ports. Validation is offline (M4S), so DB/Docker checks have to be local resources started by hooks. Nothing reaches out over the network.
- **Smallest useful step (S):** Core injects `SB_RUN_ID`, `SB_RUN_SLUG`, `SB_PORT_BASE` (a leased block of 10 ports), `SB_DB_NAME` and `COMPOSE_PROJECT_NAME` into every workspace hook, validation command and agent env. It frees the lease and runs `before_remove` on terminal states and in a startup sweep. Then come a doctor check and a cookbook of hook recipes (Postgres template DB, SQLite copy, `compose -p`). A per-run netns, ephemeral cloud DB branches and devcontainers are later or not for us.
- **Next gap:** durable execution/resume is mostly covered by SQLite + M5 crash points. Stack-aware review already exists (M4B). Neither one is clearly more valuable than this one. Worktree isolation decides whether running builders in parallel actually works, so it stays first.

## 2. Ranked findings

| # | Name / approach | Link | Adoption evidence (dated) | Momentum | Confidence | Switchboard fit |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Allocated port block per workspace (Conductor `CONDUCTOR_PORT`…+9, `CONDUCTOR_WORKSPACE_NAME`, `run_mode = nonconcurrent` for shared resources, archive script) | https://docs.conductor.build/core/scripts | Closed source; no public star/download number (2026-10-13) | rising (docs current) | high (read docs today) | gap (S): copy as `SB_PORT_BASE` lease |
| 2 | Deterministic hash ports + DB-safe names (worktrunk `hash_port` 10000–19999, `sanitize_db`, per-worktree Postgres container recipe, workz adapter) | https://worktrunk.dev/tips-patterns/ | max-sixty/worktrunk 9,218★, pushed 2026-10-13 (GitHub API 2026-10-13) | rising | high | gap (S): use for names; prefer lease over hash for ports (hashes can collide) |
| 3 | Setup hook + `.worktreeinclude` copy of gitignored files (Codex app local environments; Claude Code) | https://learn.chatgpt.com/docs/environments/git-worktrees.md ; https://code.claude.com/docs/en/worktrees | openai/codex 128,997★; anthropics/claude-code 150,572★ (API 2026-10-13) | rising | high | already have hooks; gap (S) for an explicit operator copy-list (NOT `.worktreeinclude` from repo: secrets + trust) |
| 4 | Docker Compose project per worktree (`COMPOSE_PROJECT_NAME` / `-p`) | https://docs.docker.com/compose/how-tos/project-name/ | docker/compose 38,367★, pushed 2026-10-13 | steady | high (well-known; doc not re-read today) | gap (S) inject env; medium risk (Docker socket = root-equivalent, check vs M4S) |
| 5 | Postgres template DB / schema per run (`CREATE DATABASE x TEMPLATE base`) | https://www.postgresql.org/docs/current/manage-ag-templatedbs.html | Core Postgres feature; no adoption metric | steady | high | gap (S, recipe) via `after_create`/`before_remove` |
| 6 | SQLite file copy per worktree | — | pattern only | steady | high | gap (S, recipe); trivial in `after_create` |
| 7 | Testcontainers (random host ports, per-test containers, Ryuk reaper) | https://github.com/testcontainers/testcontainers-java | java 8,749★ (push 2026-10-05); node 2,626★ (push 2026-10-13) (API 2026-10-13) | steady | medium | not for us at Core level: repo test choice; needs Docker inside offline validation |
| 8 | Ephemeral cloud DB branches (Neon branching, Supabase branching, PlanetScale) | https://neon.com/docs/introduction/branching | neondatabase/neon 23,196★ (push 2026-08-31); supabase/supabase 111,452★ (API 2026-10-13) | rising | medium (not re-read today) | not for us (v1): needs network egress + credentials in validation, conflicts with offline M4S checks |
| 9 | Free-port probing (get-port) | https://github.com/sindresorhus/get-port | 928★; npm 115,234,184 downloads 2026-09-12→10-11 (npm API) | steady | high | not for us as primary: probe-then-bind races between parallel runs; Core lease is safer |
| 10 | Per-dir env (direnv / mise `[env]`) | https://github.com/direnv/direnv ; https://github.com/jdx/mise | direnv 15,499★; mise 34,961★ (API 2026-10-13) | steady / rising | medium | not for us: shell-activation based; agents run non-interactive; Core injects env directly |
| 11 | Devcontainers per worktree | https://github.com/devcontainers/cli | devcontainers/cli 2,985★, push 2026-10-08 | steady | medium | not for us (v1): heavier than bwrap; overlaps M4S |
| 12 | Orchestrators: Emdash, Claude Squad, Vibe Kanban, Agent Orchestrator, Crystal | GitHub repos | emdash 5,972★ (push 10-10); claude-squad 8,592★ (push 08-20); vibe-kanban 28,345★ (push 09-19); agent-orchestrator 13,134★ (push 10-13); stravu/crystal 3,127★ (push 2026-02-26) (API 2026-10-13) | AO rising; VK/CS slowing; Crystal stalled | low (no isolation docs read today) | unverified: no evidence that any of them allocates ports/DBs automatically; VK has setup/dev scripts + preview port issues (#979, #3349) |
| 13 | Symphony workspace hooks | https://github.com/openai/symphony/blob/main/SPEC.md | 27,660★, last push 2026-09-15 (API 2026-10-13) | flat | medium (from 10-12 read) | already have (same hook phases); no port/DB vars in spec as far as read |
| 14 | Shared caches (pnpm content store, uv cache, Docker layer cache) | https://pnpm.io/symlinked-node-modules-structure ; https://docs.astral.sh/uv/concepts/cache/ | pattern; pnpm/uv documented as concurrency-safe (not re-read today) | steady | medium | gap (S, docs): share read-mostly caches per worker user; never share `node_modules` / `.venv` / build dirs |

## 3. Switchboard already-have vs gap

| Concern | Switchboard today | Peers | Status |
| --- | --- | --- | --- |
| File isolation | git worktree per run (`sb/<task>`), read-only review checkouts | same everywhere | already have |
| Setup/teardown hooks | `after_create`, `before_run`, `after_run`, `before_publish`, `before_remove`; argv, cwd inside worktree, timeout 600 s, fatal flag; operator config only + hook guard | Conductor setup/run/archive; Codex setup script; CC WorktreeCreate/Remove; Symphony 4 phases | already have (better trust story than repo-owned scripts) |
| Run identity vars to hooks/agents | not visible in snapshot | `CONDUCTOR_WORKSPACE_NAME/PATH/ROOT_PATH`; Codex lacks a worktree var (issue #13576 per [S8]) | gap (S), verify |
| Port allocation | none; builder netns is per account (`sb-b-<alias>`), shared loopback across that account's runs | Conductor 10-port block; worktrunk hash | gap (S) |
| Per-run DB | none | recipes only (worktrunk, Codex docs `docker compose up -d` + migrate) | gap (S, recipe) |
| Compose/Docker stacks | none; validation offline | `COMPOSE_PROJECT_NAME` recipes | gap (S env) / risk (M) |
| Gitignored files (`.env`) | not covered; secrets scrubbed from agent env (`SECRET_ENVS`, credential envs) | `.worktreeinclude` (CC, Codex), Conductor "files to copy" | gap (S), operator-side list only |
| Cleanup of external resources | `before_remove` exists; M4R startup sweep gap (G5 from 10-12) | Conductor archive; CC sweep; worktrunk pre-remove | partly have |
| Shared caches | per worker OS user (`sbworker`/`sbcodex`) | pnpm store / uv cache shared | unverified, document |
| Ephemeral cloud DB branches, devcontainers | — | Neon/Supabase; devcontainers | not for us (v1) |

## 4. Gaps, smallest first

| # | Gap | Size | Why |
| --- | --- | --- | --- |
| W1 | Inject run identity env (`SB_RUN_ID`, `SB_RUN_SLUG` DB-safe, `SB_WORKTREE`, `SB_REPO_ROOT`, `COMPOSE_PROJECT_NAME=sb-<slug>`, `SB_DB_NAME`) into all workspace hooks, validation commands and agent env | S | Lets operators write collision-free recipes today; zero behaviour change |
| W2 | Port lease `SB_PORT_BASE` (block of 10 from a configured range, e.g. 20000–29999) stored in SQLite, freed on terminal state + startup sweep | S | Fixes the shared-loopback collision on same-account builders; lease beats hash/probe (no races) |
| W3 | Operator copy-list (`repos.yaml` `workspace.copy: [.env.test]`) copied by Core at create, never `.worktreeinclude` from the repo; doctor WARN if a copied file matches secret patterns | S | Lets tests that need a non-secret env file run; keeps M4S secret scrub intact |
| W4 | Recipes + doctor: cookbook for SQLite copy, Postgres TEMPLATE DB, `compose -p`, plus doctor WARN when two hooks/commands contain a hard-coded port or when `before_remove` is missing while `after_create` creates resources | S | Most value is docs; mirrors Conductor's nonconcurrent advice |
| W5 | `concurrency: serial` per repo (Conductor nonconcurrent analogue): repos with a fixed shared resource run one builder at a time | S | Escape hatch for repos that can't be isolated |
| W6 | Startup sweep runs `before_remove` for runs that went terminal while Core was down (fold into 10-12 G5) | S | Avoids orphan DBs/containers/leases |
| W7 | Docker access for checks (compose stacks inside offline validation) | M, medium risk | Docker socket is root-equivalent; needs a decision consistent with M4S. Defer |
| W8 | Per-run netns (instead of per account) | M–L | Would make ports moot but touches locked M4S. Not now |

## 5. Notes per finding

- **Conductor.** Setup/run/archive scripts run in the workspace; `CONDUCTOR_PORT` gives 10 ports; not set in cloud workspaces. Docs explicitly tell you to use nonconcurrent when you depend on one fixed port, one local DB or one Docker stack, and to create per-workspace resources named by `CONDUCTOR_WORKSPACE_NAME`. It also warns that descendants that change process group can survive Stop and keep ports open. Switchboard's run teardown should kill the process group/cgroup for the same reason.
- **worktrunk.** `hash_port` (10000–19999) and `sanitize_db` (`[a-z0-9_]`, ≤48 chars, hash suffix) and a full per-branch Postgres container recipe with pre-remove stop. Hashing is stateless but 10k slots means a birthday-collision risk grows with parallel runs, so Switchboard should lease from SQLite instead and borrow only the naming rules. Hooks need approval before they run, the same trust stance as Switchboard's config-only hooks.
- **Codex app.** Setup scripts run when a worktree is created; `.worktreeinclude` copies ignored files. A third-party write-up reports setup failures are silent and that `export` doesn't persist; no worktree-root variable (issue #13576). Open issues: #52885 apply_patch edits primary worktree, #51672 worktree lifecycle failures, #18981 handoff ignores environments. Lesson: make hook failure loud (Switchboard already has fatal `after_create`).
- **Claude Code.** Docs say plainly that worktrees isolate file edits; `.worktreeinclude`; WorktreeCreate/Remove hooks; four isolation checks (edits, cwd, git redirects, command shape), which don't track cp/redirect writes. Shared with main checkout: `.git`, plugins, permission approvals, untracked skills. Open issues: #98822 project MCP servers stay bound to the original checkout, #90661 concurrent worktree lanes contend for one `.claude/launch.json`, #100497 desktop worktree sessions read hooks/skills from the main checkout, #101546 env scrub makes `.git/worktrees` read-only. Switchboard is less exposed: trusted base instructions, `setting_sources=[]`, no Task subagents.
- **Compose.** `-p`/`COMPOSE_PROJECT_NAME` namespaces containers, networks and volumes; published host ports still collide, so pair with W2. Docker daemon access is the real issue under M4S.
- **Postgres template / SQLite copy.** The cheapest real DB isolation that still works offline: one server, one DB per run, drop in `before_remove`. Template copy needs no other sessions on the template.
- **Testcontainers.** Random host ports avoid collisions by design, but it needs Docker inside the check sandbox (W7).
- **Neon/Supabase branches.** Copy-on-write DB per branch is attractive but needs network + API keys during validation, which offline checks forbid. Revisit only if M4S ever allows a per-repo egress host for checks.
- **get-port.** 115M downloads/month shows how common probing is; probe-then-bind is racy across processes, which is why a Core-held lease is better.
- **direnv/mise.** Good for humans; relies on shell activation hooks, which non-interactive agent shells skip. Core-injected env is deterministic.
- **Devcontainers.** Full per-workspace isolation including ports, but a second sandbox layer next to bwrap/sandbox-exec. Not for v1.
- **Other orchestrators.** Stars and push dates are fresh; isolation behaviour not verified. VK open issues are about its own server port, not per-task ports. Emdash #3241 (closed) is about preview detection of loopback URLs.
- **Symphony.** Same hook shape as Switchboard; as read on 10-12 it doesn't hand hooks a port or DB name.
- **Caches.** Share content-addressed stores (pnpm store, uv cache, cargo registry) per worker OS user; keep install outputs (`node_modules`, `.venv`, `target/`) per worktree. Not verified whether Switchboard's sandbox mounts these caches writable.

## 6. Ways of working

- **Core allocates, hooks consume,** so agents never choose ports or DB names. This keeps the M4R hook guard and M4S boundaries intact.
- **Allocation is a lease in SQLite** with the run, released on terminal state and by the startup sweep. No probing or hashing for ports.
- **Every `after_create` resource has a matching `before_remove`,** and both are idempotent because they can re-run after a crash. Doctor enforces the pairing.
- **Repo files never decide** what gets copied into a worktree or what runs (no `.worktreeinclude`, no repo-owned setup scripts). Operator config only.
- **If a resource can't be isolated, serialize (W5).** Don't share it.

## 7. Candidate follow-ups

| Size | Risk | Suggested title |
| --- | --- | --- |
| S | low | Inject run identity env (`SB_RUN_ID`/`SLUG`/`WORKTREE`, `SB_DB_NAME`, `COMPOSE_PROJECT_NAME`) into hooks, checks and agents (W1) |
| S | low | Per-run port lease (`SB_PORT_BASE`, 10-port block) with release on terminal state + startup sweep (W2+W6) |
| S | low–medium (secrets) | Operator-declared workspace copy-list for gitignored non-secret files (W3) |
| S | low | Isolation cookbook + doctor checks (hard-coded ports, `after_create` without `before_remove`) (W4) |
| S | low | Per-repo concurrency: serial for repos with unshareable resources (W5) |
| M | medium–high (M4S) | Decide Docker/compose access for offline checks (W7), deferred |

## 8. Next-gap judgement

Durable execution/resume-after-restart is already mostly covered: SQLite single writer, `recover()`, M5's 10 crash points, publication uncertain, and the restart from plan + diff. What remains is narrow and unproven until a live run happens. Stack-aware review via gh stack metadata builds on M4B stack review, which already exists, and it only matters once stacks are common. Worktree isolation is the one that decides whether two builders can run in parallel at all, and its first steps are all S and low risk. So neither of the other two is clearly more valuable right now.

## 9. Sources (seen 2026-10-13 unless noted)

- [S1] Conductor scripts docs: https://docs.conductor.build/core/scripts
- [S2] Claude Code worktrees docs: https://code.claude.com/docs/en/worktrees
- [S3] Codex worktrees + local environments: https://learn.chatgpt.com/docs/environments/git-worktrees.md , https://learn.chatgpt.com/docs/environments/local-environment.md
- [S4] worktrunk hooks + tips: https://worktrunk.dev/hook/ , https://worktrunk.dev/tips-patterns/ , https://worktrunk.dev/extending/
- [S5] GitHub REST API star counts/push dates, ~09:45 ET 2026-10-13: claude-code 150,572; codex 128,997; symphony 27,660; emdash 5,972; claude-squad 8,592; vibe-kanban 28,345; agent-orchestrator 13,134; crystal 3,127; worktrunk 9,218; gwq 474; testcontainers-java 8,749; testcontainers-node 2,626; get-port 928; direnv 15,499; mise 34,961; devcontainers/cli 2,985; neon 23,196; supabase 111,452; docker/compose 38,367
- [S6] npm API: get-port 115,234,184 downloads 2026-09-12→2026-10-11
- [S7] GitHub issues (search API): claude-code #98822, #90661, #100497, #101546, #97760; codex #52885, #51672, #48797, #18981, #10599; vibe-kanban #979, #3349, #1713; emdash #3241
- [S8] Codex worktree lifecycle write-up (third party): https://codex.danielvaughan.com/2026/04/11/codex-app-worktree-lifecycle-local-environments/ (cites codex #13576, #16531)
- [S9] `/workspace/harness-app-knowledge.md` (snapshot 2026-10-07), `/workspace/hsrc/config.py`
- [S10] Prior radar `/workspace/switchboard-radar-stall-recovery-symphony-hooks-2026-10-12.md` (Symphony SPEC read 2026-10-12)
- [S11] Docker compose project name docs, Postgres template DB docs, Neon branching docs, pnpm/uv cache docs (linked in table; not re-read today)
- [S12] Broad sweep `/workspace/switchboard-radar-broad-sweep-2026-10-05.md` finding #5
- [S13] https://dreaming.press/posts/git-worktrees-for-parallel-ai-agents.html (seen 2026-10-05)

## 10. Unverified / weak

- Whether Switchboard already passes any run/worktree env vars to hooks or validation. The snapshot doesn't show the hook runner env, so check this before W1.
- That builder netns is per account (`sb-b-<alias>`) and so shares a loopback across parallel runs is inferred from the knowledge file. It hasn't been checked in code, and nothing in M4S has been verified live.
- Isolation behaviour of Emdash, Claude Squad, Vibe Kanban, Agent Orchestrator, Crystal/Nimbalyst, gwq and Cursor background agents (`environment.json`) wasn't read.
- The Codex "silent setup failure", "export doesn't persist" and #13576 points come from a third-party blog, not OpenAI docs.
- The Compose, Postgres template, Neon/Supabase/PlanetScale, Testcontainers and pnpm/uv cache-safety details are from general docs knowledge and weren't re-fetched.
- Whether worker OS users already share package caches inside bwrap is unknown.
- Conductor and Cursor are closed source, so there are no adoption numbers for them.
