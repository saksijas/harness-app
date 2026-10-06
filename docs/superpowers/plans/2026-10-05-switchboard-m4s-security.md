# Switchboard M4S (Security Hardening, the Rule of Two) Implementation Plan

> **As built (Task 18, 2026-10-06):** migration numbers in this plan are the as-built ones (M4b's final fix round took 7, so M4S is 8, M4R 9, M5 10); the plan was written for 7. Tasks 19, 20 and 21 were added during the build. What was built, and where it differs from this plan, is in the [execution record](2026-10-05-switchboard-m4s-security-execution.md).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tasks in the same wave run in parallel (one subagent each, separate worktrees off the M4S integration branch). Read "Dependency graph and waves" and "Shared files" before dispatching. Start each task as soon as its own dependencies are merged (ledger lesson 4).

## Estimate (written 2026-10-05, before any work; never edited afterwards)

| | |
|---|---|
| tasks | **18** |
| waves | **6** (0-5). Wave 0 holds three quick fixes and lands first. |
| wall-clock | **5.5–7h** from the build branch to the final record. That includes a final security review plus one fix round (~2h), and assumes no stalls. |
| basis (ledger "Rates") | wave 0: ~25 min (3 one-line-sized tasks); wave 1: ~50 min (5 small or medium tasks); wave 2: ~1h (proxy and MCP pinning are medium); wave 3: ~1h (root deploy scripts are M4-sized); wave 4: ~1h (doctor and two E2E tasks); wave 5: ~25 min (docs); final review and fixes: ~2h. A security milestone gets the top of the review band (ledger lessons 3, 6). Starting tasks on their own dependencies saves ~30–60 min (lesson 4), which brings ~6.7h down to the 5.5–7h band. |
| not in the estimate | the live checklist on the server (§16 of the spec), which needs the operator (root, real accounts); stalls from usage limits (~2–3h per overnight run when one happens) |
| weight | 18 tasks out of ~184 project tasks (≈ 10%) |

**Goal:** No Switchboard role holds all three Rule-of-Two properties (untrusted input, sensitive access, external communication or state change) without a human in the loop. Every MISSING and PARTIAL row of the audit's section A is closed:
- CI and automation config goes through the operator gate;
- the orchestrator steers runs only from user-message wakes;
- web tools are gone and Codex web search is off;
- build runs get the policy hook;
- validation is always offline;
- on servers, each role runs in its own network namespace whose only exit is a per-namespace allowlisting proxy (model hosts; plus the repo's pinned hosts for builders), with best effort on laptops, reported by doctor;
- MCP servers are pinned by definition and content hash, and a Codex account's own servers are off;
- tool profiles per role are recorded in the persona snapshot;
- workers hold no git or SSH credentials;
- a Rule-of-Two evaluator and per-role tests fail on any regression.

**Architecture:**
- New package `switchboard/egress/`: `hosts.py` (the hostname rules shared by config, render and proxy), `proxy.py` (the CONNECT-only allowlisting proxy, socket-activated), `render.py` (hosts files per namespace).
- New `runtimes/egress.py` (which namespace a run uses, the readiness check, the env for the hop) and `runtimes/tool_profiles.py`.
- New `core/mcp_pins.py` (read, canonicalise, hash, compare, pin) and `security/rule_of_two.py` (the evaluator).
- Root side in `deploy/`: `sb-netns-exec` (the only new root code: enter the namespace, drop to the worker user, rebuild the env), `egress-setup` (install hosts files, create namespaces, start units), `egress-probe`, three systemd unit templates, and updated `worker-cli`, `codex-worker-cli`, `codex-worker`, `check-worker`, `sudoers` and `switchboard.nft`.
- Migration 8 adds `mcp_pins` and `repo_guards` (as built; this plan was written for 7, which M4b's final fix round took).
- M4, M4L and M4b files get small fenced edits only.

**Tech Stack:** Python 3.13, asyncio (stdlib `asyncio.start_server` / `socket.fromfd` for the proxy), sqlite3, pydantic v2, FastAPI, bash, systemd, nftables, iproute2, util-linux `setpriv`, pytest. No new dependency.

**Spec:** `docs/superpowers/specs/2026-10-05-switchboard-m4s-security-design.md`. It has the operator intent I1-I12, the outside reviewer's input E1-E5, and the unattended decisions S1-S21, all listed for review.

**Code on disk this plan was written against:** `origin/switchboard-m4b` at `b1f3cff` (M4 + M4L + M4b; its final fix round is landing). The audit's line numbers are for `5b4ad16`, an ancestor with the same files. Names used here:
- `workflow/gitops.py`: `AGENT_CONFIG_DIRS`, `AGENT_CONFIG_FILES`, `_is_agent_config`, `symlinks_into_agent_config`;
- `orchestrator/tools.py`: `OrchestratorTools.send_to_run`, `interrupt_run`, `stop_run`, `_needs_user_message`, `_step_run`, `_user_only`;
- `runtimes/claude.py`: `_capability_hooks`, `ClaudeRuntime._open`;
- `runtimes/codex.py`: `OPERATOR_LAYERS`, `project_mcp_overrides`, `_thread_config`, `_mcp_config`, `_turn_params`, the `webSearch` branch;
- `runtimes/policy.py`: `decide`;
- `runtimes/sandbox.py`: `sandbox_settings`, `isolation_options`;
- `runtimes/env.py`: `SCRUB_ENVS`, `codex_env`;
- `core/worktrees.py`: `BUILD_GIT_CONFIG`, `build_git_env`, `readonly_git_env`;
- `core/personas.py`: `PersonaSnapshot`; `core/persona_resolve.py`: `snapshot_for`, `snapshot_for_persona`;
- `config.py`: `DEFAULT_SANDBOX_DOMAINS`, `SandboxConfig`, `RepoConfig`, `ValidationCommand`, `ValidationConfig`, `Settings`, `Config.sandbox_deny_read`;
- `workflow/intake.py`: `IntakeSource`, `SOURCES`, `register_source`, `admit_delivery`, `AdmissionRefused`;
- `workflow/validation.py`: `CommandSpec`, `LINUX_NETWORK_REFUSAL`, `MACOS_NETWORK_REFUSAL`;
- `tests/e2e/m4_harness.py` `World`; `tests/e2e/m4l_harness.py`; `tests/e2e/m4b_harness.py`.

**If M4b's final fix round moved a name, the code wins.** Find the named behaviour, keep the intent, and record the mapping in the M4S execution record.

## Global Constraints

- **Never delete anything.** That covers files, rows, tables, columns, branches, namespaces, systemd units, hosts files and scratch dirs.
  - `validation.macos_network`/`linux_network` and `DEFAULT_SANDBOX_DOMAINS` stay and are marked UNUSED or emptied.
  - A re-pinned MCP server supersedes its row.
  - `egress-setup` never removes a namespace, a unit or a hosts file; it prints "no longer wanted (left in place)".
  - Doctor fix lines say "move aside", never "remove".
- **Additive migration 8** on the M3a mechanism after M4b's versions 6 and 7. `store.SCHEMA` stays frozen. **M4R takes 9 and M5 takes 10** (spec §11).
- **Core is the only SQLite writer.** Every state change and its event share one `core.tx()`. SQLite stays on the event-loop thread. The proxy is a separate process with no database.
- **Enforcement is the network or the runtime, never the prompt** (E3). No task may close a gap by adding instructions to a prompt. Every network limit has a test against the mechanism: the proxy, the launcher argv/env, the options the runtime passes, or the refusal path.
- **No secret in the egress path** (E3). The proxy, its units, the hosts files, the launcher env and the probe never see a token, a key or a credential path. The tracker-token E2E (T17) asserts it with canaries.
- **No wildcards anywhere in egress** (E3). `egress/hosts.py` is the only hostname validator. Config, `egress render`, `egress-setup` (its own regex in bash, pinned equal by a test) and the proxy all apply it.
- **Fail closed.** A missing namespace, a stale hosts file, an unreadable MCP command, an unknown Codex layer, web search not shown as disabled, or a changed `.git/config` each refuses the start with a reason and a fix line. None of them is ever skipped.
- **Root scripts** (`sb-netns-exec`, `egress-setup`, `egress-probe`, the updated wrappers):
  - bash `set -euo pipefail`;
  - constant messages, never echoing a value;
  - exit 64 on refusal;
  - every argument validated by a regex before use;
  - every fixed path a literal;
  - `SB_*` overrides for tests only, dropped by sudo or the launcher on the host (the check-worker pattern);
  - tested through `test_deploy.py` with stub binaries on `PATH`.
- **Tests (AGENTS.md):** failure modes first, failing tests before code, E2E as the main mechanism. Each scenario writes a deterministic `tests/e2e/artifacts/m4s_*.e2e.json` (ids and SHAs aliased, no times), rewritten only with `SWITCHBOARD_UPDATE_ARTIFACTS=1`. No unit tests after code. No live network in tests: the proxy dials through an injected connector, and the live checklist is opt-in (`-m live`).
- **Shared-file edits are small and fenced** with `# M4S Task <n>` … `# end M4S Task <n>`, only where "Shared files" says.
- **Commit trailer** (blank line first): `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`. Commands from `switchboard/`: `uv run pytest -q`; `uv run ruff check . && uv run ruff format --check .`. Frontend (T11 only, schema regen): `cd web-ui && npm test && npm run build`.

## Review Focus

1. **The root launcher and setup scripts** (T10). Look for:
   - an argument that reaches `ip`, `setpriv` or a path unvalidated;
   - a namespace name that is not `sb-ro` or `sb-b-<alias>`;
   - a target outside the fixed table;
   - an env name outside the target's list;
   - a value echoed;
   - `SB_*` test overrides honoured under sudo;
   - `egress-setup` installing a line with `*`, an IP or a port;
   - a file mode looser than `root:sbproxy 0640`;
   - any `rm`.
   Expected: the refusals pinned one by one in `test_deploy.py` (T10) and exercised in scenario 4 (T17).
2. **Egress bypasses** (T7, T10, T11). Look for:
   - DNS (UDP or TCP 53, `getaddrinfo` inside the namespace);
   - IP literals in CONNECT (dotted, v6, bracketed, decimal `2130706433`, hex `0x7f000001`, octal);
   - absolute-form `GET`;
   - port 80;
   - a host that resolves to the tailnet (100.64/10), loopback, link-local metadata or ULA;
   - a trailing-dot or mixed-case host;
   - a build run that starts with no namespace;
   - a Claude sandbox domain outside the repo's hosts;
   - a run in the host namespace (backstop).
   Expected: proxy rules 1-8 (spec §5.3) and the run-start refusal, pinned in T7 and T11 and exercised by scenario 4.
3. **Repo content widening a role** (T5, T6, T12). Look for:
   - `.claude/settings.json` `permissions.allow` with `Bash(curl:*)` or `WebFetch` on a build run;
   - a `.mcp.json` server added or changed after the pin;
   - an `npx` launcher;
   - a command inside the worktree;
   - a Codex `CODEX_HOME/config.toml` server;
   - a Codex version that ignores the web-search key;
   - a `webSearch` stream item;
   - a persona whose snapshot predates M4S.
   Expected: the hook on every capability, `tools=`, the `decide` backstop, strict MCP with pinned servers only, every non-session Codex layer overridden, the effective-config check, and the run-failing backstop. Pinned in T5, T6 and T12; exercised by scenarios 3 and 5.
4. **Secrets reaching workers** (T4, T8, T11, T17). Look for:
   - a tracker token through a new intake source;
   - `SSH_AUTH_SOCK`;
   - a git credential helper (osxkeychain);
   - a canary in the launcher env, the proxy logs or the hosts files;
   - a secret in an MCP pin (env values).
   Expected: `IntakeSource.secret_envs`/`secret_dirs`, the scrub list, `credential.helper=`, `env_sha256` only. Scenario 6 checks every source.
5. **Authority of non-user wakes** (T2). Look for `send_to_run`, `interrupt_run` or `stop_run` in a `run_idle` or `routine_question` wake, and a new orchestrator tool that is in neither `USER_WAKE_TOOLS` nor `UNGATED_TOOLS`. Expected: the M4 refusal text; the Rule-of-Two test fails on an unlisted tool (T15).
6. **Operator impact of the defaults** (T3, T9, T11). Look for:
   - builders that relied on default PyPI/npm/GitHub;
   - repos with `network: true` checks;
   - a laptop operator who reads "best effort" as "enforced".
   Expected: doctor FAIL/WARN lines with exact fixes (T14); the upgrade notes (T18).

---

## File Structure

**Create (backend, under `switchboard/src/switchboard/`):**
- `egress/__init__.py`: package marker (empty).
- `egress/hosts.py`:
  - `HOST_RE`, `normalise_host`, `validate_hosts`, `is_ip_literal`;
  - `UPLOAD_CAPABLE` (S11), `DEFAULT_MODEL_HOSTS` (S10);
  - `BLOCKED_NETS` (the private ranges), `is_blocked_address`.
- `egress/proxy.py`: `ProxyServer` (`serve`, `handle`), `Decision`, `Resolver`/`Connector` protocols, the `systemd_listen_socket` helper and `main(argv)` for `switchboard egress-proxy`.
- `egress/render.py`: `namespaces_for(config)`, `ns_for_repo(alias)`, `RO_NS`, `render(config) -> dict[str, str]`, `write_staging(config, out_dir)`, `content_sha256`.
- `egress_cli.py`: `switchboard egress render|status|proxy`.
- `runtimes/egress.py`: `EgressPlan`, `EGRESS_NS_ENV = "SB_EGRESS_NS"`, `plan_for(capability, repo, config)`, `check_ready(plan, config)`, `EgressNotReady`.
- `runtimes/tool_profiles.py`: `BUILD_TOOLS`, `READ_ONLY_TOOLS`, `ORCHESTRATOR_TOOLS`, `WEB_TOOLS`, `profile_for(capability)`, `CODEX_SETTINGS`.
- `core/mcp_pins.py`:
  - `ServerDef`, `Pin`, `PinProblem`, `McpRefused`;
  - `read_claude_defs(root)`, `read_codex_defs(config_read_result)`, `canonical(defn)`;
  - `hash_files(defn, forbidden_roots)`, `check(core, repo, runtime, defs, forbidden_roots)`, `pin(core, repo, runtime, defs, by)`, `live_pins(core, repo, runtime)`.
- `security/__init__.py`, `security/rule_of_two.py`: `Legs`, `RunFacts`, `ROLE_INPUTS`, `effective_claude`, `effective_codex`, `external_of`, `evaluate`, `evaluate_orchestrator`.

**Create (deploy, `switchboard/deploy/`):**
- `sb-netns-exec`, `egress-setup`, `egress-probe` (root:root 0755);
- `switchboard-netns@.service`, `switchboard-egress@.socket`, `switchboard-egress@.service`.

**Modify (backend):**
- `config.py`: T3; T4 adds `EgressSettings`, `RepoEgress`, `RepoConfig.egress`, `Settings.egress`, `CORE_SECRETS` and the server-mode sandbox refusal; T9 adds UNUSED comments.
- `core/migrations.py` (T4).
- `core/personas.py`, `core/persona_resolve.py` (T5).
- `runtimes/policy.py` (T5).
- `runtimes/claude.py` (T5, T6, T11, T12).
- `runtimes/codex.py` (T5, T11, T12).
- `runtimes/sandbox.py` (T11).
- `runtimes/env.py` (T8).
- `core/worktrees.py` (T8, T13).
- `workflow/gitops.py`, `workflow/publication.py` (T1).
- `orchestrator/tools.py`, `orchestrator/policy.py` (T2).
- `workflow/intake.py` (T4, T9).
- `linear/intake.py` (T4).
- `workflow/validation.py` (T9).
- `orchestrator/claude_brain.py`, `core/account_health.py`, `account_cli.py` (T11).
- `web/models.py`, `web/api.py` (T11: `RunSetupOut.tools`, `.egress`).
- `repo_cli.py` (T12, T13).
- `cli.py` (T10: `egress_cli`).
- `doctor.py` (T14).
- `app.py` (T13: upgrade recording of guards).

**Modify (deploy):** `worker-cli`, `codex-worker-cli`, `sudoers`, `switchboard.nft` (T10); `codex-worker` (T8); `check-worker` (T9); `README.md` (T18).

**Create (tests, `switchboard/tests/`):**
- unit-level pins: `test_m4s_gate.py`, `test_m4s_wake.py`, `test_migration_8.py`, `test_egress_config.py`, `test_tool_profiles.py`, `test_claude_build_hook.py`, `test_egress_proxy.py`, `test_m4s_credentials.py`, `test_validation_offline.py`, `test_runtime_egress.py`, `test_mcp_pins.py`, `test_git_config_guard.py`, `test_rule_of_two.py`, `test_docs_m4s.py`;
- E2E: `e2e/m4s_harness.py`, `e2e/test_m4s_config_gate.py`, `e2e/test_m4s_orchestrator_wake.py`, `e2e/test_m4s_tools.py`, `e2e/test_m4s_git_config_guard.py`, `e2e/test_m4s_egress.py`, `e2e/test_m4s_mcp.py`, `e2e/test_m4s_secrets.py`, `e2e/test_m4s_rule_of_two.py` and `artifacts/m4s_*.e2e.json`;
- `live/test_m4s_live.py` (opt-in).

**Modify (tests):** `test_deploy.py` (T8, T9, T10, each fenced), `test_doctor.py` (T14), `test_env.py` (T8), `test_config.py` (T3).

**Docs:**
- the spec and this plan (written already);
- `docs/superpowers/plans/2026-10-05-switchboard-m4s-security-execution.md` (T18);
- `switchboard/README.md`, `switchboard/deploy/README.md`;
- `switchboard/config.example/switchboard.yaml` and `repos.yaml`;
- the roadmap and `docs/superpowers/plans/README.md` (as built, T18);
- `docs/superpowers/ledger.md` (actuals, T18).

## Task index

- Task 1: CI and automation config in the agent-config gate (wave 0)
- Task 2: Orchestrator steering only from user-message wakes (wave 0)
- Task 3: `github.com` out of the default Bash egress (wave 0)
- Task 4: Migration 8, egress configuration, hostname rules, intake secret declarations (wave 1)
- Task 5: Tool profiles in the persona snapshot; web tools off; Codex web search off (wave 1)
- Task 6: The `PreToolUse` policy hook for build runs (wave 1)
- Task 8: Credentials: env scrub and the git credential-helper reset (wave 1)
- Task 9: Validation always offline (wave 1)
- Task 7: The allowlisting egress proxy (wave 2)
- Task 11: Daemon egress wiring: namespace per run, readiness, sandbox domains, the hop env (wave 2)
- Task 12: MCP pinning; Codex account-layer servers off; strict Claude MCP (wave 2)
- Task 13: Laptop `.git/config` guard (wave 2)
- Task 10: Server namespaces, the root launcher, `egress-setup`, units, sudoers, nft, `egress render` (wave 3)
- Task 15: The Rule-of-Two evaluator (wave 3)
- Task 16: E2E: config gate, orchestrator wake, tools and hook, git-config guard (scenarios 1, 2, 3, 8) (wave 3)
- Task 14: Doctor lines (wave 4)
- Task 17: E2E: egress, MCP, secrets, Rule of Two (scenarios 4, 5, 6, 7) (wave 4)
- Task 18: Docs, deploy README and upgrade, config examples, roadmap, live checklist, execution record (wave 5, last)

## Dependency graph and waves

```text
wave 0   T1   T2   T3                         (quick fixes, no dependencies; land first)
                    │
wave 1   T4 ◄─ T3   T5   T6   T8   T9         (T5, T6, T8, T9 need nothing from M4S)
          │          │    │    │
wave 2   T7 ◄─ T4    T11 ◄─ T4 T5 T6    T12 ◄─ T4 T5 T6    T13 ◄─ T4 T8
          │           │                   │
wave 3   T10 ◄─ T4 T7 T11     T15 ◄─ T2 T5 T6 T11 T12     T16 ◄─ T1 T2 T5 T6 T13
          │                    │
wave 4   T14 ◄─ T8 T9 T10 T12 T13 T15        T17 ◄─ T7 T9 T10 T11 T12 T15
          │
wave 5   T18 ◄─ everything (last)
```

| wave | tasks (parallel) | merge order inside the wave | gate before the next wave |
|---|---|---|---|
| 0 | T1, T2, T3 | any | `uv run pytest -q` green (M4, M4L and M4b E2E included) |
| 1 | T4, T5, T6, T8, T9 | T6 before T5 (both touch `claude.py`; different fenced regions); T4 any time after T3 | full suite green |
| 2 | T7, T11, T12, T13 | T11 before T12 (both touch `claude.py` and `codex.py`) | full suite green; `npm test && npm run build` green (T11 regenerates the schema) |
| 3 | T10, T15, T16 | any (T10 owns `deploy/`, `egress_cli.py` and `cli.py`; T15 and T16 add new files only) | full suite green; `m4s_config_gate`, `m4s_orchestrator_wake`, `m4s_tools` and `m4s_git_config_guard` artifacts stable over two runs |
| 4 | T14, T17 | any | every `m4s_*.e2e.json` committed and stable over two consecutive runs; M4/M4L/M4b E2E still green |
| 5 | T18 | — | Task 18's final verification |

Each task's subagent works on its own branch from the merged result of its dependencies and merges back with `git merge --no-ff`. A wave-1 security review runs after wave 2 merges, overlapping wave 3. The final security review runs on wave 5's result.

## Shared files (who edits what)

Every edit in a shared file is fenced `# M4S Task <n>` / `# end M4S Task <n>`.

| file | Task (wave): region |
|---|---|
| `config.py` | T3 (0): `DEFAULT_SANDBOX_DOMAINS` → `()`. T4 (1): `EgressSettings`, `RepoEgress` after `StackReviewSettings`; `RepoConfig.egress`; `Settings.egress`; `CORE_SECRETS`; a `Config` validator refusing `sandbox.enabled: false` in server mode. T9 (1): UNUSED comments on `macos_network`/`linux_network` only. |
| `core/migrations.py` | T4 (1): appends version 8 |
| `workflow/intake.py` | T4 (1): `IntakeSource.secret_envs`/`secret_dirs` on the protocol and the two M4 sources. T9 (1): the `network: true` refusal inside `admit_delivery`'s repo checks. |
| `linear/intake.py` | T4 (1): `LinearSource.secret_envs`/`secret_dirs` |
| `runtimes/claude.py` | T6 (1): `_capability_hooks`. T5 (1): `tools=` in `ClaudeAgentOptions`. T11 (2): egress env and the per-run sandbox domains in `_open`. T12 (2): `strict_mcp_config=True` and pinned `mcp_servers` in `_open`. |
| `runtimes/codex.py` | T5 (1): web search off in `_thread_config`, the effective check, the `webSearch` backstop. T11 (2): egress env for the hop. T12 (2): `mcp_overrides` replacing the call to `project_mcp_overrides` (kept, marked UNUSED). |
| `runtimes/policy.py` | T5 (1): the web-tools rule at the top of `decide` |
| `runtimes/sandbox.py` | T11 (2): `allowed_domains` and `http_proxy_port` parameters |
| `runtimes/env.py` | T8 (1): scrub names |
| `core/worktrees.py` | T8 (1): `BUILD_GIT_CONFIG`. T13 (2): the guard in `add`/`add_detached`/the check checkout. |
| `core/personas.py`, `core/persona_resolve.py` | T5 (1) only |
| `workflow/gitops.py`, `workflow/publication.py` | T1 (0) only |
| `orchestrator/tools.py`, `orchestrator/policy.py` | T2 (0) only |
| `workflow/validation.py` | T9 (1) only |
| `orchestrator/claude_brain.py`, `core/account_health.py`, `account_cli.py`, `web/models.py`, `web/api.py` | T11 (2) only |
| `repo_cli.py` | T12 (2): `mcp-pin`. T13 (2): `trust-git-config`. Separate subparsers. |
| `cli.py` | T10 (3): one line registering `egress_cli.add_parsers` |
| `app.py` | T13 (2): the startup guard recording |
| `doctor.py` | T14 (4) only |
| `deploy/codex-worker` | T8 (1): the `credential.helper=` case |
| `deploy/check-worker` | T9 (1): `network` must be 0 |
| `deploy/sudoers`, `deploy/worker-cli`, `deploy/codex-worker-cli`, `deploy/switchboard.nft` | T10 (3) only |
| `tests/test_deploy.py` | T8, T9, T10: each appends its own fenced block |
| `tests/e2e/m4s_harness.py` | T16 (3) creates it. T17 (4) appends a fenced block. |

---

### Task 1: CI and automation config in the agent-config gate

**Files:**
- Modify: `switchboard/src/switchboard/workflow/gitops.py` (`AGENT_CONFIG_DIRS`/`AGENT_CONFIG_FILES` at `:514`, `_is_agent_config`)
- Modify: `switchboard/src/switchboard/workflow/publication.py` (the gate question's text, near `:661-720`)
- Test: `switchboard/tests/test_m4s_gate.py`

**Interfaces:**
- Produces:
  - `gitops.CI_CONFIG_DIRS`, `gitops.CI_CONFIG_FILES` (spec §2);
  - `_is_agent_config(path)` returns True for both sets, casefolded;
  - `symlinks_into_agent_config` covers them through `_is_agent_config`, unchanged.
- Consumes: nothing new.

```python
# M4S Task 1: CI and automation that run with credentials outside Switchboard
# (spec §2, S1). Same casefold and symlink rules as the agent set.
CI_CONFIG_DIRS = (".github", ".gitlab", ".circleci", ".buildkite", ".azure-pipelines",
                  ".woodpecker", ".husky", ".devcontainer", ".vscode")
CI_CONFIG_FILES = (".gitlab-ci.yml", ".travis.yml", "azure-pipelines.yml",
                   "bitbucket-pipelines.yml", "jenkinsfile", ".drone.yml",
                   ".woodpecker.yml", "cloudbuild.yaml", ".pre-commit-config.yaml",
                   ".envrc")
GATED_DIRS = AGENT_CONFIG_DIRS + CI_CONFIG_DIRS
GATED_FILES = AGENT_CONFIG_FILES + CI_CONFIG_FILES
# end M4S Task 1
```

`_is_agent_config` uses `GATED_DIRS`/`GATED_FILES`. The question's wording becomes "agent or CI configuration". The path list in the question is unchanged.

Failure modes to pin:
1. `.github/workflows/ci.yml`, `.GitHub/Workflows/x.yml` (case), `a/.github/x` (depth), `.github` itself (a symlink committed in its place);
2. every file in `CI_CONFIG_FILES` at the root and in a subdir, and `Jenkinsfile` spelled with a capital J;
3. a symlink `docs/x → ../.github/workflows` and an absolute-target symlink into `.gitlab/`;
4. negatives: `github/` (no dot), `src/vscode.ts`, `docs/.github.md`, `Makefile`, `package.json`, `.gitmodules`;
5. the M4 agent set still matches (no regression);
6. the question text says "agent or CI configuration".

- [ ] **Step 1: Write the failing tests**

```python
# switchboard/tests/test_m4s_gate.py
import pytest

from switchboard.workflow import gitops

GATED = [".github/workflows/ci.yml", ".GitHub/Workflows/x.yml", "a/.github/x", ".github",
         ".gitlab-ci.yml", "sub/.gitlab-ci.yml", ".circleci/config.yml", ".buildkite/p.yml",
         ".travis.yml", "azure-pipelines.yml", ".azure-pipelines/x.yml",
         "bitbucket-pipelines.yml", "Jenkinsfile", "ci/jenkinsfile", ".drone.yml",
         ".woodpecker.yml", ".woodpecker/a.yml", "cloudbuild.yaml",
         ".pre-commit-config.yaml", ".husky/pre-commit", ".devcontainer/devcontainer.json",
         ".vscode/tasks.json", ".envrc", ".claude/settings.json", ".mcp.json", "CLAUDE.md"]
FREE = ["github/x", "src/vscode.ts", "docs/.github.md", "Makefile", "package.json",
        ".gitmodules", "pyproject.toml", "src/app.py"]


@pytest.mark.parametrize("path", GATED)
def test_gated(path):
    assert gitops.agent_config_paths([path]) == [path]


@pytest.mark.parametrize("path", FREE)
def test_not_gated(path):
    assert gitops.agent_config_paths([path]) == []
```

Add `test_symlink_into_ci_dir(tmp_repo)`, which uses the M4 `symlinks_into_agent_config` fixture pattern from `test_gitops.py`: a commit with `docs/x -> ../.github/workflows` and `y -> /abs/.gitlab/ci.yml`, both reported. Add `test_question_text`, which runs the publication gate on a world with a `.travis.yml` change and checks for "agent or CI configuration".

- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4s_gate.py -q`. Expected: FAIL (CI paths not gated).
- [ ] **Step 3: Implement** the constants and the wording.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4s_gate.py tests/test_gitops.py tests/e2e/test_m4_agent_config.py -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/gitops.py switchboard/src/switchboard/workflow/publication.py switchboard/tests/test_m4s_gate.py
git commit -m "fix(switchboard): M4S gate CI and automation config behind the operator allow

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: Orchestrator steering only from user-message wakes

**Files:**
- Modify: `switchboard/src/switchboard/orchestrator/tools.py` (`send_to_run` `:762`, `interrupt_run` `:785`, `stop_run`)
- Modify: `switchboard/src/switchboard/orchestrator/policy.py` (`USER_WAKE_TOOLS`, `UNGATED_TOOLS`)
- Test: `switchboard/tests/test_m4s_wake.py`

**Interfaces:**
- Produces:
  - the three tools call `self._needs_user_message(f"{tool} on {run_id} runs")` first, before `_step_run`/`_user_only`, so a refused call never reads run state;
  - `policy.USER_WAKE_TOOLS: frozenset[str]`: `start_run`, `send_to_run`, `interrupt_run`, `stop_run`, `create_task` (its `start=true` path), `create_delivery`, `deliver_linear_issue`, the M4b stack-review start tools (by the names `orchestrator/policy.py` lists);
  - `policy.UNGATED_TOOLS: dict[str, str]`: every other tool, with the reason it is safe (read-only, routine-only, escalation).
- Consumes: M4's `WakeContext`, `_needs_user_message`.

Failure modes to pin:
1. in a `run_idle` wake, all three tools return the M4 text and the target run's status, messages and interrupts are unchanged (no `manager.send`/`interrupt`/`stop` call: assert on a spy);
2. the same in `routine_question` and `failure` wakes;
3. in a user-message wake with a known message id, all three work as before;
4. a user wake with an *unknown* message id is treated as non-user (M4 rule);
5. `USER_WAKE_TOOLS ∪ UNGATED_TOOLS` equals the set of tools the brain registers (`policy.py`'s allowed list), and their intersection is empty. A new tool must be classified.
6. M4, M4L and M4b orchestrator E2E stay green. **If a scripted brain in those suites stops a run from a non-user wake**, keep `stop_run` ungated with the reason "stopping only reduces capability" and record it in the execution record (S3's fallback).

- [ ] **Step 1: Write the failing tests** with the existing `tests/test_orchestrator_tools.py` fixture (`tools_world`) and `WakeContext(kind="run_idle")`. The classification test (failure mode 5) reads `policy.ALLOWED_MCP_TOOLS` (or whatever M4b names the brain's tool list).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_m4s_wake.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** Add one `if refused := self._needs_user_message(...): return refused` line per tool, plus the two sets.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_m4s_wake.py tests/test_orchestrator_tools.py tests/e2e -q -k "orchestrator or routine or m4"`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/orchestrator/tools.py switchboard/src/switchboard/orchestrator/policy.py switchboard/tests/test_m4s_wake.py
git commit -m "fix(switchboard): M4S orchestrator steers runs only from user-message wakes

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: `github.com` out of the default Bash egress

**Files:**
- Modify: `switchboard/src/switchboard/config.py` (`DEFAULT_SANDBOX_DOMAINS` `:33`)
- Test: append to `switchboard/tests/test_config.py` (fenced)

The one-line fix that lands first: drop `"github.com"`. T4 then empties the tuple and moves hosts per repo. Wave 0 removes the upload-capable default at once, even before the per-repo model exists.

Failure modes to pin:
1. `SandboxConfig().network_allowed_domains` has no `github.com`;
2. an explicit `sandbox.network_allowed_domains: [github.com]` in `switchboard.yaml` is still honoured (the operator's choice; T14's doctor WARNs);
3. `sandbox_settings(SandboxConfig())["network"]["allowedDomains"]` has no `github.com`.

- [ ] **Step 1: Write the failing tests.** Steps 2-4 as usual (`uv run pytest tests/test_config.py tests/test_claude_runtime.py -q`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/config.py switchboard/tests/test_config.py
git commit -m "fix(switchboard): M4S drop github.com from the default Bash egress allowlist

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: Migration 8, egress configuration, hostname rules, intake secret declarations

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py` (append version 8)
- Modify: `switchboard/src/switchboard/config.py`
- Create: `switchboard/src/switchboard/egress/__init__.py`, `switchboard/src/switchboard/egress/hosts.py`
- Modify: `switchboard/src/switchboard/workflow/intake.py` (protocol + `ConversationSource`/`FormSource`), `switchboard/src/switchboard/linear/intake.py` (`LinearSource`)
- Test: `switchboard/tests/test_migration_8.py`, `switchboard/tests/test_egress_config.py`

**Interfaces:**
- Produces:
  - migration version 8 (SQL below);
  - `egress.hosts`: `HOST_RE`, `normalise_host(raw) -> str`, `validate_hosts(raw: list[str], what: str) -> list[str]` (raises `ValueError` with the spec's wildcard message), `is_ip_literal(text) -> bool`, `BLOCKED_NETS`, `is_blocked_address(ip) -> bool`, `DEFAULT_MODEL_HOSTS: dict[str, tuple[str, ...]]`, `UPLOAD_CAPABLE: frozenset[str]`;
  - `config.RepoEgress(hosts: list[str] = [])` (validated, at most 32, no duplicates); `RepoConfig.egress: RepoEgress`;
  - `config.EgressSettings(mode: Literal["auto", "off"] = "auto", staging_dir: Path | None = None, model_hosts: dict[Literal["claude", "codex"], list[str]] = DEFAULT_MODEL_HOSTS)`; `Settings.egress`;
  - `Config` validator: server mode (`worker_user` set) with `sandbox.enabled: false` or `egress.mode: off` raises `ValueError("… required in server mode (M4S)")`;
  - `config.CORE_SECRETS(config) -> tuple[tuple[str, ...], tuple[Path, ...]]`: env names (`SECRET_ENVS`, `GITHUB_ENVS`, `LINEAR_ENVS`) and dirs/files (`gh_config_dir`, `linear_config_dir`, `telegram_token_file`, account dirs);
  - `IntakeSource` protocol gains `secret_envs: tuple[str, ...]` and `def secret_dirs(self, config) -> tuple[Path, ...]`. Conversation and form: `()`. Linear: `LINEAR_ENVS` and `(linear_config_dir,)` when set.

Migration (one statement per entry):

```python
    (
        # M4S Task 4: MCP pins and the laptop .git/config guard (M4S spec §11).
        # Additive only. M4R uses 9, M5 uses 10.
        8,
        (
            "CREATE TABLE mcp_pins ("
            " id TEXT PRIMARY KEY, repo TEXT NOT NULL, runtime TEXT NOT NULL,"
            " name TEXT NOT NULL, definition_sha256 TEXT NOT NULL,"
            " definition_json TEXT NOT NULL, env_sha256 TEXT,"
            " command_path TEXT, command_sha256 TEXT,"
            " file_args_json TEXT NOT NULL DEFAULT '[]',"
            " pinned_by TEXT NOT NULL, pinned_at TEXT NOT NULL, superseded_at TEXT)",
            "CREATE UNIQUE INDEX mcp_pins_live ON mcp_pins(repo, runtime, name)"
            " WHERE superseded_at IS NULL",
            "CREATE TABLE repo_guards ("
            " repo TEXT PRIMARY KEY, git_config_sha256 TEXT NOT NULL,"
            " recorded_at TEXT NOT NULL, recorded_by TEXT NOT NULL)",
        ),
    ),
```

`egress/hosts.py` (load-bearing):

```python
HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
                     r"(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
DEFAULT_MODEL_HOSTS = {
    "claude": ("api.anthropic.com", "console.anthropic.com", "claude.ai"),
    "codex": ("chatgpt.com", "auth.openai.com", "api.openai.com"),
}
UPLOAD_CAPABLE = frozenset({"github.com", "api.github.com", "uploads.github.com",
                            "gitlab.com", "registry.npmjs.org", "upload.pypi.org",
                            "bitbucket.org"})
BLOCKED_NETS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/4", "240.0.0.0/4",
    "::1/128", "fc00::/7", "fe80::/10", "64:ff9b::/96"))


def normalise_host(raw: str) -> str:
    h = raw.strip().casefold()
    return h[:-1] if h.endswith(".") else h


def is_ip_literal(text: str) -> bool:
    t = text.strip("[]")
    try:
        ipaddress.ip_address(t)
        return True
    except ValueError:
        pass
    try:  # inet_aton forms: 2130706433, 0x7f000001, 0177.0.0.1, 127.1
        socket.inet_aton(t)
        return True
    except OSError:
        return False


def is_blocked_address(ip: str) -> bool:
    a = ipaddress.ip_address(ip)
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped is not None:
        a = a.ipv4_mapped
    return any(a in n for n in BLOCKED_NETS)


def validate_hosts(raw: list[str], what: str) -> list[str]:
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{what}: hosts must be strings")
        if "*" in item:
            raise ValueError(f"{what} takes exact hostnames; `{item}` is a wildcard (M4S)")
        h = normalise_host(item)
        if is_ip_literal(h) or not HOST_RE.fullmatch(h):
            raise ValueError(f"{what}: `{item}` is not a hostname (no scheme, port or IP)")
        out.append(h)
    if len(set(out)) != len(out):
        raise ValueError(f"{what}: duplicate host")
    if len(out) > 32:
        raise ValueError(f"{what}: at most 32 hosts")
    return out
```

Failure modes to pin:
1. migration 8 on a fresh database and on an M4b database (version 7 with rows) is additive; the partial unique index allows a superseded row plus a live one;
2. `validate_hosts`:
   - refuses `*.npmjs.org`, `*`, `.npmjs.org`, `npmjs.org:443`, `https://pypi.org`, `1.1.1.1`, `[::1]`, `2130706433`, `0x7f000001`, `pypi`, a 254-character name and a duplicate (after casefolding);
   - accepts `PyPI.org.` as `pypi.org`;
3. `RepoConfig` with `egress.hosts: ["*.x.com"]` fails to load with the S2 message;
4. server mode with `sandbox.enabled: false` or `egress.mode: off` fails to load; a laptop with either loads;
5. `is_blocked_address`: `100.100.1.1`, `169.254.169.254`, `::ffff:127.0.0.1`, `fd7a:115c:a1e0::1` (Tailscale v6 ULA) are blocked; `104.16.0.1` is not;
6. `CORE_SECRETS` lists the gh dir, Linear dir, Telegram file and every scrub env name;
7. every source in `intake.SOURCES` (after the app registers Linear) has `secret_envs` and `secret_dirs`.

- [ ] **Step 1: Write the failing tests** (`test_migration_8.py` from the `test_migration_5.py` pattern; `test_egress_config.py` parametrized over failure modes 2-7).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_migration_8.py tests/test_egress_config.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** as above.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest -q`. Expected: PASS (the whole suite: the new validator must not break existing configs; test configs never set `worker_user` with the sandbox off).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/migrations.py switchboard/src/switchboard/config.py switchboard/src/switchboard/egress switchboard/src/switchboard/workflow/intake.py switchboard/src/switchboard/linear/intake.py switchboard/tests/test_migration_8.py switchboard/tests/test_egress_config.py
git commit -m "feat(switchboard): M4S migration 8, per-repo egress hosts, hostname rules, intake secret declarations

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: Tool profiles in the persona snapshot; web tools off; Codex web search off

**Files:**
- Create: `switchboard/src/switchboard/runtimes/tool_profiles.py`
- Modify: `switchboard/src/switchboard/core/personas.py` (`PersonaSnapshot` `:163`), `switchboard/src/switchboard/core/persona_resolve.py` (`snapshot_for` `:120`, `snapshot_for_persona` `:155`)
- Modify: `switchboard/src/switchboard/runtimes/base.py` (`RunSpec.tools: tuple[str, ...] = ()`), wherever M4 builds a `RunSpec` from a snapshot (`core/runs.py` near `snapshot_of` `:304`)
- Modify: `switchboard/src/switchboard/runtimes/policy.py` (`decide`), `switchboard/src/switchboard/runtimes/claude.py` (`ClaudeAgentOptions(tools=…)`), `switchboard/src/switchboard/runtimes/codex.py` (`_thread_config`, after thread start/resume, the `webSearch` branch `:653`)
- Test: `switchboard/tests/test_tool_profiles.py`

**Interfaces:**
- Produces:

```python
# runtimes/tool_profiles.py
WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
BUILD_TOOLS = ("Read", "Glob", "Grep", "LS", "Edit", "MultiEdit", "Write", "NotebookEdit",
               "Bash", "BashOutput", "KillShell", "TodoWrite", "Skill", "AskUserQuestion")
READ_ONLY_TOOLS = ("Read", "Glob", "Grep", "LS", "Bash", "BashOutput", "KillShell",
                   "TodoWrite", "Skill", "AskUserQuestion", "Edit", "Write")
ORCHESTRATOR_TOOLS = ("Read", "Glob", "Grep")
CODEX_SETTINGS = {"web_search": "disabled"}


def profile_for(capability: str) -> tuple[str, ...]:
    return BUILD_TOOLS if capability == "build" else READ_ONLY_TOOLS  # fail closed
```

  - `PersonaSnapshot.tools: tuple[str, ...] = ()` and `codex: dict = field(default_factory=dict)`. These are the last fields. `persona_resolve` sets `tools=profile_for(capability)` and `codex=dict(CODEX_SETTINGS)`. `from_json` fills missing `tools`/`codex` the same way from the snapshot's `capability`, and `to_json` always writes both.
  - `decide`: first line after `AskUserQuestion`: `if tool_name in WEB_TOOLS: return Decision("deny", "web tools are off for Switchboard workers (M4S)")`.
  - Claude `_open`: `tools=list(spec.tools or profile_for(spec.capability))`.
  - Codex:
    - `_thread_config` always sets `config["web_search"] = "disabled"`;
    - `_verify_web_search(conn, spec)` runs after `thread/start`/`thread/resume`. It reads `config/read` (`includeLayers: False`, effective config) and raises `CodexSetupRefused("Codex web search is not disabled …")` unless the effective `web_search` is `"disabled"` or `tools.web_search` is `False`;
    - the `webSearch` stream branch calls `self.callbacks.failed(run_id, "policy", "Codex ran a web search although it is disabled (M4S)")` and stops the session.
- Consumes: M3b `persona_resolve`, `READ_ONLY_MODES`.

Failure modes to pin:
1. each seed persona's snapshot (planner, builder, reviewer, stack reviewer) has the expected profile; no profile contains WebFetch, WebSearch or Task;
2. an old snapshot JSON (no `tools`) loads with the capability's profile, and the same for `codex`;
3. `decide("WebFetch", …, "build")` and `decide("WebSearch", …, "read_only")` are `deny`;
4. Claude options for a build run have `tools == BUILD_TOOLS` (capturing factory, as `test_claude_capability.py`);
5. Codex: the thread `config` has `web_search: "disabled"`. A fake `config/read` answering `live` → `CodexSetupRefused` before any turn. An answer without the key but with `tools.web_search: false` → accepted. Neither → refused.
6. a scripted `item/started` of type `webSearch` → the run fails `policy` and the session is closed;
7. M3b persona tests still pass (snapshot JSON gained two keys; update pinned JSON fixtures in the same commit).

- [ ] **Step 1: Write the failing tests** (`test_tool_profiles.py`, using the fixtures of `test_persona_resolution.py`, `test_claude_capability.py` and `test_codex_capability.py`).
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_tool_profiles.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest -q`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/tool_profiles.py switchboard/src/switchboard/runtimes/base.py switchboard/src/switchboard/core/personas.py switchboard/src/switchboard/core/persona_resolve.py switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/runtimes/policy.py switchboard/src/switchboard/runtimes/claude.py switchboard/src/switchboard/runtimes/codex.py switchboard/tests
git commit -m "feat(switchboard): M4S per-role tool profiles in the persona snapshot; web tools and Codex web search off

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: The `PreToolUse` policy hook for build runs

**Files:**
- Modify: `switchboard/src/switchboard/runtimes/claude.py` (`_capability_hooks` `:54-87`)
- Test: `switchboard/tests/test_claude_build_hook.py`

**Interfaces:** `_capability_hooks(spec, allow_git)` always returns `{"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use])]}`. The `if spec.capability == "build": return None` line is removed: the function now covers every capability. The docstring says why: "a repo's `permissions.allow` must not approve a call before `decide` (M4S S5)".

Failure modes to pin:
1. a build spec gets the hook;
2. the hook, given `Bash` `curl https://x` with `auto_allow_commands=("uv run pytest",)`, answers `permissionDecision: "ask"`;
3. given `WebFetch`, it answers `deny` (T5's rule; if T5 is not merged yet, assert `ask` and T5 flips the expectation in its own commit);
4. given `Edit` of `src/a.py` inside the worktree, it returns `{}` (allow continues);
5. given `Edit` of `.claude/settings.json`, it answers `ask` (protected dir, M3b);
6. given `Bash` `uv run pytest` (auto-allowed), it returns `{}`;
7. read-only behaviour unchanged (the existing tests in `test_claude_capability.py`).

- [ ] **Step 1: Write the failing tests.** Steps 2-4 as usual (`uv run pytest tests/test_claude_build_hook.py tests/test_claude_capability.py -q`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/claude.py switchboard/tests/test_claude_build_hook.py
git commit -m "fix(switchboard): M4S build runs get the PreToolUse policy hook so repo allow rules cannot pre-approve

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: Credentials: env scrub and the git credential-helper reset

**Files:**
- Modify: `switchboard/src/switchboard/runtimes/env.py` (`SCRUB_ENVS`)
- Modify: `switchboard/src/switchboard/core/worktrees.py` (`BUILD_GIT_CONFIG` `:320`)
- Modify: `switchboard/deploy/codex-worker` (the allowed `GIT_CONFIG_KEY_n` cases), `switchboard/deploy/sudoers` (comment only: "n = 0..4; n = 4 is credential.helper=")
- Test: `switchboard/tests/test_m4s_credentials.py`; append to `test_env.py` and `test_deploy.py` (fenced)

**Interfaces:**
- `runtimes.env.AGENT_SOCKET_ENVS = ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS", "GIT_ASKPASS", "GPG_AGENT_INFO")`, added to `SCRUB_ENVS`.
- `BUILD_GIT_CONFIG` gains `("credential.helper", "")` as its last pair.
- `codex-worker` accepts `credential.helper=` (an empty value) as an allowed pair.
- `readonly_git_env` is unchanged.

Failure modes to pin:
1. with `SSH_AUTH_SOCK=/tmp/agent.sock` in the daemon env, the Claude options env has `SSH_AUTH_SOCK: ""` and `codex_env` has no `SSH_AUTH_SOCK`;
2. `build_git_env` for a real repo has `GIT_CONFIG_COUNT=5` and pair 4 is `credential.helper=` with an empty value;
3. **a real git** in a temp repo whose global config (`GIT_CONFIG_GLOBAL` pointing at a file with `credential.helper = store --file=/tmp/x`) and whose system config both set a helper: run `git credential fill` with the build env plus `GIT_TERMINAL_PROMPT=0`. No helper runs: the store file is never created, and the stub helper script on `PATH` writes a marker if called;
4. `readonly_git_env` for the same repo makes `git config --get-all credential.helper` print nothing;
5. `codex-worker` (run as in `test_deploy.py` with `SB_*` test roots) accepts a build env with the 5th pair and refuses `credential.helper=store`;
6. `GIT_CONFIG_COUNT=5` is within `codex-worker`'s 1..7 bound.

- [ ] **Step 1: Write the failing tests.** Steps 2-4 (`uv run pytest tests/test_m4s_credentials.py tests/test_env.py tests/test_deploy.py tests/test_codex_git_pin_env.py -q`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/env.py switchboard/src/switchboard/core/worktrees.py switchboard/deploy/codex-worker switchboard/deploy/sudoers switchboard/tests
git commit -m "fix(switchboard): M4S scrub agent sockets and reset git credential helpers for build runs

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 9: Validation always offline

**Files:**
- Modify: `switchboard/src/switchboard/workflow/validation.py` (`CommandSpec`, the runner's launch for each mode, `:208`, `:370`, `:392`, `:395`)
- Modify: `switchboard/src/switchboard/workflow/intake.py` (`admit_delivery`'s repo checks)
- Modify: `switchboard/deploy/check-worker` (the `network` check)
- Modify: `switchboard/src/switchboard/config.py` (UNUSED comments on `macos_network`/`linux_network`)
- Test: `switchboard/tests/test_validation_offline.py`; append to `test_deploy.py`

**Interfaces:**
- `validation.NETWORK_REFUSED = "validation commands run offline (M4S); remove \`network: true\` and make the check work without the network: commit a lockfile and a vendored or cached dependency set"`.
- `validation.network_commands(validation: ValidationConfig) -> list[str]`: names of `network: true` commands.
- Admission: any such command → `AdmissionRefused(reason=f"repo {alias}: validation commands {names} ask for the network", fix=NETWORK_REFUSED)`.
- The validation step: a `network: true` command is recorded as `refused` with `NETWORK_REFUSED` and is never launched (defence in depth for a delivery admitted before the upgrade). The run passes `network=0` to every runner in every mode.
- `check-worker`: `[[ $network == 0 ]] || refuse "network must be 0 (M4S: validation is offline)"`. `--unshare-net` is always added. `LINUX_NETWORK_REFUSAL`/`MACOS_NETWORK_REFUSAL` stay (UNUSED).

Failure modes to pin:
1. a repo with one `network: true` command → `admit_delivery` refuses with reason and fix and writes nothing (row counts unchanged);
2. an already-admitted delivery reaching validation with such a command → that command `refused`, no launch (runner spy), the step's verdict follows M4's required/optional rules;
3. `macos_network: true` and `linux_network: true` change nothing (the macOS profile still has `(deny network*)`; the bwrap argv still has `--unshare-net`);
4. `check-worker run … 1 -- true` → exit 64 with the constant text; `… 0 -- true` → the stubbed bwrap argv contains `--unshare-net`;
5. the M4 validation E2E (`test_m4_validation.py`) stays green; any of its fixtures that used `network: true` are updated in this commit, with the change listed in the execution record.

- [ ] **Step 1: Write the failing tests.** Steps 2-4 (`uv run pytest tests/test_validation_offline.py tests/test_deploy.py tests/e2e/test_m4_validation.py -q`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/workflow/validation.py switchboard/src/switchboard/workflow/intake.py switchboard/src/switchboard/config.py switchboard/deploy/check-worker switchboard/tests
git commit -m "fix(switchboard): M4S validation commands always run offline; network: true is refused

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: The allowlisting egress proxy

**Files:**
- Create: `switchboard/src/switchboard/egress/proxy.py`
- Test: `switchboard/tests/test_egress_proxy.py`

**Interfaces:**
- Consumes: T4's `egress.hosts`.
- Produces:

```python
class Resolver(Protocol):
    async def resolve(self, host: str) -> list[str]: ...        # IP strings


class Connector(Protocol):
    async def open(self, ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]: ...


@dataclass(frozen=True)
class Decision:
    ns: str
    host: str
    port: int
    verdict: Literal["allow", "deny"]
    reason: str          # "ok" | "not_connect" | "bad_host" | "ip_literal" | "port" | "not_allowed"
                         # | "private_address" | "resolve_failed" | "connect_failed" | "busy"
    bytes_up: int = 0
    bytes_down: int = 0


class ProxyServer:
    def __init__(self, ns: str, hosts: frozenset[str], *, resolver: Resolver,
                 connector: Connector, log: Callable[[Decision], None],
                 max_tunnels: int = 256, head_timeout: float = 10.0,
                 idle_timeout: float = 600.0, cap_bytes: int = 2 << 30) -> None: ...
    async def handle(self, reader, writer) -> None: ...
    async def serve(self, sock: socket.socket) -> None: ...   # asyncio.start_server(sock=...)


def load_hosts(path: Path) -> frozenset[str]   # validate_hosts on every non-comment line; refuse otherwise
def systemd_listen_socket() -> socket.socket   # LISTEN_PID == getpid, LISTEN_FDS == 1, fd 3
def main(argv: list[str]) -> int               # --hosts PATH --ns NAME (--systemd-socket | --listen HOST:PORT)
```

`handle` (spec §5.3 rules 1-8):

```python
async def handle(self, reader, writer):
    if self._active >= self.max_tunnels:
        return await self._refuse(writer, 503, Decision(self.ns, "", 0, "deny", "busy"))
    self._active += 1
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.head_timeout)
        if len(head) > 8192:
            return await self._refuse(writer, 400, ...)
        line = head.split(b"\r\n", 1)[0].decode("latin-1")
        m = re.fullmatch(r"CONNECT (\S+):(\d{1,5}) HTTP/1\.[01]", line)
        if not m:
            return await self._refuse(writer, 405, ... "not_connect")
        raw_host, port = m[1], int(m[2])
        host = normalise_host(raw_host)
        if is_ip_literal(host):
            return await self._refuse(writer, 403, ... "ip_literal")
        if not HOST_RE.fullmatch(host):
            return await self._refuse(writer, 403, ... "bad_host")
        if port != 443:
            return await self._refuse(writer, 403, ... "port")
        if host not in self.hosts:
            return await self._refuse(writer, 403, ... "not_allowed")
        ips = [ip for ip in await asyncio.wait_for(self.resolver.resolve(host), 5.0)
               if not is_blocked_address(ip)]
        if not ips:
            return await self._refuse(writer, 403, ... "private_address")
        up_r, up_w = await asyncio.wait_for(self.connector.open(ips[0], 443), 10.0)
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await self._splice(reader, writer, up_r, up_w, host)   # idle timeout + byte cap
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
        ...  # log connect_failed / resolve_failed and close
    finally:
        self._active -= 1
```

The real `Resolver` is `loop.getaddrinfo(host, 443, type=SOCK_STREAM)` and the real `Connector` is `asyncio.open_connection(ip, 443)`. Tests inject both. The log line is JSON: `{"ns", "host", "port", "verdict", "reason", "up", "down", "ms"}`. It never contains request bytes beyond the parsed host and port.

Failure modes to pin (real `asyncio.start_server` on `127.0.0.1:0`, a fake resolver dict, a fake connector backed by an in-process echo server):
1. `CONNECT pypi.org:443` → 200, then bytes echo both ways; `Decision` allow with byte counts;
2. `CONNECT PyPI.ORG.:443` → 200 (normalised);
3. `example.com:443` → 403 `not_allowed`; `pypi.org:80` → 403 `port`;
4. `GET http://pypi.org/ HTTP/1.1` → 405; `GET / HTTP/1.1` → 405; a 9 KiB head → 400; a head that never ends → closed after `head_timeout` (injected 0.1 s);
5. IP literals: `1.1.1.1:443`, `[::1]:443`, `2130706433:443`, `0x7f000001:443`, `0177.0.0.1:443` → 403 `ip_literal`;
6. resolver answers `["100.100.1.1"]` (tailnet), `["169.254.169.254"]`, `["::ffff:127.0.0.1"]`, `["10.0.0.5", "104.16.0.1"]` → the first three 403 `private_address`; the mixed answer connects to `104.16.0.1` only (connector spy);
7. a resolver timeout → closed, `resolve_failed`; a connector error → closed, `connect_failed`;
8. 257 concurrent tunnels with `max_tunnels=256` → the 257th gets 503;
9. idle tunnel past `idle_timeout` (injected) → closed; past `cap_bytes` (injected 1 KiB) → closed;
10. `load_hosts` refuses a file containing `*.x.com`, `1.1.1.1` or `x.com:443`, naming the line number; it accepts `#` comments and blank lines;
11. `systemd_listen_socket` refuses when `LISTEN_PID` is not ours or `LISTEN_FDS != 1`;
12. the log lines contain no request bytes (send a CONNECT with a fake `Proxy-Authorization: canary` header: the canary is not in any log line).

- [ ] **Step 1: Write the failing tests.** Steps 2-4 (`uv run pytest tests/test_egress_proxy.py -q`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/egress/proxy.py switchboard/tests/test_egress_proxy.py
git commit -m "feat(switchboard): M4S CONNECT-only allowlisting egress proxy with private-address refusal

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 11: Daemon egress wiring: namespace per run, readiness, sandbox domains, the hop env

**Files:**
- Create: `switchboard/src/switchboard/runtimes/egress.py`, `switchboard/src/switchboard/egress/render.py`
- Modify: `switchboard/src/switchboard/runtimes/sandbox.py` (`sandbox_settings`, `isolation_options`), `switchboard/src/switchboard/runtimes/claude.py` (`_open`), `switchboard/src/switchboard/runtimes/codex.py` (the spawn env for the hop), `switchboard/src/switchboard/orchestrator/claude_brain.py`, `switchboard/src/switchboard/core/account_health.py`, `switchboard/src/switchboard/account_cli.py`
- Modify: `switchboard/src/switchboard/web/models.py`, `switchboard/src/switchboard/web/api.py` (`RunSetupOut.tools`, `.egress`), `switchboard/web-ui/openapi.json`, `switchboard/web-ui/src/api/schema.d.ts` (regenerated)
- Test: `switchboard/tests/test_runtime_egress.py`

**Interfaces:**
- Consumes: T4 (`EgressSettings`, `RepoEgress`, `DEFAULT_MODEL_HOSTS`), T5 (`RunSpec.tools`).
- Produces:

```python
# egress/render.py
RO_NS = "sb-ro"
def ns_for_repo(alias: str) -> str          # "sb-b-" + alias; ValueError unless alias matches
                                            # ^[a-z0-9][a-z0-9-]{0,23}$ (spec §5.3)
def namespaces_for(config) -> dict[str, tuple[str, ...]]   # ns -> sorted hosts; builders only for
                                                            # repos with a validation block
def render(config) -> dict[str, str]        # filename -> content ("<ns>.hosts", "namespaces")
def content_sha256(hosts: tuple[str, ...]) -> str
def write_staging(config, out_dir: Path) -> list[Path]     # 0640, atomic rename, never deletes

# runtimes/egress.py
EGRESS_NS_ENV = "SB_EGRESS_NS"
INSTALLED_DIR = Path("/etc/switchboard/egress")   # overridable in tests only
PROXY_PORT = 3128

@dataclass(frozen=True)
class EgressPlan:
    mode: Literal["netns", "laptop", "off"]
    ns: str | None                 # None on a laptop
    hosts: tuple[str, ...]         # what the proxy allows (server) or the sandbox domains (laptop)
    sandbox_domains: tuple[str, ...]   # repo hosts for builders, () for every other role
    hosts_sha256: str

def plan_for(capability: str, repo: RepoConfig | None, config: Config) -> EgressPlan
def check_ready(plan: EgressPlan, installed_dir: Path = INSTALLED_DIR) -> None
    # server: <ns>.sha256 (world-readable, written by egress-setup) exists and equals
    # plan.hosts_sha256; else raise EgressNotReady(reason, fix). Laptop: no-op.
def hop_env(plan: EgressPlan) -> dict[str, str]   # {EGRESS_NS_ENV: ns} on servers, {} on laptops
```

- `sandbox_settings(..., allowed_domains: Sequence[str] | None = None, http_proxy_port: int | None = None)`: when given, `network.allowedDomains = list(allowed_domains) + list(cfg.network_allowed_domains if builder else [])`, and `network.httpProxyPort = http_proxy_port`. Without them the output is exactly today's (callers that pass nothing are unchanged).
- `ClaudeRuntime._open`:
  - computes `plan = plan_for(spec.capability, repo, config)`. `RunSpec` gains `repo_alias: str | None = None`, set where M4 builds the spec;
  - calls `check_ready(plan)`. `EgressNotReady` raises `WorktreeError`-style, so the run fails with `error_kind="egress"`, the reason and the fix;
  - merges `hop_env(plan)` into `isolation["env"]`;
  - passes `allowed_domains=plan.sandbox_domains` and `http_proxy_port=PROXY_PORT if plan.mode == "netns" else None`;
  - writes event `run.egress {ns, hosts_sha256, mode}`.
- Codex: the same plan and check. `hop_env` is merged into the env `codex_env` builds for the `codex_worker_cli` hop (server only; the variable is read by `codex-worker-cli`, not passed to Codex: the launcher's `env -i` drops it).
- Orchestrator brain, `account_health` probes and `account_cli login` use `plan_for("read_only", None, config)`.
- `RunSetupOut.tools: list[str]` and `.egress: {mode, ns, hosts_sha256} | None`, read from the stored snapshot and the `run.egress` event. Regenerate `openapi.json` and `schema.d.ts`.

Failure modes to pin:
1. server, build, repo `platform` with hosts `[pypi.org]` → ns `sb-b-platform`, hosts = model union + `pypi.org`, sandbox domains `("pypi.org",)`;
2. server, read-only (plan, review, stack review) → `sb-ro`, model hosts only, sandbox domains `()`;
3. laptop → mode `laptop`, ns None, sandbox domains as above, `hop_env` empty;
4. `check_ready`: a missing `<ns>.sha256` → `EgressNotReady` with the exact fix line; a stale sha → the same with "hosts changed"; a matching sha → ok;
5. a server Claude build run with the namespace missing → the run fails `egress` and **no client is constructed** (capturing factory never called);
6. the Claude options env has `SB_EGRESS_NS=sb-b-platform` on servers and no `SB_EGRESS_NS` on laptops; the sandbox has `allowedDomains == ["pypi.org"]` and `httpProxyPort == 3128` on servers;
7. a read-only Claude run on a laptop has `allowedDomains == []`;
8. `ns_for_repo("Bad_Alias")` raises; `namespaces_for` skips repos without a validation block and refuses a repo whose alias does not fit the namespace pattern, naming it (doctor reports it, T14);
9. `render` output is byte-identical for the same config (sorted, `\n`-terminated, header `# sha256 <hex>`); `write_staging` never deletes an existing file for a repo that left the config;
10. the orchestrator brain and account probes carry `SB_EGRESS_NS=sb-ro` on servers;
11. `RunSetupOut` serialises `tools` and `egress`; `test_openapi.py` passes after the regen.

- [ ] **Step 1: Write the failing tests.** Steps 2-4 (`uv run pytest tests/test_runtime_egress.py tests/test_claude_runtime.py tests/test_codex_runtime.py tests/test_claude_brain.py tests/test_openapi.py -q`; `cd web-ui && npm test && npm run build`).
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/runtimes/egress.py switchboard/src/switchboard/egress/render.py switchboard/src/switchboard/runtimes/sandbox.py switchboard/src/switchboard/runtimes/claude.py switchboard/src/switchboard/runtimes/codex.py switchboard/src/switchboard/runtimes/base.py switchboard/src/switchboard/orchestrator/claude_brain.py switchboard/src/switchboard/core/account_health.py switchboard/src/switchboard/account_cli.py switchboard/src/switchboard/web switchboard/web-ui/openapi.json switchboard/web-ui/src/api/schema.d.ts switchboard/tests
git commit -m "feat(switchboard): M4S each run gets its role's egress namespace, readiness check and sandbox domains

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 12: MCP pinning; Codex account-layer servers off; strict Claude MCP

**Files:**
- Create: `switchboard/src/switchboard/core/mcp_pins.py`
- Modify: `switchboard/src/switchboard/runtimes/claude.py` (`_open`: strict always, pinned servers), `switchboard/src/switchboard/runtimes/codex.py` (`mcp_overrides`, `_thread_config`, `_mcp_config`), `switchboard/src/switchboard/repo_cli.py` (`mcp-pin`)
- Test: `switchboard/tests/test_mcp_pins.py`

**Interfaces:**
- Consumes: T4's `mcp_pins` table.
- Produces:

```python
@dataclass(frozen=True)
class ServerDef:
    name: str
    transport: Literal["stdio", "http", "sse"]
    command: str | None
    args: tuple[str, ...]
    url: str | None
    env: dict[str, str]
    cwd: str | None

def read_claude_defs(root: Path) -> list[ServerDef]          # <root>/.mcp.json; strict shape
def read_claude_defs_at(repo: RepoConfig, rev: str) -> list[ServerDef]   # `git show rev:.mcp.json`
def read_codex_defs(config_read: Any, *, layers: frozenset[str]) -> list[ServerDef]
def canonical(d: ServerDef) -> dict            # env KEYS only, sorted
def forbidden_roots(config: Config, *extra: Path) -> tuple[Path, ...]
    # worktree_root, every repo path, /tmp, /var/tmp, /dev/shm, worker homes (pwd), $HOME/.cache
def hash_files(d: ServerDef, roots: tuple[Path, ...]) -> tuple[str | None, str | None, list[dict]]
    # (command_path, command_sha256, file_args); raises PinProblem on: relative command,
    # a launcher (npx, npm, pnpm, yarn, bunx, uvx, pipx, pip, uv, docker, podman), a path under a
    # forbidden root, an unreadable or non-regular file, a symlink resolving under a forbidden root
def check(core, repo: str, runtime: str, defs: list[ServerDef], roots) -> None
    # raises McpRefused(reason, fix) when any def is unpinned or differs (definition, env_sha256,
    # command_sha256, any file arg sha256)
def pin(core, repo: str, runtime: str, defs: list[ServerDef], by: str) -> list[Pin]
    # one tx: supersede changed live rows, insert new rows, events mcp.pinned / mcp.pin_superseded
def live_pins(core, repo: str, runtime: str) -> dict[str, Pin]
```

**Claude** (`_open`):
- `strict_mcp_config=True` always.
- `allow_mcp`: `defs = read_claude_defs(spec.cwd)`; `check(...)` (`McpRefused` fails the run, `error_kind="mcp"`); `mcp_servers = {d.name: to_sdk(d) for d in defs} | worker_server`.
- Not `allow_mcp`: today's worker server only.

**Codex:**
- `mcp_overrides(result, pinned: dict[str, Pin]) -> dict` replaces the call to `project_mcp_overrides` (kept, marked `UNUSED`). It walks every layer.
  - `sessionFlags` is skipped (Switchboard's own).
  - Unknown types raise, as today.
  - Every `mcp_servers` entry not in `pinned`, from **any** other layer (`user` included), gets `{command|url, enabled: False}`. Entries in `pinned` are checked through `check` (the run's `config/read` is the source).
- `_thread_config` always computes overrides (not only when `allow_mcp` is false). `pinned` is `{}` unless `allow_mcp`.

**`switchboard repo mcp-pin <alias> [--runtime claude|codex] [--yes] [--list]`**:
- reads the definitions at `origin/<default_branch>` (claude: `read_claude_defs_at`; codex: `.codex/config.toml` at that rev, parsed with `tomllib`, `mcp_servers` table only);
- prints a table (name, transport, command, sha256, file args);
- asks "Pin these N servers for <alias>? [y/N]" (or `--yes`) and calls `pin`;
- refuses when `allow_mcp` is false for the repo, with "set allow_mcp: true in repos.yaml first".

Failure modes to pin:
1. `.mcp.json` with an unknown top-level key, a non-dict server or a missing `command`/`url` → `ValueError` naming it (fail closed, the run refuses);
2. `hash_files`:
   - refuses `npx -y x`, `uvx x`, a relative `./server`, `/tmp/x`, a command inside the worktree, and a symlink in `/usr/local/bin` pointing into the worktree;
   - accepts `/usr/local/bin/srv --config /etc/srv.toml` and hashes both;
3. pin then check → ok;
4. the command's bytes change → `McpRefused` naming `command sha256`;
5. a new server added → "not pinned"; an arg changed → "definition differs";
6. env value changed → "env differs", and the DB row holds `env_sha256` but no value (`SELECT definition_json` has no canary);
7. re-pin → the old row has `superseded_at`, one live row, two events, no row deleted;
8. Claude: an `allow_mcp: false` run has `strict_mcp_config=True` and only the worker server; an `allow_mcp: true` run with a pinned `db` has `mcp_servers` keys `{"db", "switchboard_worker"}` and strict on; an unpinned one fails `mcp` before the client is built;
9. Codex `mcp_overrides`:
   - a `user` layer with `evil` → `evil: {command, enabled: False}`;
   - a `project` layer with pinned `db` (allow_mcp) → no override for `db`;
   - an unpinned project `x` → overridden;
   - a `sessionFlags` layer → untouched;
   - an unknown layer type → `ValueError`;
10. `repo mcp-pin` refuses when `allow_mcp` is false; `--list` prints live pins; `--yes` pins without a prompt.

- [ ] **Step 1: Write the failing tests** (temp "system" dir for commands, outside the forbidden roots: `tmp_path_factory` plus a `forbidden_roots` that does not include it).
- [ ] **Steps 2-4.** Run: `uv run pytest tests/test_mcp_pins.py tests/test_codex_runtime.py tests/test_claude_runtime.py -q`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/mcp_pins.py switchboard/src/switchboard/runtimes/claude.py switchboard/src/switchboard/runtimes/codex.py switchboard/src/switchboard/repo_cli.py switchboard/tests/test_mcp_pins.py
git commit -m "feat(switchboard): M4S pin MCP servers by definition and content hash; Codex account servers off

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 13: Laptop `.git/config` guard

**Files:**
- Modify: `switchboard/src/switchboard/core/worktrees.py` (before each daemon `git worktree add`: `add`, `add_detached` `:619`, and the check checkout's creation, wherever M4 creates it)
- Modify: `switchboard/src/switchboard/repo_cli.py` (`trust-git-config`; `repo add` records the guard)
- Modify: `switchboard/src/switchboard/app.py` (startup: record a guard for every repo without one, `recorded_by='upgrade'`, laptop mode only)
- Test: `switchboard/tests/test_git_config_guard.py`

**Interfaces:**
- `worktrees.git_config_sha256(git_dir: Path) -> str`: sha256 of the bytes of `<git_dir>/config`, opened with `O_NOFOLLOW`. A symlink or a non-regular file raises `WorktreeError`.
- `worktrees.guard_git_config(core, repo: RepoConfig, config: Config) -> None`: a no-op in server mode. On a laptop it compares with `repo_guards` and raises `WorktreeError(GUARD_MESSAGE.format(...))` on a mismatch. A missing row records one (`recorded_by='upgrade'`) and passes.
- `repo_cli`: `switchboard repo trust-git-config <alias>` prints the `git config --list --show-origin` lines that changed, if a previous copy is known (it is not: only the hash is stored, so it prints the current list), asks for confirmation, and records with `recorded_by='operator'` and event `repo.git_config_trusted`.

Failure modes to pin:
1. laptop: a build run (scripted) writes `[filter "x"] clean = touch PWNED` into `.git/config` → the next `add_detached` raises with the trust fix, and **no `PWNED` file exists** (the filter never ran because git was never invoked);
2. after `trust-git-config` the same call passes;
3. server mode: a changed config does not trigger the guard (chattr is the server's control);
4. `.git/config` replaced by a symlink → refused;
5. startup records guards for repos without one, exactly once (a second start writes nothing).

- [ ] **Steps 1-4.** Run: `uv run pytest tests/test_git_config_guard.py tests/test_gitops.py tests/test_worktrees*.py -q`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/core/worktrees.py switchboard/src/switchboard/repo_cli.py switchboard/src/switchboard/app.py switchboard/tests/test_git_config_guard.py
git commit -m "feat(switchboard): M4S laptop guard refuses git worktree add after .git/config changed

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: Server namespaces, the root launcher, `egress-setup`, units, sudoers, nft, `egress render`

**Files:**
- Create: `switchboard/deploy/sb-netns-exec`, `switchboard/deploy/egress-setup`, `switchboard/deploy/egress-probe`, `switchboard/deploy/switchboard-netns@.service`, `switchboard/deploy/switchboard-egress@.socket`, `switchboard/deploy/switchboard-egress@.service`
- Create: `switchboard/src/switchboard/egress_cli.py` (`egress render|status|proxy`)
- Modify: `switchboard/deploy/worker-cli`, `switchboard/deploy/codex-worker-cli`, `switchboard/deploy/sudoers`, `switchboard/deploy/switchboard.nft`, `switchboard/src/switchboard/cli.py`
- Test: append to `switchboard/tests/test_deploy.py` (fenced `# M4S Task 10`), `switchboard/tests/test_egress_cli.py`

**Interfaces:**
- Consumes: T7 (`switchboard egress-proxy` = `egress_cli proxy` → `proxy.main`), T11 (`render`, `EGRESS_NS_ENV`, `PROXY_PORT`).
- Produces: the deploy files below. `egress_cli`:
  - `render [--out DIR]` (default `settings.egress.staging_dir`; on a laptop it prints "egress namespaces are for server mode" and exits 0);
  - `status` (namespaces, installed sha vs wanted, socket state via `systemctl is-active`, or "laptop best effort");
  - `proxy --ns --hosts (--systemd-socket | --listen)`.

`sb-netns-exec` (load-bearing; root):

```bash
#!/bin/bash
# Installed as /usr/local/libexec/switchboard/sb-netns-exec (root:root 0755). M4S:
# the only way a worker CLI enters its role's network namespace (spec §5.3).
#   sb-netns-exec <ns> <claude|codex|probe> -- <args...>
# Runs as root through sudo (deploy/sudoers). Enters the namespace, drops to the
# target's fixed worker user with no capabilities and no_new_privs, rebuilds the
# environment from a fixed list, and execs the target's fixed wrapper. Constant
# messages; exit 64 = refused. SB_NETNS_DIR / SB_EGRESS_DIR exist for tests only:
# sudo's env_reset drops them (only the names in Defaults! env_keep survive).
set -euo pipefail
refuse() { echo "sb-netns-exec: $1" >&2; exit 64; }
NETNS_DIR="${SB_NETNS_DIR:-/run/netns}"
EGRESS_DIR="${SB_EGRESS_DIR:-/etc/switchboard/egress}"
(( $# >= 3 )) || refuse "usage: sb-netns-exec <ns> <claude|codex|probe> -- <args>"
ns=$1 target=$2
shift 2
[[ ${1:-} == "--" ]] || refuse "missing --"
shift
[[ $ns =~ ^sb-(ro|b-[a-z0-9][a-z0-9-]{0,23})$ ]] || refuse "bad namespace name"
[[ -e "$NETNS_DIR/$ns" ]] || refuse "namespace is not installed"
[[ -z "${SB_NETNS_DIR:-}" ]] && { [[ $(stat -f -c %T -- "$NETNS_DIR/$ns") == nsfs ]] || refuse "not a network namespace"; }
[[ -f "$EGRESS_DIR/$ns.hosts" ]] || refuse "namespace has no hosts file; run egress-setup"
LIB=/usr/local/libexec/switchboard
case $target in
  claude) user=sbworker wrapper=$LIB/claude-worker
          keep=(CLAUDE_CONFIG_DIR CLAUDE_CODE_ENTRYPOINT CLAUDE_AGENT_SDK_VERSION
                CLAUDE_CODE_SDK_READS_SESSION_STATE CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING PWD) ;;
  codex)  user=sbcodex wrapper=$LIB/codex-worker
          keep=(CODEX_HOME PWD TMPDIR) ;;
  probe)  user=sbworker wrapper=$LIB/egress-probe
          keep=() ;;
  *) refuse "unknown target" ;;
esac
# The git pin, as deploy/sudoers keeps it today (validated again by the wrappers).
keep+=(GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_CONFIG_NOSYSTEM GIT_CONFIG_GLOBAL
       GIT_OPTIONAL_LOCKS GIT_PAGER GIT_CONFIG_COUNT GIT_NO_REPLACE_OBJECTS GIT_GRAFT_FILE)
for i in 0 1 2 3 4 5 6; do keep+=("GIT_CONFIG_KEY_$i" "GIT_CONFIG_VALUE_$i"); done
envs=()
for name in "${keep[@]}"; do
  [[ -n "${!name+x}" ]] && envs+=("$name=${!name}")
done
home=$(getent passwd "$user" | cut -d: -f6) || refuse "worker user missing"
proxy=http://127.0.0.1:3128
envs+=("HOME=$home" "USER=$user" "LOGNAME=$user" "PATH=/usr/local/bin:/usr/bin:/bin"
       "HTTPS_PROXY=$proxy" "HTTP_PROXY=$proxy" "https_proxy=$proxy" "http_proxy=$proxy"
       "NO_PROXY=" "no_proxy=" "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1")
exec ip netns exec "$ns" setpriv --reuid="$user" --regid="$user" --init-groups \
  --inh-caps=-all --bounding-set=-all --no-new-privs -- \
  /usr/bin/env -i "${envs[@]}" "$wrapper" "$@"
```

`egress-probe` (runs as sbworker inside a namespace; prints one JSON line, never a value from the environment):

```bash
#!/bin/bash
# M4S: doctor's `egress probe` and live checklist L4. Five checks inside the namespace.
set -euo pipefail
exec /usr/bin/python3 -I - "$@" <<'PY'
import json, socket
r = {}
def connect(host):
    s = socket.create_connection(("127.0.0.1", 3128), 5)
    s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
    return s.recv(64).split(b" ")[1].decode()
# Fixed host: the probe never reads the hosts file (0640, unreadable to sbworker).
try: r["allowed_connect"] = connect("api.anthropic.com")
except Exception as e: r["allowed_connect"] = type(e).__name__
try: r["denied_connect"] = connect("example.com")
except Exception as e: r["denied_connect"] = type(e).__name__
try: socket.create_connection(("1.1.1.1", 443), 3); r["direct_tcp"] = "open"
except OSError: r["direct_tcp"] = "blocked"
try:
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.settimeout(3)
    u.sendto(b"\0" * 12, ("1.1.1.1", 53)); u.recv(1); r["udp_dns"] = "open"
except OSError: r["udp_dns"] = "blocked"
try: socket.getaddrinfo("pypi.org", 443); r["resolver"] = "works"
except OSError: r["resolver"] = "blocked"
print(json.dumps(r, sort_keys=True))
PY
```

Expected output: `{"allowed_connect": "200", "denied_connect": "403", "direct_tcp": "blocked", "resolver": "blocked", "udp_dns": "blocked"}`.
`egress-setup` (root):
1. Read `${SB_STAGING:-/srv/switchboard/egress-staging}/namespaces`. Each line must match the namespace regex.
2. For each namespace: read `<ns>.hosts` from staging. Every non-comment line must match `^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$`, the same rule as `egress/hosts.HOST_RE`; a test reads both and asserts they are equal. No `*`, no IP-only names: the regex needs a letter-or-digit label chain, and a dotted-quad passes the regex, so it is also refused by a separate `^[0-9.]+$` check.
3. Install it with `install -m 0640 -o root -g sbproxy` into `/etc/switchboard/egress/<ns>.hosts`, and write `<ns>.sha256` (0644) with the header's sha after recomputing it with `sha256sum` (it must equal the header, else refuse).
4. Run `systemctl enable --now switchboard-netns@<ns>.service switchboard-egress@<ns>.socket`, and `systemctl try-restart switchboard-egress@<ns>.service` when the file changed.
5. Write `/etc/netns/<ns>/resolv.conf` (empty, 0644).
6. Print namespaces installed under `/etc/switchboard/egress/` but no longer listed as "no longer wanted: <ns> (left in place)".

It never runs `rm`, `ip netns del` or `systemctl disable`.

Units:

```ini
# switchboard-netns@.service
[Unit]
Description=Switchboard egress namespace %i
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'ip netns list | grep -qx "%i\\( .*\\)\\?" || ip netns add %i'
ExecStart=/usr/sbin/ip -n %i link set lo up
[Install]
WantedBy=multi-user.target

# switchboard-egress@.socket
[Unit]
Description=Switchboard egress proxy socket in %i
Requires=switchboard-netns@%i.service
After=switchboard-netns@%i.service
[Socket]
ListenStream=127.0.0.1:3128
NetworkNamespacePath=/run/netns/%i
[Install]
WantedBy=sockets.target

# switchboard-egress@.service
[Unit]
Description=Switchboard egress proxy for %i
Requires=switchboard-egress@%i.socket
[Service]
User=sbproxy
Group=sbproxy
ExecStart=/opt/switchboard/venv/bin/switchboard egress proxy --ns %i --hosts /etc/switchboard/egress/%i.hosts --systemd-socket
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
Restart=on-failure
```

`worker-cli` (and `codex-worker-cli` with `codex`):

```bash
if [[ -n "${SB_EGRESS_NS:-}" ]]; then
  exec /usr/bin/sudo -n -- /usr/local/libexec/switchboard/sb-netns-exec "$SB_EGRESS_NS" claude -- "$@"
fi
exec /usr/bin/sudo -n -u sbworker -- /usr/local/libexec/switchboard/claude-worker "$@"
```

`sudoers` appends:

```text
# M4S: worker CLIs enter their role's network namespace through the root launcher.
Defaults!/usr/local/libexec/switchboard/sb-netns-exec env_keep += "<union of the claude-worker and codex-worker lists>"
switchboard ALL=(root) NOPASSWD: /usr/local/libexec/switchboard/sb-netns-exec
```

`switchboard.nft` appends to the `output` chain: `meta skuid { "sbworker", "sbcodex" } oif != "lo" drop`.

Failure modes to pin (`test_deploy.py`, with stub `ip`, `setpriv`, `env`, `getent`, `stat`, `systemctl` and `install` on `PATH` that record argv and env into a file; `SB_NETNS_DIR`/`SB_EGRESS_DIR`/`SB_STAGING` at temp dirs):

Launcher:
1. refuses (exit 64, constant text, the stdout/stderr contain no argument value):
   - `sb-ro claude` without `--`;
   - `sb-x claude --`, `sb-b-UPPER claude --`, `sb-b-$(id) claude --`, `../sb-ro claude --`;
   - a namespace not in `SB_NETNS_DIR`;
   - a namespace without a hosts file;
   - target `bash`;
2. `sb-b-platform claude -- -p x` with `CLAUDE_CONFIG_DIR`, `GIT_DIR`, `SWITCHBOARD_TELEGRAM_TOKEN=canary`, `SSH_AUTH_SOCK=x`, `HTTPS_PROXY=http://evil` and `LD_PRELOAD=x` in its env → the recorded `ip` argv is exactly `netns exec sb-b-platform setpriv --reuid=sbworker … -- /usr/bin/env -i … /usr/local/libexec/switchboard/claude-worker -p x`. The env list has `CLAUDE_CONFIG_DIR`, `GIT_DIR`, the proxy variables equal to `http://127.0.0.1:3128`, `NO_PROXY=` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`. It does **not** have `canary`, `SSH_AUTH_SOCK`, `http://evil` or `LD_PRELOAD`.
3. `codex` maps to `sbcodex` and `codex-worker` with `CODEX_HOME`/`TMPDIR`; `probe` maps to `egress-probe` with no worker env.

`egress-setup`:
4. refuses a staging `namespaces` line `sb-b-A`; refuses a hosts file with `*.npmjs.org`, `1.1.1.1`, `pypi.org:443`, or a header sha that does not match the content;
5. installs files with the recorded `install -m 0640 -o root -g sbproxy`; writes `<ns>.sha256`; calls `systemctl enable --now` for both units; prints "no longer wanted" for an installed namespace missing from staging; **the recorded command log contains no `rm`, `netns del` or `disable`**.

Units and sudoers:
6. the socket unit contains `NetworkNamespacePath=/run/netns/%i` and `ListenStream=127.0.0.1:3128`;
7. the service runs as `sbproxy` with an empty `CapabilityBoundingSet=`;
8. `visudo -cf` style parse (the existing `test_deploy.py` sudoers checks) passes. The launcher's `env_keep` is a superset of both wrappers' lists. `SB_NETNS_DIR`, `SB_EGRESS_DIR` and `SB_STAGING` are not kept.

Hop wrappers and nft:
9. `worker-cli` with `SB_EGRESS_NS=sb-ro` execs `sudo -n -- …/sb-netns-exec sb-ro claude -- args`; without it, today's line;
10. `switchboard.nft` has the backstop rule and keeps the API-port rule;
11. `egress-setup`'s host regex equals `HOST_RE.pattern` minus the length lookahead (a test extracts and compares).

`egress_cli`:
12. `render` writes the staging files (T11's `write_staging`); on a laptop config it prints the server-only line; `status` reports drift when `<ns>.sha256` differs.

- [ ] **Step 1: Write the failing tests.**
- [ ] **Step 2: Run to verify failure.** Run: `cd switchboard && uv run pytest tests/test_deploy.py tests/test_egress_cli.py -q -k m4s`. Expected: FAIL.
- [ ] **Step 3: Implement** the scripts, units, CLI and the sudoers and nft edits.
- [ ] **Step 4: Run tests.** Run: `cd switchboard && uv run pytest tests/test_deploy.py tests/test_egress_cli.py -q` and `shellcheck deploy/sb-netns-exec deploy/egress-setup deploy/egress-probe deploy/worker-cli deploy/codex-worker-cli` if `shellcheck` is installed (record if not). Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add switchboard/deploy switchboard/src/switchboard/egress_cli.py switchboard/src/switchboard/cli.py switchboard/tests/test_deploy.py switchboard/tests/test_egress_cli.py
git commit -m "feat(switchboard): M4S per-role network namespaces with socket-activated proxies and the root launcher

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 15: The Rule-of-Two evaluator

**Files:**
- Create: `switchboard/src/switchboard/security/__init__.py`, `switchboard/src/switchboard/security/rule_of_two.py`
- Test: `switchboard/tests/test_rule_of_two.py`

**Interfaces:**
- Consumes: T2 (`USER_WAKE_TOOLS`, `UNGATED_TOOLS`), T5 (profiles, `CODEX_SETTINGS`), T6 (hook), T11 (`EgressPlan`), T12 (pins).
- Produces:

```python
ROLE_INPUTS: dict[str, tuple[str, ...]] = {
    "planner": ("brief", "brief_linear_issue_untrusted", "repo"),
    "builder": ("brief", "brief_linear_issue_untrusted", "plan", "review_packet",
                "routine_answer", "repo"),
    "reviewer": ("diff", "packet", "checklist", "repo"),
    "stack_reviewer": ("pr_title_untrusted", "pr_body_untrusted", "commits_untrusted",
                       "paths_untrusted", "repo"),
    "orchestrator": ("worker_message", "routine_question", "run_summary", "repo"),
}

@dataclass(frozen=True)
class RunFacts:
    role: str
    capability: str
    tools: frozenset[str]
    has_policy_hook: bool
    mcp_servers: frozenset[str]
    pinned_mcp: frozenset[str]
    sandbox_domains: frozenset[str]
    egress_hosts: frozenset[str]          # what the namespace proxy allows (server) or domains (laptop)
    codex_web_search: str | None          # None for Claude
    codex_network_access: bool | None
    writes_worktree: bool

def effective_claude(role, options, *, plan: EgressPlan, pinned: frozenset[str]) -> RunFacts
def effective_codex(role, thread_params, turn_params, thread_config, *, plan, pinned) -> RunFacts
def external_of(f: RunFacts, model_hosts: frozenset[str], repo_hosts: frozenset[str]) -> tuple[str, ...]
    # "tool:WebFetch", "tool:WebSearch", "codex:web_search=live", "mcp:<unpinned>",
    # "host:<h>" for egress_hosts or sandbox_domains outside model_hosts ∪ (repo_hosts if builder else ∅),
    # "no_policy_hook", "codex:network_access"
def evaluate(f: RunFacts, model_hosts, repo_hosts) -> Legs
def evaluate_orchestrator(registered: frozenset[str], refused_in_non_user_wake: frozenset[str]) -> Legs
    # external = tools in neither set, plus USER_WAKE_TOOLS members that did not refuse
```

`Legs` is as in spec §9. `sensitive_access` is derived from `writes_worktree` (build), `"reads_repo"` (all roles) and `"steers_runs"` (orchestrator). Read access to the repo counts as B for every role, the strict reading. That is why C must be empty for every role, and why the builder's C is limited to operator-chosen hosts, which `external_of` does not count.

Failure modes to pin:
1. `ROLE_INPUTS` labels equal the fence labels the composers use (`prompting` constants and `stack/prompts.py` labels); a renamed label fails the test;
2. a builder `RunFacts` with WebFetch → `violates()` True with `tool:WebFetch`;
3. a reviewer with `codex_web_search="live"` → True;
4. a builder whose `egress_hosts` includes a host outside model ∪ repo hosts → True;
5. a read-only role with any repo host → True (read-only roles get model hosts only);
6. `has_policy_hook=False` → `no_policy_hook` (any role);
7. an MCP server not in `pinned_mcp` (other than `switchboard_worker`) → True;
8. the orchestrator with a registered tool in neither set, or with `send_to_run` not refusing → True;
9. clean facts for every role → `violates()` False.

- [ ] **Steps 1-4.** Run: `uv run pytest tests/test_rule_of_two.py -q`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/security switchboard/tests/test_rule_of_two.py
git commit -m "feat(switchboard): M4S Rule-of-Two evaluator over the options the runtimes really build

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 16: E2E: config gate, orchestrator wake, tools and hook, git-config guard (scenarios 1, 2, 3, 8)

**Files:**
- Create: `switchboard/tests/e2e/m4s_harness.py` (subclasses M4's `World` the way `m4l_harness.py` does; adds `server_mode(staging, installed)` and `laptop_mode()` world variants, a capturing Claude client factory and a fake Codex RPC with `config/read` answers, canary helpers)
- Create: `switchboard/tests/e2e/test_m4s_config_gate.py`, `test_m4s_orchestrator_wake.py`, `test_m4s_tools.py`, `test_m4s_git_config_guard.py`, and the four artifacts

Scenarios as in spec §15 rows 1, 2, 3 and 8. Each artifact records:
- `m4s_config_gate`: per world, the changed paths, the gate question's path list and text, the operator's answer, and whether a push happened;
- `m4s_orchestrator_wake`: per (wake kind, tool), `refused|ok` and the target run's status before and after;
- `m4s_tools`: per role, `tools`, whether the hook is present, the hook answers for the probe calls, the Codex thread config's `web_search`, and the `webSearch` backstop outcome;
- `m4s_git_config_guard`: the refusal text (paths aliased), whether the marker file exists (false), and the result after trust.

- [ ] **Step 1: Write the harness smoke test** (`test_m4s_harness_smoke.py`: one world each mode boots, a run is captured).
- [ ] **Step 2: Write the four scenarios**; run them twice with `SWITCHBOARD_UPDATE_ARTIFACTS=1` once, then without, and confirm the artifacts are stable.
- [ ] **Step 3: Commit**

```bash
git add switchboard/tests/e2e/m4s_harness.py switchboard/tests/e2e/test_m4s_*.py switchboard/tests/e2e/artifacts/m4s_config_gate.e2e.json switchboard/tests/e2e/artifacts/m4s_orchestrator_wake.e2e.json switchboard/tests/e2e/artifacts/m4s_tools.e2e.json switchboard/tests/e2e/artifacts/m4s_git_config_guard.e2e.json
git commit -m "test(switchboard): M4S E2E config gate, orchestrator wake, tools and hook, git-config guard

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 14: Doctor lines

**Files:**
- Modify: `switchboard/src/switchboard/doctor.py` (a new `security_checks(config, runner, *, home)` wired into `run_checks` at `:1481`)
- Test: append to `switchboard/tests/test_doctor.py` (fenced)

**Interfaces:** the lines of spec §13, each a `Check(name, status, detail, fix)`:
- `egress namespaces`, `egress probe` and `egress backstop` (server). The probe runs `sb-netns-exec <ns> probe --` through `runner` as root, for `sb-ro` and every builder namespace, and parses the JSON line.
- `egress` (laptop WARN, the exact §5.5 text).
- `upload-capable hosts`, `validation network`, `sandbox` (server).
- `worker credentials` (server): §7.1, reading the worker homes from `pwd.getpwnam` as root, with paths overridable in tests.
- `git credential helper` (laptop).
- `codex account mcp`: parse each Codex account's `config.toml` with `tomllib` (server: through the M3c `probe` pattern as sbcodex when the file is unreadable to root-squash setups; else directly).
- `mcp pins`: T12's `read_*_defs_at` + `check`.
- `git config guard` (laptop).
- `rule of two`: runs T15 over options built by the real runtimes with a capturing factory (no CLI started); FAIL names the role and legs.

Failure modes to pin (one test per line, ok and not-ok, with injected runners and temp homes):
1. a probe answering `direct_tcp: "open"` → FAIL naming `direct_tcp`;
2. a stale `<ns>.sha256` → FAIL with the render + setup fix;
3. a missing backstop rule (runner returns an `nft list` without it) → FAIL;
4. `sbworker` home with `.ssh/id_ed25519` → FAIL naming the path; with only `.ssh/known_hosts` → ok; a `credential.helper=store` in `/etc/gitconfig` (temp system file) → FAIL;
5. a repo with `egress.hosts: [registry.npmjs.org]` → WARN naming it;
6. a validation `network: true` → FAIL listing repo and command;
7. a Codex account `config.toml` with `[mcp_servers.x]` → INFO naming `x`;
8. an `allow_mcp` repo with an unpinned server → FAIL;
9. a laptop with an osxkeychain helper (temp gitconfig) and a repo listing `github.com` → WARN;
10. the laptop `egress` line is exactly the §5.5 text;
11. `rule of two` FAILs when a test monkeypatches `BUILD_TOOLS` to include WebFetch;
12. no doctor line output contains a canary planted in the gh dir, the Linear key or the Telegram file.

- [ ] **Steps 1-4.** Run: `uv run pytest tests/test_doctor.py -q`.
- [ ] **Step 5: Commit**

```bash
git add switchboard/src/switchboard/doctor.py switchboard/tests/test_doctor.py
git commit -m "feat(switchboard): M4S doctor lines for egress, credentials, MCP pins, validation network and the Rule of Two

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 17: E2E: egress, MCP, secrets, Rule of Two (scenarios 4, 5, 6, 7)

**Files:**
- Modify: `switchboard/tests/e2e/m4s_harness.py` (append a fenced block: the real proxy on `127.0.0.1:0` with a fake resolver and a recording connector; stub-binary dirs for the deploy scripts; a fake `IntakeSource` without declarations for the negative case)
- Create: `switchboard/tests/e2e/test_m4s_egress.py`, `test_m4s_mcp.py`, `test_m4s_secrets.py`, `test_m4s_rule_of_two.py`, and the four artifacts

Scenarios as in spec §15 rows 4-7. Specifics the artifacts record:
- `m4s_egress`: the rendered hosts per namespace, the sha, and the config error text for `*.npmjs.org`. Per proxy request: line, verdict, reason. The launcher's argv and its env *names* (values only for the proxy variables). The build-run refusal text. The admission refusal text. The check-worker exit code.
- `m4s_mcp`: per step, the outcome (`refused: not pinned` / `started: [db, switchboard_worker]` / `refused: command sha256`), the pin rows (hashes aliased), and the Codex override map per layer.
- `m4s_secrets`: per (source, role), the list of surfaces checked and `clean: true`, and the negative source's failure text.
- `m4s_rule_of_two`: the per-role legs table; per mutation, the role that flips and its new `external` entries.

- [ ] **Step 1: Write the four scenarios** (failure cases first in each file); run with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, then twice without.
- [ ] **Step 2: Full suite.** Run: `uv run pytest -q` and `uv run pytest tests/e2e -q` twice (artifacts stable).
- [ ] **Step 3: Commit**

```bash
git add switchboard/tests/e2e/m4s_harness.py switchboard/tests/e2e/test_m4s_egress.py switchboard/tests/e2e/test_m4s_mcp.py switchboard/tests/e2e/test_m4s_secrets.py switchboard/tests/e2e/test_m4s_rule_of_two.py switchboard/tests/e2e/artifacts/m4s_egress.e2e.json switchboard/tests/e2e/artifacts/m4s_mcp.e2e.json switchboard/tests/e2e/artifacts/m4s_secrets.e2e.json switchboard/tests/e2e/artifacts/m4s_rule_of_two.e2e.json
git commit -m "test(switchboard): M4S E2E egress, MCP pins, tracker secrets per source and the Rule of Two per role

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 18: Docs, deploy README and upgrade, config examples, roadmap, live checklist, execution record

**Files:**
- Modify: `switchboard/README.md`. Add a "Security model" section:
  - the Rule of Two per role (the spec §1 table, short);
  - what `egress.hosts` does, and that nothing is reachable by default;
  - validation is offline;
  - the CI-config gate;
  - MCP pinning;
  - laptop vs server (spec §10).
- Modify: `switchboard/deploy/README.md`:
  - the M4S upgrade steps (spec §14, command-first);
  - "Adding a repo or changing its hosts";
  - rollback;
  - accepted risks: R1 model endpoints, R2 upload-capable hosts, laptop best effort, Codex reads everything on a laptop (unchanged);
  - the doctor lines.
- Modify: `switchboard/config.example/switchboard.yaml` (the `egress:` block, `sandbox.network_allowed_domains: []`), `switchboard/config.example/repos.yaml` (`egress.hosts`, an offline validation command, `allow_mcp` with the pin note).
- Modify: `docs/superpowers/specs/2026-10-01-switchboard-roadmap.md` (M4S "As built"), `docs/superpowers/plans/README.md` (the execution record link), `docs/superpowers/ledger.md` (M4S actuals vs this estimate, gap and cause).
- Create: `docs/superpowers/plans/2026-10-05-switchboard-m4s-security-execution.md`
- Create: `switchboard/tests/test_docs_m4s.py`, `switchboard/tests/live/test_m4s_live.py` (opt-in `-m live`; spec §16 L1-L12; it needs root on the server and real accounts; results are recorded in the execution record with real output, never invented)

Docs guards (the failing tests):

```python
# switchboard/tests/test_docs_m4s.py
from pathlib import Path

from switchboard.config import EgressSettings, RepoConfig

ROOT = Path(__file__).resolve().parents[1]


def test_config_examples_document_egress():
    s = (ROOT / "config.example" / "switchboard.yaml").read_text()
    for key in EgressSettings.model_fields:
        assert key in s, key
    r = (ROOT / "config.example" / "repos.yaml").read_text()
    assert "egress:" in r and "hosts:" in r and "network: true" not in r
    assert "egress" in RepoConfig.model_fields


def test_deploy_readme_covers_the_upgrade():
    text = (ROOT / "deploy" / "README.md").read_text()
    for needle in ("sbproxy", "sb-netns-exec", "egress-setup", "egress render",
                   "switchboard-egress@", "NetworkNamespacePath", "mcp-pin",
                   "trust-git-config", "upload-capable", "best effort", "migration 8"):
        assert needle in text, needle
```

The execution record has the same shape as the M4L record:
- the branch and commits per wave, and the method;
- what was built per task;
- the "code wins" mapping for M4b names;
- deviations and why;
- the wave-1 and final security reviews and their fix rounds;
- the live checklist results, **pending the operator** until run on the server;
- open items;
- the post-implementation cleanup proposal (the standing rule: propose what to delete, delete only after approval).

- [ ] **Step 1: Write the failing docs guards.** Run: `cd switchboard && uv run pytest tests/test_docs_m4s.py -q`. Expected: FAIL.
- [ ] **Step 2: Write the docs** (command-first, short, like the existing READMEs).
- [ ] **Step 3: Final verification** (from `switchboard/`):
  - `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`;
  - `cd web-ui && npm test && npm run build && npm run e2e && npm run e2e:m4 && npm run e2e:m4l`, plus M4b's browser flow if it has one;
  - `cd .. && uv run switchboard openapi --out /tmp/m4s-openapi.json && diff /tmp/m4s-openapi.json web-ui/openapi.json` (no output);
  - `uv run pytest tests/e2e -q` twice (artifacts stable).
- [ ] **Step 4: Commit**

```bash
git add switchboard/README.md switchboard/deploy/README.md switchboard/config.example switchboard/tests/test_docs_m4s.py switchboard/tests/live/test_m4s_live.py docs/superpowers/specs/2026-10-01-switchboard-roadmap.md docs/superpowers/plans/README.md docs/superpowers/ledger.md docs/superpowers/plans/2026-10-05-switchboard-m4s-security-execution.md
git commit -m "docs(switchboard): M4S security docs, upgrade steps, config examples, roadmap and execution record

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

## M4b interfaces this plan relies on (the code wins once M4b's fix round lands)

| name | used by | if it differs |
|---|---|---|
| `gitops.AGENT_CONFIG_DIRS`/`FILES`, `_is_agent_config` | T1 | add the CI set wherever publication decides "agent config" |
| `OrchestratorTools._needs_user_message`, the brain's registered tool list in `orchestrator/policy.py` | T2, T15 | gate the three tools the same way `start_run` is gated |
| `_capability_hooks`, `ClaudeRuntime._open`'s `ClaudeAgentOptions(...)` | T5, T6, T11, T12 | keep "hook on every capability; `tools=`; strict MCP; egress env" |
| `CodexRuntime._thread_config`, `_mcp_config`, `project_mcp_overrides`, the `webSearch` branch | T5, T11, T12 | keep "every non-session layer overridden; web search off and verified" |
| `PersonaSnapshot`, `persona_resolve.snapshot_for*` | T5 | add the two fields with `from_json` defaults |
| `BUILD_GIT_CONFIG`, `build_git_env`, `add_detached` and the check checkout creation | T8, T13 | keep "helper reset in the build pin; guard before any daemon `git worktree add` on a laptop" |
| `CommandSpec`, the runner launch, `admit_delivery`'s repo checks | T9 | refuse `network: true` at admission and at the step |
| `IntakeSource`, `SOURCES`, `LinearSource` | T4, T17 | add the two declarations; the test iterates `SOURCES` |
| `deploy/check-worker` `network` argument, `deploy/sudoers` lists, `worker-cli`, `codex-worker-cli` | T9, T10 | keep the argument shape; offline always |
| `tests/e2e/m4_harness.World`, `m4l_harness`, `m4b_harness` | T16, T17 | subclass or wrap; never edit them except by appending |

## Spec points found inexact against the code, and how this plan resolves them

1. **The audit's "drop github.com" and S2's "empty default"** are two steps. T3 lands the first in wave 0, and T4/T11 complete the second with per-repo hosts. That way the operator gets the wave-0 fix even if later waves slip.
2. **`DEFAULT_SANDBOX_DOMAINS` feeds the orchestrator brain's sandbox too** (`isolation_options` is shared). The brain has no Bash, so an empty list changes nothing for it; T11 passes `allowed_domains=()` explicitly for clarity.
3. **The audit's "check `sandbox.enabled` in server mode"** belongs at config load (T4), not at run start, so the daemon never starts with it off.
4. **Codex's web-search key** differs across codex-cli versions. The plan sets it and *verifies* the effective config (T5), so an ignored key refuses the run rather than passing silently. L6 records the real key.
5. **`RunSpec` has no repo alias today**, and T11 needs it for the builder's namespace. T11 adds `RunSpec.repo_alias` where M4 builds step specs and manual-run specs. A manual run on a repo without a validation block has no builder namespace, so on a server it uses `sb-ro`: model hosts only, with no package hosts (decision below).
6. **Account login through `sb-ro`** needs the OAuth hosts in `model_hosts`. S10's defaults include them; L9 confirms.

## Decisions made in this plan (not fixed by the spec)

- **Manual runs on a server** with `build` capability on a repo that has no validation block run in `sb-ro`: model hosts only (T11). Giving every registered repo a builder namespace would add units for repos that never deliver; the operator can add a `validation` block, or a follow-up can add `egress.namespace: true`.
- **The proxy is part of the `switchboard` package** (`switchboard egress proxy`), run from the same venv as `sbproxy`. A separate package would mean a second deploy artifact for 200 lines (T7, T10).
- **`egress-setup` keeps its own bash regex** instead of calling Python. It runs as root on files the daemon user wrote, so it must not import the daemon's code. A test pins the two regexes equal (T10).
- **The probe hard-codes `api.anthropic.com`** as its allowed host. It cannot read the 0640 hosts file, and the host is in every namespace by default. A server whose operator removed it from `model_hosts` sees `allowed_connect: "403"`, and the doctor line says to adjust the probe host with `egress.model_hosts` (T10, T14).
- **`stop_run` gating has a recorded fallback** (T2): if an existing suite proves a non-user stop is needed, it stays ungated with a reason in `UNGATED_TOOLS`.
- **MCP pins are read from the default branch**, not the worktree, at pin time. The operator pins what was merged, never what a builder wrote (T12).
- **Doctor runs the Rule-of-Two evaluator offline** with capturing fakes. It never starts a CLI (T14).

## Self-review

**Spec coverage.**
- §1 threat model → T15, T17 (scenario 7).
- §2 gate → T1, T16.
- §3 orchestrator → T2, T15, T16.
- §4 tools, web, hook → T5, T6, T16.
- §5 egress:
  - §5.3 server → T7, T10, T11;
  - §5.4 allowlists → T4, T11, T10;
  - §5.5 laptop → T11, T14;
  - §5.6 residual → T14 (WARN), T18;
  - §5.7 validation → T9.
- §6 MCP → T12, T14, T17.
- §7 credentials → T8, T14, T17; tracker tokens → T4, T17.
- §8 guard → T13, T16.
- §9 Rule of Two → T15, T14, T17.
- §10 guarantees → T14 lines, T18 docs.
- §11 migration 8 → T4.
- §12 configuration → T4, T18.
- §13 CLI/doctor/API → T10, T12, T13, T14, T11.
- §14 upgrade → T10 (files), T18 (docs).
- §15 E2E → T16, T17.
- §16 live → T18 (`tests/live/test_m4s_live.py`; run by the operator).
- §17 interfaces → the shared-files table.
- §18 risks → Review Focus.
- §19 divergences → T18 (roadmap).

Every MISSING/PARTIAL audit row of section A is covered:
- 1a → T8, T14;
- 1b → T13 (laptop); the server's ref moves stay accepted;
- 1c → T1, T3, T11;
- 3c → T6;
- 4a → T12;
- 4b → T12;
- 4d → T5;
- 5a → T9;
- 5b → T3, T4, T11;
- 5c → T5;
- 5d → T10, T11;
- 5e → T7, T10;
- 6c → T2, T1, T9.

**Placeholder scan.**
- No "TBD". Code is given for the load-bearing parts: the gate constants, the hostname rules, migration 8, the profiles, the proxy's request handling, the launcher, the probe, the units, the hop and sudoers lines, the MCP and evaluator interfaces.
- Tests are named per failure mode. Where a file lists further assertions by number, each is one assertion, the M4L convention.

**Type consistency.**
- `EgressPlan` (T11) is what T15's `effective_*` and T14's doctor read.
- `ns_for_repo`, `RO_NS` and `render` (T11) are what T10's CLI writes and `egress-setup` installs.
- `HOST_RE` (T4) is used by T7's proxy and T11's render, and mirrored by T10's bash regex (test-pinned).
- `ServerDef`/`Pin`/`check` (T12) are T14's and T15's.
- `USER_WAKE_TOOLS`/`UNGATED_TOOLS` (T2) are T15's.
- `PersonaSnapshot.tools` (T5) is what T11 serialises in `RunSetupOut` and T15 reads through the options.

**Known risks, stated rather than hidden.**
- **No live server in this run.** The namespace and socket-activation design (L1), the Claude sandbox's `httpProxyPort` (L3), the Codex web-search key (L6), the CLI tool names (L8) and the exact model and OAuth hosts (L2, L9) are from documentation and reasoning, not from a host. Every one fails closed (the run refuses, or the network is simply unreachable), and the live checklist runs before unattended use.
- **Operator impact:**
  - builders lose PyPI/npm/GitHub until each repo lists its hosts;
  - repos with `network: true` checks cannot be delivered until their checks run offline;
  - the upgrade needs root steps.
  Doctor and the deploy README carry each fix.
- **The proxy cannot stop uploads to an allowed host** (no TLS interception, by design). Doctor names upload-capable hosts.
