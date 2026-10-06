# Switchboard M4S: execution record

Companion to the [M4S security design](../specs/2026-10-05-switchboard-m4s-security-design.md),
the [M4S plan](2026-10-05-switchboard-m4s-security.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M4S)") and the
[M4b execution record](2026-10-04-switchboard-m4b-stack-review-execution.md). The plan says
what was intended; this record says what was built, where it deviates and why, what was
found, and what is still open. Where the plan and the code differ, the code is what is
described here. Keep it up to date when M4S code changes.

> **Placeholders.** The final review (security and product) and its fix round were not
> known when this record was written (Task 18, on `m4s-t18` off `abd9589`). "Final
> review" is a PLACEHOLDER the controller fills in, together with the final test counts
> and any open item the fix round closes.

## Method

- **Branches.** The spec and plan were written unattended on `switchboard-m4s-plan`
  (`a52d713`, 2026-10-05 12:42 EDT) and merged to `main` as PR #15. The build branch
  `switchboard-m4s` starts at `97b6fa6` (M4b's final state: M4 + M4L + M4b and its final
  fix round, 13:28 EDT). Every task ran in its own git worktree and branch (`m4s-t<N>`)
  and was merged by the controller with `--no-ff`; `main` was merged in twice (`211464d`
  after PR #13, M4b; `f68d051` after PR #16, the M4R plan). This record and the docs were
  written on `m4s-t18` off `abd9589` (every code task merged: Tasks 1-17 and 19-21).
- **Built in parallel with M4R.** On the operator's "max parallelism", the M4R build
  (`switchboard-m4r`) started at `f68d051` (M4S waves 0-1) while M4S's waves 2-4 ran; M4S
  states were merged into M4R as they landed (M4R's own record has the details). The two
  milestones shared the machine and the usage limits, and M4R's Task 6 produced one of
  M4S's added tasks (Task 20).
- **Process rules** (the controller's briefing, `m4s-briefing.md`, given to every agent):
  failure modes first, tests before code, E2E as the primary mechanism; never delete
  anything (unused code marked UNUSED); never weaken an assertion (a deliberate change is
  listed below); `/usr/bin/git` (a shell hook rewrites `git`); fenced `# M4S Task <n>`
  blocks in shared files; migration 8; no live quota or network; server-only behaviour
  (namespaces, nft, systemd) tested at the argv and config level with stub binaries,
  never with real root, and added to the live checklist; no sudoers `env_keep` name unless
  the plan requires it; credential contents never read or printed; Core the only SQLite
  writer; the earlier security rulings (git pin, `core.commitGraph=false`,
  `verify_objects`, read-only roles, MCP fail-closed, the GitHub and Linear tokens never
  reaching workers, M4b's S1-S7, the agent-config gate with its trusted range) must not
  regress.
- **Parallel waves**, each task started as soon as its own dependencies had merged
  (ledger lesson 4). Merge times (`git log --format='%ci %s' 97b6fa6..abd9589 | grep
  Merge`, -0400):

  | wave | tasks | merged |
  | --- | --- | --- |
  | 0 | T3, T2, T1 (T6 of wave 1 started with them) | T3 `f2940ae` 13:38:19; T6 `41ef4e9` 13:39:19; T2 `79c4141` 13:41:36; T1 `0231911` 13:41:43 |
  | main | PR #13 (M4b) | `211464d` 13:53:13 |
  | 1 | T8, T9, T5, T4 | T8 `cac6230` 13:57:07; T9 `0bd0123` 14:01:23; T5 `994ae8e` 14:04:24; T4 `abcac03` 14:19:44 |
  | main | PR #16 (the M4R plan) | `f68d051` 14:21:41 |
  | 2 | T7, T11, T12, T13 | T7 `2c8ab64` 14:39:28; T11 `4d6f759` 14:47:43; T12 `7456c7a` 14:56:10; T13 `c11e888` 15:17:48 |
  | 3 | T15, T10, T21 (added), T16 | T15 `0db5980` 15:26:39; T10 `0eddaaa` 15:30:06; T21 `af096c6` 15:52:34; T16 `e8dc52b` 17:44:46 |
  | 4 | T14, T20 (added), T17, T19 (added) | T14 `eb34f14` and T20 `1ac1621` 23:06:52; T17 `02c7170` 2026-10-06 08:20:13; T19 `abd9589` 2026-10-06 09:02:36 |
  | 5 | T18 | this branch, `m4s-t18` |

  Agents were dispatched at (EDT): wave 0 and the independent wave-1 tasks 13:33-13:34,
  T4 13:38, wave 2 14:20, T10 14:48, T15 14:56, T19 and T20 15:04, T16 15:25, T21 15:27,
  T14 15:30, T17 15:31, and Task 18 with the two final reviewers at 09:03 on 2026-10-06.
  Wave 1's and wave 2's agents ran their own and the touched suites plus the E2E suite
  (machine load: M4R ran alongside); the controller ran the full suite at the wave-1 gate
  (`abcac03`: **4526 passed, 18 skipped, 0 failed**, 11m55s, ruff clean). Later waves
  were gated by each agent's touched suites, the E2E suite and the controller's checks of
  the report, diff and tests before merging; the final full-suite gate runs with the
  final review.
- **Interruptions.** The run lost most of its wall-clock time to stalls, not to tasks:
  - **Session limit 1** (about 16:00 EDT, reset 16:40 CT = 17:40 EDT): M4S T14, T16, T17,
    T19 and T20 (and M4R T11) stopped mid-task; all were resumed with their context at
    17:40 (`SendMessage`), and T16 merged at 17:44.
  - **Session limit 2** (about 19:13 EDT, reset 21:40 CT = 22:40 EDT): it cut M4S T17
    (regenerating its artifacts) and T19 (running its touched suites), M4R T12, T14 and T15,
    and the controller itself, so T14 and T20, both finished by 18:48, merged only at
    23:06. T17 and T19 were resumed at 23:07.
  - **Machine sleep overnight**: the laptop slept, and the resumed agents stalled again
    until the operator started `caffeinate` (2026-10-06 08:22). The controller then
    finished Task 17 itself (`66c02a9`, E2E 86 passed) and started a fresh agent in Task
    19's existing worktree to finish it (18 ruff errors and 6 failures left).
  - **Task 19 took three agents:** the first (15:04) researched against the real CLIs
    and wrote the failing tests but no code before it stopped; a second implemented it
    and was cut twice by the session limits; the third ("finish", 08:22) fixed the rest and
    committed `bb3632e`.
- **Reviews.** No per-task review and no wave-1 security review ran (the plan had one
  overlapping wave 3): the controller checked each report, diff and tests before
  merging, and two read-only reviewers (security; product) run over the whole branch as
  the final review (see "Final review").
- **Live tests: none run.** No real server, root, network namespace, nft, systemd or
  provider quota; see "Live checklist".

## What shipped

Commits (`git log --no-merges 97b6fa6..abd9589 -- switchboard`). "Merged" is the merge
commit on `switchboard-m4s`. Tasks 19, 20 and 21 were added during the build (see
"Rulings").

| task | commit (merged) | scope | notes |
| --- | --- | --- | --- |
| 1 | `1ce26d3` (`0231911`) | `gitops.CI_CONFIG_DIRS` (9) and `CI_CONFIG_FILES` (10) join the agent set (`GATED_DIRS`/`GATED_FILES`) in `_is_agent_config`: any depth, casefolded, symlinks included, for delivery measures, stack snapshots and their trusted range; the draft-publish question says "agent or CI configuration" | `tests/test_m4s_gate.py` (63) |
| 2 | `e98f88d` (`79c4141`) | `send_to_run`, `interrupt_run`, `stop_run` refuse outside a user-message wake (M4's `_needs_user_message`, before any run state is read); `orchestrator/policy.py` `USER_WAKE_TOOLS` / `UNGATED_TOOLS` classify every tool | `tests/test_m4s_wake.py` (26); `stop_run` gated, no fallback needed |
| 3 | `01bb613` (`f2940ae`) | `github.com` out of `DEFAULT_SANDBOX_DOMAINS` and the example config | Task 4 then emptied the tuple |
| 4 | `028d5ec` (`abcac03`) | **migration 8** (`mcp_pins` with the partial index `mcp_pins_live`, `repo_guards`); `egress/hosts.py` (the one hostname validator, `DEFAULT_MODEL_HOSTS`, `UPLOAD_CAPABLE`, `BLOCKED_NETS`); `RepoEgress`, `EgressSettings`, the server-mode refusals of `sandbox.enabled: false` and `egress.mode: off`; sandbox domains validated and empty by default; `core_secrets` / `CORE_SECRETS`; `IntakeSource.secret_envs` / `secret_dirs` on every source (`register_source` refuses an undeclared one) | `test_migration_8.py` (4), `test_egress_config.py` (82) |
| 5 | `46da1e8` (`994ae8e`) | `runtimes/tool_profiles.py`; `PersonaSnapshot.tools` / `.codex`, `RunSpec.tools`; `decide` denies WebFetch/WebSearch first; Claude `tools=`; Codex `web_search = "disabled"`, checked on `config/read` before the thread, and a `webSearch` item fails the run (`policy`) | `test_tool_profiles.py` (53) |
| 6 | `bad9bdb` (`41ef4e9`) | the in-process `PreToolUse` hook on build runs too (`_capability_hooks`) | `test_claude_build_hook.py` (5) |
| 7 | `cf174f7` (`2c8ab64`) | `egress/proxy.py`: CONNECT-only allowlisting proxy (exact hosts, IP literals refused, one vetted lookup dialled, private/tailnet/metadata answers refused, bounded head, timeouts, byte cap, 256 tunnels, one JSON log line, socket activation, exit 64) | `test_egress_proxy.py` (116); `BLOCKED_NETS` gained `::/96` and three more ranges |
| 8 | `e58ea7f` (`cac6230`) | `AGENT_SOCKET_ENVS` (`SSH_AUTH_SOCK`, `SSH_AGENT_PID`, `SSH_ASKPASS`, `GIT_ASKPASS`, `GPG_AGENT_INFO`) scrubbed; `BUILD_GIT_CONFIG` gains `credential.helper=` (pair 4); `codex-worker` admits only the empty value | `test_m4s_credentials.py`; no sudoers name added |
| 9 | `86b53f5` (`0bd0123`) | validation always offline: admission refuses `network: true`, the step records it `refused` (a required one ends `infra_error`, no cycle), every runner refuses it, `check-worker` refuses `network 1`; config load warns; `macos_network` / `linux_network` / `MACOS_NETWORK_RULE` UNUSED | `test_validation_offline.py` (14) |
| 10 | `1a7f812` (`0eddaaa`) | `deploy/sb-netns-exec`, `egress-setup`, `egress-probe`, the three unit templates (`LoadCredential=`), the fourth sudoers rule (union of the two worker lists, 32 names), the hop in `worker-cli` / `codex-worker-cli`, the nft backstop; `switchboard egress render\|status\|proxy` (`egress_cli.py`, `egress proxy` dispatched before any config loads) | `test_deploy_egress.py` (102, 4 skipped), `test_egress_cli.py` (13); 17 deliberate breaking edits all caught; live L16-L20 |
| 11 | `fbbe97a` (`4d6f759`) | `egress/render.py`; `runtimes/egress.py` (`RunEgress`, `EgressPlan`, `check_ready`, `SB_EGRESS_NS`, `PROXY_PORT`); `RunSpec.repo_alias`; `RunRefused` with `error_kind` mapped on start and resume; per-run sandbox domains and `httpProxyPort` on a server; the brain, probes and logins in `sb-ro`; `SetupOut.tools` / `.egress` (OpenAPI regenerated); `telegram_token_file` in `sandbox_deny_read()` | `test_runtime_egress.py` (72); live L13-L15 |
| 12 | `a0f0ff9` (`7456c7a`) | `core/mcp_pins.py` (read, canonicalise, hash, pin, supersede, check, verify; `McpRefused`, `error_kind` `mcp`); Claude strict MCP always, pinned servers only with `allow_mcp`; Codex: every layer's servers off but the session flags and pinned ones; `RunSpec.mcp_pins`; `switchboard repo mcp-pin` | `test_mcp_pins.py` (67) |
| 13 | `1293378` (`c11e888`) | the laptop `.git/config` guard: recorded at `repo add`, at the first start after the upgrade or first use; refuses worktree adds, agent starts, session reopens, the freeze step and the files panel after a change; always refuses includes and `extensions.worktreeConfig`; trusted copies under `<state>/git/trusted-config/`; `switchboard repo trust-git-config` | `test_git_config_guard.py` (26) |
| 14 | `9c3e489`, `7abedb2` (`eb34f14`) | `doctor.security_checks`: `egress namespaces`, `egress probe`, `egress backstop`, `worker credentials` (server); `egress`, `git credential helper`, `git config guard` (laptop); `upload-capable hosts`, `sandbox domains`, `validation network`, `codex account mcp`, `mcp pins`, `rule of two` (both); `delivery <alias>` no longer advises the UNUSED opt-ins; the database opened read-only | `test_doctor.py` 241 → 304 |
| 15 | `7aff77d` (`0db5980`) | `security/rule_of_two.py` and `security/probe.py`: each role's legs from the options the real runtimes build, the orchestrator judged by what its tools do in non-user wakes | `test_rule_of_two.py` (23 + a strict xfail for the real finding, closed by Task 21) |
| 16 | `c04bcc7`, `e869037` (`e8dc52b`) | E2E scenarios 1 (config gate), 2 (orchestrator wake, with Task 21's queue and close cases), 3 (tools and hook), 8 (git-config guard) and a harness smoke, on `tests/e2e/m4s_harness.py`; each runs one deliberate regression that makes it fail | production fix: the delivery gate's Telegram text |
| 17 | `66c02a9` (`02c7170`) | E2E scenarios 4 (egress), 5 (MCP), 6 (secrets per intake source), 7 (Rule of Two per role, one regression per leg) on `tests/e2e/m4s_security_harness.py` | finished by the controller after the overnight stalls |
| 18 | this branch (`m4s-t18`) | docs: the switchboard and deploy READMEs (security model, step 6d, accepted risks, the M4S doctor lines, item 19, the M4S live checklist, "Upgrading to M4S"), the root README, the config examples, the roadmap's "As built (M4S)", the plans index, this record, the spec and plan migration numbers, `tests/test_docs_m4s.py`; the "agent or CI configuration" wording sweep | final review: PLACEHOLDER |
| 19 | `bb3632e` (`abd9589`) | **added**: Claude `setting_sources=[]` for every role, auto-memory off twice (env and `--settings`); Codex projects untrusted (`project_doc_max_bytes = 0`, `skills.include_instructions = false`), a trusting layer refused before the thread and new trust failing the run; repo instructions read at a trusted commit and fenced `repo_instructions_untrusted`; `MODEL_CREDENTIAL_ENVS` (11) scrubbed, `model_key_env` opt-in honoured by runs and probes, doctor's `model key env <alias>`; `codex trust` line and `repo add` / `codex-trust` texts say no trust entry is needed | `test_m4s_agent_context.py`; E2E `m4s_agent_context`, `m4s_agent_context_stack`, `m4s_credential_canary` (the real Claude CLI against `tests/fakes/fake_anthropic.py`); spec §7.5, divergence 7, live L21-L24 |
| 20 | `e460a6d`, `896e4bc`, `fb876b7` (`1ac1621`) | **added**: Part A, `worktrees.daemon_git` for every daemon git call (`--ignore-submodules=all` on work-tree compares, worktree-writing commands refused in a task worktree, `submodule.recurse=false`, `diff.submodule=short`, `core.attributesFile=/dev/null`, `GIT_ATTR_NOSYSTEM=1`), merge drivers swapped for `git merge-file` in `merge-tree`, `verify_objects` re-hashing every object, agent starts refused while a worktree holds a nested repository; Part B, `workflow/exfil_scan.py` before the first push with the operator question (Allow publish / Back to the builder / Cancel), `exfil_scan.ignore_paths` | `test_m4s_daemon_git.py` (18), `test_exfil_scan.py` (21), E2E `m4s_exfil_scan` |
| 21 | `b5743bf` (`af096c6`) | **added**: `create_task` with `queue` refused outside a user wake; `close_task` refused outside a user wake for a task with an open run or any worktree on disk; the probe gains a `removes_worktree` effect | `test_m4s_wake.py` failure modes 7-15; Task 15's xfail removed |

Test counts along the way (`uv run pytest -q` from `switchboard/`): the new files' counts
are in the table; touched suites per task: T1 219, T2 280, T3 131, T4 677, T5 590 (full
suite 4319 passed), T6 353, T7 200, T8 294, T9 482, T10 508, T11 1330, T12 1241, T13 111
(full suite without E2E 4487), T14 304 doctor + 107, T15 311, T19 690 (full unit suite
5093 passed, 3 failed: two old-behaviour pins fixed, one flaky, see "Open items"), T20
1107, T21 383; **wave-1 gate 4526 passed**. The E2E suite grew from 65 (waves 0-2) to 73
(Task 16), 74 (Task 20), 86 (Task 17) and **90** (Task 19, the same artifacts on two
runs); Task 18's wording sweep keeps 90, stable on two runs. Web UI: vitest 284 passed,
build ok (Task 18). **Final counts:** PLACEHOLDER (the controller's full-suite gate with
the final review).

## Rulings

Controller rulings, binding on every agent (briefing and per-task prompts):

1. **Migration 8.** M4b's final fix round took migration 7 (`stack_snapshots.trusted_base_sha`),
   so M4S takes 8; the plan's and spec's "7" were fixed where a task touched them and
   everywhere by Task 18. When the M4R plan took 9, M5 moved to 10.
2. **No new sudoers `env_keep` name** unless the plan requires one. Task 8 needed none
   (pair 4 was already kept); Task 10 kept the union of the two worker lists and left out
   the spec's `SB_EGRESS_NS`, because the namespace travels as the launcher's argument.
3. **Server-only behaviour** (namespaces, nft, systemd, sudo) is tested at the argv and
   config level with stub binaries and copies of the root scripts whose literal paths
   point at temp dirs; what only a host shows goes to the live checklist (L13-L24 were
   added by Tasks 10, 11 and 19).
4. **Max parallelism**: M4R's build started on M4S's waves 0-1 (`f68d051`), and M4S waves
   2-4 ran with lighter per-agent checks and a controller gate.
5. **Task 19 (added) — the operator's research report.** The operator's
   prompt-injection and MCP radar (2026-10-05, committed to `main` as
   `switchboard-radar-prompt-injection-mcp-security-2026-10-05.md`) named three gaps M4S
   had left: repo-supplied agent context (`setting_sources=["project"]` loaded the
   checkout's `CLAUDE.md`, settings and hooks; GitInject: instruction files planted in a
   branch steer 7 of 9 models), the published artifact as an exfiltration channel
   ("Comment and Control"), and credentials in the builder's environment. Task 19 takes
   the first and the third. Ruling for it: scrub model API keys from worker environments
   (a worker authenticates from its account dir only), with an explicit, doctor-warned
   per-account opt-in (`model_key_env`). The rest of the report's list is follow-up 014.
6. **Task 20 (added) — M4R Task 6's finding, plus the report's second gap.** M4R Task 6
   (`293861e`) found an M4 bug: a nested repository a worker adds to the index makes the
   daemon's `git status` / `git diff` run that repository's config filter as the daemon
   user under the pinned env (`gitops.dirty_paths`, `worktrees.changed_files`, and M4R's
   own `git_fingerprint`). Part A closes it in one place for every daemon git call; Part
   B is the pre-PR exfiltration scan. Task 20 was told to merge onto Task 13 (both touch
   `core/worktrees.py`).
7. **Task 21 (added) — Task 15's finding.** The Rule-of-Two evaluator found the
   orchestrator holding all three legs (see "Production bugs found"). Ruling on Task 21's
   open question: accept the stricter `close_task` (any worktree on disk needs a user
   message, rather than running `git status` over files a worker wrote).
8. **Task 17's harness**: Task 16 owned `tests/e2e/m4s_harness.py` and ran in parallel, so
   Task 17 kept its own `tests/e2e/m4s_security_harness.py` instead of appending a block.
9. **The wording sweep** ("agent configuration" → "agent or CI configuration" in every
   user-facing text) was deferred from Tasks 1 and 16 to Task 18.
10. **The final review overlaps Task 18**: the two read-only reviewers started with Task
    18 on `abd9589`.

## Decisions as built and deviations

The plan's "Decisions made in this plan" hold as built, with these notes ("the code wins";
the plan's name on the left where it moved):

- **Task 1.** The plan's `tmp_repo` fixture is `remote` in `test_gitops.py`; the stack
  snapshot and its trusted range are covered as well as deliveries. Names
  (`agent_config_paths`, `gate: "agent_config"`, `stack_config`) are unchanged and now
  carry CI paths too. Any fixture that commits under `.github/` now triggers the gate.
- **Task 2.** `ALLOWED_MCP_TOOLS` is `policy.TOOL_NAMES`; the plan's `tools_world` is the
  `harness` fixture with `user_wake_context()`; there is no `failure` wake kind
  (`task_start_failed` and `question` were tested). `create_delivery` outside a user wake
  makes an unqueued draft (M4 behaviour, kept); `close_task` was listed ungated until
  Task 21. The refusal text is M4's ("…who can start it from chat or the dashboard").
- **Task 3.** The example config dropped `github.com` too (a deploy copying it would have
  restored the default).
- **Task 4.** `CORE_SECRETS` is `core_secrets(config)` (the alias kept); extras:
  `HOST_PATTERN`, `is_valid_host`, a numeric or hex last label refused, non-ASCII names
  never casefolded (the Kelvin sign), `inet_aton` guarded against NUL;
  `sandbox.network_allowed_domains` validated by the same rule; a `model_hosts` override
  for one runtime keeps the other's defaults; `register_source` raises `TypeError` for an
  undeclared source. The plan's migration test file became `test_migration_8.py`.
- **Task 5.** **The Codex web-search check runs before the thread, not after**:
  codex-cli 0.159.3's `config/read` never reflects a thread's own `config` (an offline
  probe), so the plan's post-start check would refuse every default account. The run is
  refused when any layer or the effective view turns web search on, or the view cannot be
  read; the `webSearch` backstop guarantees fail-closed. `tools.web_search` is an object
  in that schema, not a switch, so the plan's fallback key does not exist; L6 was
  rewritten. `legacy_snapshot` also gets a profile.
- **Task 6.** As planned; on build runs `decide` gives `ask` without a reason, so the hook
  sends an empty `permissionDecisionReason`.
- **Task 7.** `Decision` gains `ended` and `ms`; extra reasons (`head_too_large` 400,
  `head_timeout` 408, `client_closed`, `internal_error`); an empty DNS answer is
  `resolve_failed`; failed lookups and connects answer 502; the port must be exactly
  `443`; `load_hosts` does not apply the 32-host limit (a builder namespace holds the model
  hosts plus up to 32 repo hosts); the busy test uses `max_tunnels=3`.
- **Task 8.** Codex already dropped the socket names (allowlist), so the leak was
  Claude's. The wrapper admits the empty helper but does not require it, so wrappers
  installed before the daemon upgrade keep working. `readonly_git_env` is unchanged (seven
  pairs, the wrapper's limit).
- **Task 9.** Config load **warns** per repo instead of refusing (a refusal would stop the
  daemon and hide doctor's line); a required `network: true` command at the validation
  step ends as `infra_error` (the builder cannot edit `repos.yaml`, so a correction cycle
  would be wasted); every runner refuses a network command as a backstop; `check-worker`
  checks `network` first (the old "0 or 1" line stays, unreachable for 1).
- **Task 10.** No `SB_*` overrides in the root scripts: tests run copies with the
  literals replaced. `/etc/switchboard` is 0750, so the proxy unit reads its hosts through
  `LoadCredential=` (systemd 248; `egress-setup` refuses older). The venv path is
  `/opt/switchboard/app/switchboard/.venv` (the plan said `/opt/switchboard/venv`); the
  command is `switchboard egress proxy` (the plan said `egress-proxy`). The namespace unit
  runs `ip` directly (no `sh -c`), with `DefaultDependencies=no` and
  `Before=sockets.target` (the plan's unit had a boot ordering cycle). `egress-setup`:
  `--staging DIR`, checks root, the systemd version and the `sbproxy` group, checks every
  file before installing anything, installs text it rebuilt, refuses comments, blank
  lines and unsorted lists, checks the namespace holds only `lo` (else its sha becomes
  `refused`), writes the sha last, restarts only a changed proxy, keeps a root-only
  `.setup/`. Tests are in their own file; two `test_deploy.py` assertions changed (below).
- **Task 11.** No `RunSetupOut` exists: `SetupOut.tools` / `.egress`. The event is
  `run.runtime.egress` (`record_runtime_event` accepts `run.runtime.*` only), not
  `run.egress`. `check_ready` also wants `<netns_dir>/<ns>` and the hosts file.
  `sandbox.network_allowed_domains` reaches builder sandboxes only, never a hosts file. No
  readiness check for the brain or probes (the launcher refuses anyway). `egress.mode:
  off` (laptop) gives every role the old global list.
- **Task 12.** Pins reach the runtimes as `RunSpec.mcp_pins` (built in `RunManager._spec`
  at every open); `pin()` takes `roots=` and `base=`; pinning supersedes pins of servers no
  longer defined, and `--unpin NAME` exists (`mcp.unpinned`); `switchboard_worker` is
  reserved; `.mcp.json` accepts only `type`, `command`, `args`, `env`, `url`, `headers`.
  With `allow_mcp`, Claude refuses an unpinned server while Codex turns it off. The spec's
  `run.policy_refused` event for MCP was not added (the run's failure records it).
- **Task 13.** More call sites than the plan's three worktree adds (agent starts, session
  reopens, the freeze step, the files panel), enforced by an AST test; the guard is async
  (SQLite on the loop) and re-checked in the thread right before git; the `_start` check
  sits after the claim (placed earlier it reordered concurrent starts); a saved copy
  makes the diff possible; guard events have subject `repo_guard`. Freeze, not the next
  worktree add, is where scenario 8's refusal shows.
- **Task 14.** `security_checks(config, runner, *, security, environ, uid_of)` with a
  `SecurityHost` instead of the plan's `home`; no INFO status (`codex account mcp` is a
  PASS naming the servers) and no line without a Codex account; the extra `sandbox
  domains` line (spec §12's WARN); Codex account files read directly; a repo's own origin
  host counts as a git host; the database opened `mode=ro`; an autouse
  `m4s_security_world` fixture seals every older doctor test.
- **Task 15.** `ROLE_INPUTS` uses the composers' real fence labels; the orchestrator is
  judged by what its tools do (which caught `close_task`); `effective_*` take more inputs;
  more things count as external (no closed tool list, strict MCP off, the Bash sandbox
  off, an env without its namespace, credential envs, readable secret paths, no helper
  reset); a builder's hosts include `sandbox.network_allowed_domains`; Codex file
  readability is not modelled (the laptop risk is accepted elsewhere).
- **Task 16.** The gate asks after validation and before review (M4's placement), not at
  publication; the Stack Reviewer and Claude Reviewer options come from manual runs; the
  build in scenario 8 also writes a harmless `user.name`, because removing the planted
  section restores the recorded bytes exactly (git 2.54) and trust would not be needed.
- **Task 17.** Its own harness module (ruling 8); the real proxy on a loopback port with an
  injected resolver and a recording connector; the deploy scripts from Task 10's stub
  worlds; each scenario applies its regressions (a widened staged file, the private-address
  filter off, a loose namespace rule, the readiness check off, the admission check off;
  the pin check and the Codex override off; an undeclared source; the six §9 mutations).
- **Task 19.** `runtimes/repo_context.py`, `workflow/repo_instructions.py` (read at the
  start SHA, M4b's trusted merge base, or the default branch; at most 32 KiB per file,
  about 40 000 characters). The doctor's old `_codex_trust` and `codex._probe_project_trust`
  are UNUSED. `AccountProber` honours `model_key_env` (else an opted-in account would
  probe as not logged in). The setup report still lists hooks (open item).
- **Task 20.** Fetch and push already passed `--no-recurse-submodules`; a planted
  `.gitmodules` cannot make a fetch or a review checkout clone anything. The scan reads
  `rev-list head --not base target` through pinned, re-hashed reads; findings carry a
  kind, a masked path, a line and a label, never the text; its packet ref is `c1`
  (`PACKET_REF_RE`); two labels were added to `action_labels.json`.
- **Task 21.** As ruled; `reorder_queue`, `answer_question` and `escalate_question` need no
  gate (each reason recorded in `policy.py`).
- **Task 18.** The docs guards are `tests/test_docs_m4s.py` (the plan's two tests plus the
  upgrade order, the layout, step 6d, the accepted risks, item 19, the live checklist,
  the README's security section and CLI flags, the record and the migration numbers).
  The plan's `tests/live/test_m4s_live.py` was **not** written, as in M4b: no root, no
  namespace and no real account were available, so it could not be checked even once;
  the live checklist is the deploy README's "M4S live checklist" (step 11) and an open
  item. The plan's ledger update is left to the controller (the actuals need the PR).
  From the product review, while Task 18 ran: the spec's §13 said `GET /api/doctor`
  shows the lines (no such route exists; doctor is CLI-only) and §14 said the old
  package ignores migration 8's tables (an older build refuses a schema-8 database with
  `SchemaTooNew`). Both were corrected; the deploy README's "Upgrading to M4S" gained
  step 0 (back up the database), a rollback that restores that backup, and the note
  that an old wildcard in `sandbox.network_allowed_domains` now fails the config load
  (the final fix round makes that a clean error).

## Tests changed on purpose

Each by a ruling or a reviewed behaviour change, marked in the code ("deliberate
change"); no assertion was weakened.

- Task 2: `test_orchestrator_delivery::test_step_runs_are_not_steered_by_the_orchestrator`
  runs its calls inside a user-message wake (assertions unchanged).
- Task 4: `test_migration_m4b` pinned to versions up to 7 on a raw connection;
  `test_config::test_m2_defaults` and Task 3's test expect empty default domains;
  `test_intake::test_register_source_replaces_by_name`'s fake source declares its secrets.
- Task 5: Codex thread-config assertions include `web_search: "disabled"`; an unreadable
  `config/read` refuses even with `allow_mcp` (`test_a_failed_config_read_refuses_even_when_mcp_is_allowed`,
  `test_an_unreadable_config_refuses_even_when_mcp_is_allowed`; the missing case left
  `test_a_trusted_project_and_a_failing_probe_are_silent`); `test_claude_build_hook`
  expects `deny` for the web tools and `test_build_hook_and_can_use_tool_agree` gained a
  `deny` branch; the `m4l_auth` artifact's `RunSpec` field list gains `tools`.
- Task 6: `test_claude_capability::test_build_runs_have_no_capability_hook` became
  `test_build_runs_have_the_capability_hook`.
- Task 8: `test_claude_capability::test_build_runs_get_the_build_git_pin` (5 pairs,
  `GIT_ASKPASS: ""`); `test_deploy` "count too high" 5 → 6; the exact scrub sets in
  `test_env` and `test_claude_brain`; `m3b_flow`'s `git_pin` gains `GIT_ASKPASS`.
- Task 9: `test_validation` (`test_server_argv_goes_through_the_hop`,
  `test_linux_argv_masks_secrets_and_network`, `test_macos_network_needs_the_repo_opt_in`,
  `test_linux_laptop_network_needs_the_repo_opt_in`,
  `test_macos_sandbox_still_runs_build_commands`),
  `test_intake::test_macos_laptop_network_command_needs_the_opt_in`,
  `test_deploy::test_check_worker_masks_secrets_and_net` (preflight `0`).
- Task 10: the sudoers rules test (a fourth rule, a third `Defaults!` line);
  `test_sudoers_m4_lines` counts each git pair three times.
- Task 11: `m4l_auth`'s field list gains `repo_alias`.
- Task 12: six tests in `test_codex_persona_params` (four renamed: account servers off,
  operator layers off, an unknown layer refuses even with `allow_mcp`, the skill-install
  setting on every run); `test_claude_persona_options` → `test_a_repo_that_allows_mcp_stays_strict`;
  `test_codex_git_pin_env::test_no_pin_means_no_policy` (thread config has `features`);
  `m4l_auth` gains `mcp_pins`.
- Task 14: `test_isolated_host_passes` expects the new server lines;
  `test_macos_network_needs_the_repo_opt_in` → `test_a_network_command_fails_delivery_on_every_platform`;
  `test_docs_m3c` gained the M4S lines, the pending set and a strict xfail for Task 18.
- Task 15/21: the strict xfail for the orchestrator finding, removed by Task 21;
  `test_orchestrator_today_holds_all_three_legs` → `…_holds_at_most_two_legs`.
- Task 16: `test_workflow_questions::test_agent_config_gate_actions` (the gate's wording).
- Task 19: `setting_sources` `[]` in `test_claude_runtime`, `test_claude_capability`,
  `test_claude_persona_options`, `test_claude_build_hook`, `e2e/test_m3b_flow`; the model
  credential names in `test_env`; the auto-memory switch in `test_claude_brain`'s env;
  `test_agent_setup` (the role text: the repo's files "never override the role
  description above"); `test_rule_of_two`'s label helper; `e2e/test_m3b_flow` (the Codex
  note gone, the untrusted thread asserted); `test_cli_personas` and
  `test_repo_registry_fixes` (the new wording); `test_m4s_credentials` (its config lists
  accounts).
- Task 18: `test_docs_m3c` (the pending set emptied, the strict xfail removed, the test
  now checks every M4S line); the wording sweep's assertions:
  `test_core_steps` (`cap_detail`, `agent_config`), `test_linear_writeback::test_not_approved_names_its_source`,
  `test_pr_body` (the cut body, the not-approved body,
  `test_not_approved_without_config_paths_has_no_config_line`, now stricter: it rejects
  both headings, `test_not_approved_heading_names_its_source`), `test_publication` case
  (12), `e2e/test_m4_agent_config` (the prompt text), and the web UI's
  `QuestionCard.test.tsx`, `WorkflowTimeline.test.tsx`, `StackReviewPage.test.tsx`,
  `StackLinks.test.tsx`.

## E2E artifacts

Every M4S scenario writes a deterministic artifact (ids, SHAs and temp-path digests
aliased, no times), compared on every run (`SWITCHBOARD_UPDATE_ARTIFACTS=1` regenerates).
sha1 (`shasum`) at Task 18:

| scenario | test | artifact | sha1 |
| --- | --- | --- | --- |
| harness smoke (Task 16) | `test_m4s_harness_smoke.py` | `m4s_harness_smoke.e2e.json` | `8cdb5fe8dadde1c42935d7f27c1bb990d2c230e4` |
| 1 config gate (Task 16) | `test_m4s_config_gate.py` | `m4s_config_gate.e2e.json` | `3f89d3f40efc3749dc2e62dc1c357c0c3357ed7d` |
| 2 orchestrator wake (Tasks 16, 21) | `test_m4s_orchestrator_wake.py` | `m4s_orchestrator_wake.e2e.json` | `036b0d0fc82ec568333b0750c419b2c2f84468b7` |
| 3 tools and hook (Task 16) | `test_m4s_tools.py` | `m4s_tools.e2e.json` | `d54ea740a22ffd409447027e1ab07fee0055c5be` |
| 4 egress (Task 17) | `test_m4s_egress.py` | `m4s_egress.e2e.json` | `34d18dbc2abfdc4b3e6c5982cfd1a8cd500ba6b3` |
| 5 MCP (Task 17) | `test_m4s_mcp.py` | `m4s_mcp.e2e.json` | `5f9849a6bfdc4eee8fffcc76856b598ae28d0795` |
| 6 secrets (Task 17) | `test_m4s_secrets.py` | `m4s_secrets.e2e.json` | `a6f41ace8338cf1d6cbb5488de896e1fc9a00418` |
| 7 Rule of Two (Task 17) | `test_m4s_rule_of_two.py` | `m4s_rule_of_two.e2e.json` | `12d212356aa9922e657ff649545cb9673ea29b00` |
| 8 git config guard (Task 16) | `test_m4s_git_config_guard.py` | `m4s_git_config_guard.e2e.json` | `241bd5e5d51709dc8a9201fdd64405373fef4bf6` |
| repo instructions as data (Task 19) | `test_m4s_agent_context.py` | `m4s_agent_context.e2e.json` | `7656182f0657b692f45459d5a40fcf5d4c9ee756` |
| the same, stack review (Task 19) | `test_m4s_agent_context.py` | `m4s_agent_context_stack.e2e.json` | `3393490aa550c37d82736a31420670a7a868c6f0` |
| credential canary, real Claude CLI (Task 19) | `test_m4s_credential_canary.py` | `m4s_credential_canary.e2e.json` | `4dc650c6b97d211c24a30443ac68179185daaa45` |
| pre-PR exfiltration scan (Task 20) | `test_m4s_exfil_scan.py` | `m4s_exfil_scan.e2e.json` | `f0725c0dc09046c433e9c1d36fcbabca5b6c4fc8` |
| orchestrator relay between runs (final fixes C, C2) | `test_m4s_relay.py` | `m4s_relay.e2e.json` | `6bd8a64c1f7cd09de11fa49533c35aa9fa3f1d1e` |
| stack gate leaves CI out (final fix E) | `test_m4s_stack_ci.py` | `m4s_stack_ci.e2e.json` | `3d348893ab0c98d1bc364fca752f371f7248c724` (at fix E) |
| MCP launchers, exfil scan and laptop git (final fix D) | `test_m4s_fix_d.py` | `m4s_fix_d.e2e.json` | `72b89f89022bd70b922c6f6fb9e2a2d6a9765771` (at merge) |
| published text scanned before it is sent (final fix A) | `test_m4s_published_text.py` | `m4s_published_text.e2e.json` | `c322d94e068cc192eacc5b5077a4eb644cb8075b` (at merge) |

Older artifacts that M4S changed, and why (each diff checked line by line):

| artifact | sha1 at Task 18 | changed by |
| --- | --- | --- |
| `m3b_flow.e2e.json` | `c0cf31b2fb710cc3301ea51f20ae208604aaba9e` | Task 8 (`git_pin` lists `GIT_ASKPASS`, blanked by the scrub); Task 19 (`setting_sources` `[]`, the role text, the Codex AGENTS.md note gone) |
| `m3c_flow.e2e.json` | `38fbc346c398542fc11088b3b2e0d1fafa70d38d` | Task 19 (the `repo add` hint: no Codex trust entry needed) |
| `m4l_auth.e2e.json` | `593c53ae1ea90dbc5e72bdca1e5daa31e0e000b6` | Tasks 5, 11, 12 (the `RunSpec` field list gains `tools`, `repo_alias`, `mcp_pins`) |
| `m4b_trusted_base.e2e.json` | `dc91a1004ac7e1603177d83db1612eaad3644be5` | Task 19 (the gate's line about what a change does after merge); Task 18 (the stack gate's "agent or CI configuration file") |
| `m4_agent_config.e2e.json` | `4455d6a326392b9117a8789268575f80a329db7d` | Task 18 (the denied change's required correction and summary, the cap detail) |
| `m4_cap.e2e.json` | `930cde5a363c18e9b8aae0a62c41157b6ab93a4a` | Task 18 (the not-approved PR body's "Agent or CI configuration changed" line) |

Task 18's wording sweep also regenerated `m4s_config_gate` (the required correction) and
`m4s_agent_context_stack` (the gate detail): the user-facing texts Tasks 1 and 16 had
listed (the revert packet, the correction source in the builder's prompt, the PR body,
the Linear write-back reason, the stack gate and refusal, the cap detail, the superseded
step's error, the dashboard's titles, badge and labels) now say "agent or CI
configuration", because since Task 1 the gate also covers CI files. No browser artifact
changed (none names the gate), and the identifiers (`agent_config`,
`agent_config_paths`, `stack_config`) are unchanged.

What the scenarios show, in short: (1) a `.github/workflows` change asks before review,
deny pushes nothing, five CI paths (one a symlink into `.github`) come as one question;
(2) worker text in a `run_idle` wake cannot steer, queue or close, the operator's message
can; (3) every role's real options carry its profile and the hook, a repo's `curl` and
`WebFetch` allows are overridden, a Codex `webSearch` item fails the run; (4) rendered
hosts are exact and installed byte for byte, the real proxy refuses every bypass of the
Review Focus list, the launcher's argv and env are exactly the allowlist, a missing
namespace fails the run `egress`, offline validation holds; (5) an unpinned, changed or
unpinned-again server refuses the start, launchers and worktree commands cannot be
pinned, a Codex account's own server is off; (6) no planted canary reaches any surface
for a task from every intake source and a stack review, and an undeclared source fails
by name; (7) no role holds three legs, each §9 mutation flips exactly the expected roles;
(8) a planted `.git/config` filter stops the freeze with the trust fix and never runs;
plus Task 19's instructions-as-data and credential canary, and Task 20's scan stopping a
base64-encoded token.

## Production bugs found

Found by the M4S agents, their tests or the evaluator, and fixed on this branch:

- **The orchestrator held all three legs** (Task 15's evaluator; M4 behaviour). In a
  non-user wake `create_task(queue=true)` queued a task the next tick started as a build
  run with the orchestrator-written body, on any registered repo (with its egress
  hosts), and `close_task` (ungated) stopped a manual task's running run and removed its
  worktree with `--force`, around Task 2's `stop_run` gate. Fixed by Task 21.
- **A nested repository ran its filter as the daemon** (M4R Task 6; M4 code). The
  daemon's `git status` / `git diff` entered a nested repository a worker added to the
  index and ran its config's clean filter as the daemon user; `-c
  diff.ignoreSubmodules=all` alone did not hold (a worker's `.gitmodules` overrides it).
  Fixed by Task 20 (`--ignore-submodules=all` on every work-tree compare, and agent starts
  refused for the CLI's own `git status`).
- **`verify_objects` let a planted blob or subtree through** (Task 20; git 2.54): fixed by
  re-hashing every listed object through `git cat-file --batch`.
- **`merge-tree` ran configured merge drivers** in the freeze and publish conflict checks
  (Task 13's residual): fixed by Task 20.
- **`::` was not a blocked address** (Task 7): Linux dials `::` as the local host, so an
  AAAA answer of `::` could have reached a local port 443; `BLOCKED_NETS` gained `::/96`,
  `::ffff:0:0:0/96`, `64:ff9b:1::/48` and `ff00::/8`.
- **The Telegram token file was readable by sandboxed Bash** (found by Task 4): it was
  not in `Config.sandbox_deny_read()`; Task 11 added it.
- **The delivery gate's Telegram text said "agent configuration" for CI paths** (Task 16,
  scenario 1): `channels/render.py` fixed.
- **An account using `model_key_env` would never be picked** (Task 19's finish): runs
  honoured the opt-in but `AccountProber` did not, so the probe saw no login and marked the
  account "needs login". Fixed in `core/account_health.py`.
- **Task 20's own regression** (`896e4bc`, caught by its full-suite run): the nested-repo
  check ran `git ls-files` in a git dir without an index and refused the start; it now
  returns early without an index (an unreadable index still refuses).
- **Plan defects caught before they shipped**: the post-start Codex web-search check (Task
  5: `config/read` never shows a thread's config; it would have refused every default
  account), the proxy unit unable to read its hosts file and the namespace unit's boot
  ordering cycle (Task 10).

## Live checklist

**Not run; pending the operator.** Nothing in M4S has run on a host: no root, network
namespace, socket activation, nft, sudo hop or real account was used. Each item is in the
deploy README's "M4S live checklist" (step 11) and checklist item 19; record the real
output here, and a mismatch as an open item with a fix in the code (never a fake adjusted
on its own). Every item fails closed if it does not hold.

| # | check | result |
| --- | --- | --- |
| L1 | the proxy socket listens on `127.0.0.1:3128` inside `sb-ro` (systemd ≥ 248) | pending |
| L2 | the hosts a planner and a Codex review contact are all in `egress.model_hosts` (record the list) | pending |
| L3 | a builder's `uv pip download` works through `httpProxyPort`; `curl https://example.com` gets 403 | pending |
| L4 | `sb-netns-exec sb-b-<alias> probe --` reports the five checks sealed | pending |
| L5 | `sbworker` in the host namespace cannot reach the network (backstop) | pending |
| L6 | codex-cli honours `web_search = "disabled"` (no `webSearch` item, or the run fails `policy`) | pending |
| L7 | the build hook's `ask` beats a repo's `Bash(curl:*)` allow with the real CLI | pending |
| L8 | WebFetch does not exist in a build session; record the CLI's tool names | pending |
| L9 | `account login` for Claude and Codex works through `sb-ro` | pending |
| L10 | a pinned server's tools appear; editing its binary refuses the next start | pending |
| L11 | doctor on the server: every M4S line PASS or an accepted WARN | pending |
| L12 | macOS: `git credential fill` in a builder runs no helper; `SSH_AUTH_SOCK` empty | pending |
| L13 | `ip netns identify` gives `sb-b-<alias>` for a builder, `sb-ro` for every other CLI | pending |
| L14 | the daemon reads the install dir; a missing `sb-ro.sha256` fails a run `egress` with the fix | pending |
| L15 | a global sandbox domain reaches the sandbox but the proxy refuses it; record whether the CLI applies `allowedDomains` with `httpProxyPort` | pending |
| L16 | the units verify, the namespace has only `lo`, both active after a reboot, `resolv.conf` empty | pending |
| L17 | the proxy runs as `sbproxy`, empty bounding set, `NoNewPrivileges`, reads its `LoadCredential=` copy | pending |
| L18 | sudoers parses, four commands, the hop works and refuses a bad namespace | pending |
| L19 | `egress-setup` twice restarts nothing; a wildcard is refused; an unwanted namespace is left in place | pending |
| L20 | `nft -c` passes and the backstop rule is loaded | pending |
| L21 | a builder sees only the base commit's `CLAUDE.md`; no settings `env`, no `SessionStart` hook; `--setting-sources=` and `autoMemoryEnabled:false` in argv | pending |
| L22 | no `MEMORY.md` appears after two runs (server and laptop) | pending |
| L23 | a Codex review neither loads the checkout's `AGENTS.md` and skills nor writes a trust entry | pending |
| L24 | a model key in the daemon's env is invisible to a builder's Bash on Linux (PID namespace); record `enableWeakerNestedSandbox` | pending |
| — | a nested repository under a real `sbworker` (Task 20): the next agent start is refused, no filter runs | pending |

## Open items and accepted risks

- **Everything under "Live checklist"**; `tests/live/test_m4s_live.py` does not exist.
- **Rollback needs the pre-upgrade database backup**: an older build refuses a schema-8
  database (`SchemaTooNew`); the deploy README's step 0 and rollback say how.
- **Accepted risks** (deploy README, "Accepted risks (M4S)"; doctor names what it can):
  - **R1, the model endpoints** accept data for any account; workers hold no other key.
  - **R2, upload-capable hosts** a repo lists are reachable for any purpose (no TLS
    interception); doctor's `upload-capable hosts`, a read-only mirror is the fix.
  - **Laptop mode is best effort**: no namespace or proxy; approved command escapes,
    `excluded_commands` and the CLIs' own connections are not confined (doctor's
    `egress` WARN).
  - **Codex reads everything on a laptop** (unchanged; `codex read isolation`).
  - **macOS cross-process environment read**: a sandboxed command can read the launch
    environment of the user's other processes (`sysctl(KERN_PROCARGS2)`), the daemon's
    included, so anything exported into the daemon's environment stays readable that way
    (keep model keys in account dirs, the bot token in `telegram_token_file`); Linux
    relies on bubblewrap's PID namespace (L24). An account with `model_key_env` hands
    its key to every sandboxed command its runs start (doctor WARNs).
  - **Workers can move refs** (A-1b, unchanged): `refs/remotes/origin/<default>` could be
    repointed before `repo mcp-pin` reads it; the printed table is the review.
- **Exposures that remain (Task 19):**
  - Core still reads the checkout's `.claude/settings.json` twice: the env refusal (now
    redundant, kept because it fails closed; a builder can use it to stop the reviewer's
    run from starting, after the agent-config gate showed the change) and
    `enabledPlugins` (a builder or a PR author can switch the reviewer's operator plugins
    off).
  - `describe_setup` (the run's Setup, `repo setup`, doctor's `repo setup <alias>`) still
    reports repo hooks and missing hook binaries that no longer run.
  - The untrusted Codex project relies on codex-cli honouring the thread setting (0.159.3
    does, offline); the after-start check sees only trust written to disk (L23).
  - The gate's line "Agents in this repo will follow these instructions, from the base
    branch after merge" reads oddly when only CI files changed (kept as specified).
- **Exposures that remain (Task 20):**
  - M3's `ensure_worktree` checks out `sb/<task>` with the daemon user's global git
    config: a global git-lfs filter would run there (a worker chooses paths, not the
    program).
  - A repo with populated real submodules refuses agent starts (the nested-repo check).
  - Agent git pins cannot carry `diff.ignoreSubmodules` without new sudoers names (the
    read-only pin is at seven pairs), so the session refusal is the control there.
  - M4R's checkpoint `capture_diff` passes `--ignore-submodules=all`, which `daemon_git`
    accepts as is (a merge note for M4R).
  - The exfiltration scan is a tripwire: it flags known shapes, encodings, entropy, new
    URL hosts and dumps; data encoded some other way passes.
- **Task 13 residual**: a write between the guard's hash and git reading `.git/config`
  cannot be fully closed; the window is narrowed to just before the add.
- **Task 12**: the spec's `run.policy_refused` event for MCP refusals was not added (the
  run's failure records it); a server's MCP command must be readable by the daemon.
- **Task 14**: the backstop parser accepts `nft list` output by name or uid, `oif` or
  `oifname`, either set order; the real format is L20's to confirm.
- **Task 9**: config load warns on `network: true` instead of refusing (doctor FAILs and
  admission refuses).
- **Task 5**: the second `config/read` (the old trust probe after thread start) is no
  longer tested; Task 19 replaced trust handling (`codex._probe_project_trust` UNUSED).
- **Task 2 / 21**: `create_delivery` from a non-user wake makes an unqueued draft (M4
  behaviour, documented and pinned).
- **Flaky under load** (not M4S code; seen at gates while M4R ran alongside):
  `test_stack_kind.py::test_a_crash_inside_the_findings_write_leaves_nothing` and
  `test_validation.py::test_macos_sandbox_stops_the_launchservices_escape` (an
  `infra_error` once; passes alone 4 of 4). For the final fix round.
- **The ledger** (`docs/superpowers/ledger.md`): M4S's actuals against the 5.5-7h
  estimate are the controller's to write once the PR is open; the build ran from 13:28 on
  2026-10-05 to 09:02 the next day, including two session limits and an overnight
  machine sleep (see "Method").
- Still open from M4, M4L and M4b: see their records ("Open items").

## Final review

PLACEHOLDER: the controller fills this section with the two read-only reviewers' results
(security and runtime; product, API and docs), the rulings on each finding, the fix
round's commits and the final counts (`uv run pytest -q`, `tests/e2e` twice, ruff, the web
UI's vitest, build and browser flows, the OpenAPI diff).

## Post-implementation cleanup proposal

The operator's standing rule: propose what to delete, delete only after approval.
Nothing below has been deleted.

- UNUSED code kept by M4S: `config.DEFAULT_SANDBOX_DOMAINS` (empty),
  `ValidationConfig.macos_network` / `linux_network`, `validation.MACOS_NETWORK_RULE` and
  the two old refusal texts, `check-worker`'s unreachable "0 or 1" line,
  `codex.project_mcp_overrides`, `codex._probe_project_trust`, `doctor._codex_trust`,
  `agent_setup.codex_trust_toml` and the `switchboard codex-trust` command (not needed
  since Task 19).
- The merged task branches (`m4s-t1` .. `m4s-t21`, `m4s-t19b`) and their worktrees,
  `switchboard-m4s-plan`, and the session scratchpad (`m4s-briefing.md`, `m4s-notes.md`,
  `ro2-audit.md`, the research copies).
- The research report at the repository root
  (`switchboard-radar-prompt-injection-mcp-security-2026-10-05.md`): move it (`git mv`) to
  `docs/superpowers/research/reports/2026-10-05-prompt-injection-mcp-security.md`.
