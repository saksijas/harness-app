# Radar digest

The digest step in [radar-prompt.md](radar-prompt.md) fills this file in from `reports/`. Items are never deleted: when an item drops off, it is marked `fading` or `rejected` with the reason.

## Top candidate follow-ups

1. Pin agent setting sources per role; repo instructions only from the base branch. **Taken into M4S.** [report](reports/2026-10-05-prompt-injection-mcp-security.md)
2. Pre-PR exfiltration scan of the builder's diff. **Taken into M4S.**
3. Credential and `/proc` isolation canary for the builder. **Taken into M4S.**
4. Reviewer narrative isolation (verify claims). Follow-up 014.
5. Hidden-content stripping of untrusted text. Follow-up 014.
6. Per-worktree resource isolation: run identity env + leased port block (S, low risk). Follow-up 018. [report](reports/2026-10-13-worktree-resource-isolation.md)

## Items

| Name | Topic | Latest adoption (dated) | Momentum | First seen | Last seen | Status | Reports |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Rule of Two / lethal trifecta | prompt injection | design dogma (Meta, Willison), deployment counts unverified | rising | 2026-10-05 | 2026-10-05 | adopted in Switchboard (M4S) | 2026-10-05 |
| Credential-less agent + deterministic publisher | prompt injection | Copilot cloud agent docs; Cline OIDC-only after incident | rising | 2026-10-05 | 2026-10-05 | adopted (M3c/M4) | 2026-10-05 |
| Agent-config / instruction-file injection | prompt injection | GitInject 7/9 models; 4 Claude Code settings CVEs | rising | 2026-10-05 | 2026-10-05 | candidate, being fixed in M4S | 2026-10-05 |
| MCP allowlist + definition pinning | MCP | GitHub allowlists GA 2026-08-06; agent-governance-toolkit 6,393★ | rising | 2026-10-05 | 2026-10-05 | adopted (M4S) | 2026-10-05 |
| Egress allowlists for agents | sandboxing | sandbox-runtime 5,438★, 1.72M npm/month | steady | 2026-10-05 | 2026-10-05 | adopted (M4S) | 2026-10-05 |
| Classifier layers (auto mode, LlamaFirewall) | prompt injection | auto mode 17% FNR; llm-guard archived | steady | 2026-10-05 | 2026-10-05 | rejected as primary control (add-on only) | 2026-10-05 |
| CaMeL / taint tracking | prompt injection | reference repo 400★, unmaintained | steady (research) | 2026-10-05 | 2026-10-05 | rejected (doesn't fit free-form coding) | 2026-10-05 |
| Enterprise MCP gateway + Code Mode (Uber) | MCP | Uber self-reported 800+ servers / 5,000+ tools; article dated 2026-10-01, re-read in full 2026-10-06 (one vendor post; no audit log in it) | rising | 2026-10-05 | 2026-10-06 | candidate (follow-up 012, small scale); per-run registry snapshot and tool metadata added to 012 Next | 2026-10-05, 2026-10-06 |
| Symphony (openai/symphony): tracker-driven orchestrator for Codex | agent orchestration | ★ 27,571, 2,867 forks, 8 open issues, Apache-2.0, v0.0.3 on 2026-09-15 (2026-10-06); "500% more landed PRs" is an unchecked vendor claim | steady (last push 2026-09-15; star growth unverified) | 2026-10-05 (operator note in 011) | 2026-10-06 | watching; M4R is ahead on stalls, hooks and caps; 4 small gaps in 011 Next | 2026-10-06 |
| Allocated port block per workspace (Conductor `CONDUCTOR_PORT`) | worktree isolation | closed source; docs read 2026-10-13 | rising | 2026-10-13 | 2026-10-13 | candidate (follow-up 018, as a SQLite port lease) | 2026-10-13 |
| Hash ports + DB-safe names (worktrunk) | worktree isolation | 9,218★, pushed 2026-10-13 | rising | 2026-10-13 | 2026-10-13 | naming rules adopted in 018; hash ports rejected (collisions) | 2026-10-13 |
| `.worktreeinclude` copy of gitignored files (Codex, Claude Code) | worktree isolation | codex 128,997★; claude-code 150,572★ (2026-10-13) | rising | 2026-10-13 | 2026-10-13 | rejected from the repo (trust, secrets); operator copy-list in 018 instead | 2026-10-13 |
| Compose project per worktree (`COMPOSE_PROJECT_NAME`) | worktree isolation | docker/compose 38,367★ | steady | 2026-10-13 | 2026-10-13 | env in 018; Docker in checks deferred (M4S) | 2026-10-13 |
| Ephemeral cloud DB branches (Neon, Supabase) | worktree isolation | neon 23,196★; supabase 111,452★ | rising | 2026-10-13 | 2026-10-13 | rejected for v1 (needs egress in offline checks) | 2026-10-13 |
| Free-port probing (get-port) | worktree isolation | 115M npm downloads/month | steady | 2026-10-13 | 2026-10-13 | rejected as primary (probe-then-bind races) | 2026-10-13 |
