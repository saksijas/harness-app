# Switchboard M3b: execution record

Companion to the [M3b plan](2026-10-02-switchboard-m3b-personas.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M3b)") and the
[M3a execution record](2026-10-01-switchboard-m3a-runtime-foundation-execution.md). The
plan says what was intended; this record says what was built, where it deviates and
why, what the reviews found, and what is still open. Where the plan and the code
differ, the code is what is described here. Keep it up to date when M3b code changes.

- Branch: `switchboard-m3b`, off `main` at `e2e1a16` (the plan said `switchboard-m3`;
  M3a was merged first as PR #5, a fast-forward). First code commit `015cf2f`
  (2026-10-02); integration head before Tasks 11 and 12 `ac964c9` (2026-10-04). Task 12
  was done on `m3b-task12` (off `ac964c9`), Task 11 on `switchboard-m3b`; the controller
  merges both.
- Method: subagent-driven development, as in M1 to M3a. Each task was implemented by a
  fresh agent (failure modes first, tests before code, per `AGENTS.md`; E2E as the
  primary mechanism), reviewed by a separate read-only agent, then fixed by a fix agent.
  All subagents ran on Opus. From Task 3 on, the review of task N ran in parallel with
  the implementation of task N+1 (the reviewer worked read-only in a detached scratch
  worktree). From Task 6 on (user request) tasks ran in parallel git worktrees: Task 6
  in the main checkout, Task 7 on `m3b-task7` (off Tasks 5 and 8), Tasks 9 and 10 in
  their own worktrees off `83b84af`, Tasks 11 and 12 in parallel at the end; the
  controller merged the branches. On 2026-10-04 two agents stalled during an account
  switch; both were resumed with their context (SendMessage), and no work was lost.
  Nothing was deleted at any point (standing user instruction).
- Result at `ac964c9` (all of Tasks 1 to 10 and every review fix merged): 1281 pytest
  passed, 4 skipped, 8 deselected (live); 130 web-ui tests; `npm run build` ok;
  `ruff check` clean. After Task 12 (`m3b-task12`): 1316 passed, 4 skipped, 8 deselected.
  Task 11 alone (on `switchboard-m3b`): 1282 passed. Final merged count (Tasks 1 to 12,
  `switchboard-m3b` at `5234969`): 1317 passed, 4 skipped, 8 deselected. After the final
  review's fix wave and its last fixes (see "Final review and fix wave"): 1393 passed,
  4 skipped, 8 deselected; web-ui unchanged since the product fixes (130 passed).
- E2E artifact (Task 11): `switchboard/tests/e2e/artifacts/m3b_flow.e2e.json`.

  sha1 `7eaeeecb76de54bab9a626c9afdee4c6dd059e0a`, byte-identical across three
  regenerations and seven further runs. Steps (Review Focus in brackets):
  1. presets seeded; the stock-shaped `superpowers` (ships `hooks/`) shows unusable,
     warnings on Planner and Builder [2];
  2. persona create 201; `skills: ["all"]` a trimmed 422; case/space and fullwidth
     (NFKC) name clashes 409; no partial write; PATCH effort [5];
  3. Planner on a platform-like repo: `claude_code` preset + persona text + repo-first
     + `platform-spec` + read-only paragraph; superpowers dropped because the repo
     disables it (checked before the host rejection); `strict_mcp_config`, no `skills`
     option, `setting_sources == ["project"]`, capability hook, git pin; dead graphify
     hook is a warning and the run runs; out-of-repo skill symlink not listed [1, 2];
  4. read-only routes: writes to `src/`, `.switchboard/../src`, `.switchboard/link -> ..`
     denied; `.switchboard/plan.md`, `git status`, `Skill`, `Read` allowed; `sed -i`,
     `git commit`, `echo >`, `tee` asked; operator deny holds, source unchanged [3];
  5. Planner edited and the daemon restarted: the resumed run keeps the old text, a new
     run gets the new one [4];
  6. Codex Reviewer: read-only thread and turn, repo `linear` MCP server turned off,
     skill MCP install off, git pin via `shell_environment_policy`; `src/a.py` change
     declined without asking, `.switchboard/review.md` accepted; run notes for the MCP
     servers and the untrusted project [1, 3];
  7. archived Builder refused for a new task (422), still resolves for the draft that
     named it; default `code` resolves to Fast Builder [4];
  8. orchestrator `create_task` accepts `" planner "`, errors for `Wizard` and archived
     `Builder` list the usable names [4];
  9. `GET /api/repos/app/setup`: skills per directory, role mapping, hook `exists:
     false`, MCP servers for both runtimes, `enabledPlugins` [2].
  No production bug found.

- Live tests: Codex 5/5 passed against codex-cli 0.159.3 (see "Live results"). The
  Claude live tests were not run.

## What shipped

Commits (`git log --oneline e2e1a16..ac964c9`, then Tasks 11 and 12). Review verdicts
are the separate reviewer's; "fix commits" are the fix agent's answers to that review.

| task | commits | scope | review verdict | fix commits |
| --- | --- | --- | --- | --- |
| 1 | `015cf2f` | personas table, strict `PersonaSpec`, Core CRUD (migration 2) | ready, minors | `f4b8959` (vacuous migration test now migrates a real version-1 run; a no-op PATCH writes nothing) |
| 2 | `b8b9747` | committed presets (`personas_seed.yaml`), operator plugin directory scan | ready with fixes | `f08b663`, `7fe6cc1` (scan never raises; `hooks`/`mcpServers` in any plugin `.md` frontmatter rejected; root `settings.json` rejected; casefolded keys; 1 MB `plugin.json` cap; concurrent seeding and all-fallback-names-taken skip the preset; symlinked plugin reported at its resolved path) |
| 3 | `b92fe5d` | task modes, persona resolution, per-run snapshot | ready with fixes | `bbd27c4`, `f49d5d3` (queue stall: `start_task` checks the snapshot's runtime and parks a task with no usable account; `PersonaMismatch` on start is a 409) |
| 4 | `ab0c24c` | read-only capability in policy, Claude and Codex | **not ready** (`git grep -O` runs a program; zsh `=(...)` and glob qualifiers; hard links into `.switchboard/`; a git config planted through `commondir`) | `810f2f4`, `57b87a4`, `563593c`, `c788bc3`; re-review "fixed with residuals" -> security round `e4d7102`, `10da8ab`, `f129e00`, `bcda017`, `987f369` (below) |
| 5 | `103fb58` (merged `abb998d`) | repo setup detection, role-to-skill mapping, plugin and MCP policy | ready with fixes | Important 1 and 2 went to the Task 6 implementer (in `ba1bfd2`); minors B1 to B7 in `7a5b0a9` |
| 8 | `723deb0` (merged `837b2cf`, `7bebeda`) | orchestrator `create_task` takes `mode` and `persona` | ready | minors left open (see "Open items") |
| 7 | `83b84af` | personas API, task mode and persona, effective setup, repo setup report | ready with minors | `976bafb` (bounded 422s, kept accounts rule, C0 controls refused, NFKC names, `RunManager.snapshot_of`) |
| 6 | `ba1bfd2` | runtimes apply persona instructions, effort, plugins, MCP policy | ready with fixes | `6d8ea86`, `621a21b`, `9fb0792`, `30e1c5e` |
| 9 | `686337c` | dashboard Personas page | reviewed with 10 as one | see 10 |
| 10 | `7b25bbe` (merged with 9 as `4c585a0`) | New task mode and persona, run Setup section | **not ready** (the controller's merge dropped a `}` in `styles.css`: the Setup section overflowed by 1372 px at 390 px) | `7d33dd4` (brace), `42555bb`, `e9ecbfe` (phone-width E2E guard, nav wraps, honest skill hint, persona-gone notice, accessible labels) |
| integration | `bf8a9e5`, `e25d450`, `ac964c9` | `m3b-dash` into `m3b-integ` into `switchboard-m3b`; a lint fix | controller | |
| 11 | `8317fbc` | M3b E2E flow and artifact (9 steps) | controller (deterministic artifact, no production bug) | |
| 12 | `b1c74e4`, `3944239`, `5234969` | doctor checks, CLI, READMEs, config example, roadmap "As built (M3b)", this record | final review (below) | see "Final review and fix wave" |

Security fix round after the Task 4 re-review (on `switchboard-m3b`):

| commit | item | scope |
| --- | --- | --- |
| `e4d7102` | A1 | the git pin requires `.git/worktrees/<task>/commondir` to read `../..` (or resolve to the real `.git`); a repointed one refuses the pin, and the dashboard's changed-files query refuses with a `commondir` error (git's ref store follows that file even with `GIT_COMMON_DIR` set, git 2.54) |
| `10da8ab` | A2 | build runs pinned too (`build_git_env`); an unsafe pin refuses the build run |
| `f129e00` | A4 | Codex runs get the pin of their capability; `codex-worker` validates every `GIT_*` value; 14 names in its `env_keep` |
| `bcda017` | A3 | read-only `grep` may not recurse (`rg` stays the recursive search) |
| `987f369` | A5 | doctor flags `include.path` / `includeIf` in a repo's `.git/config` |
| `7a5b0a9` | B1-B7 | Task 5 minors: valid TOML trust blocks for any path; MCP and `enabledPlugins` names capped (100 x 128 chars, `false` entries kept first); detection bounded to 10 s; hard-linked setup file is a problem; relative hook binary outside the repo is "cannot tell"; no "role description above" without persona text; skill names filtered before the 500-entry cut |

Task 6 fixes (Codex review rulings and the system-prompt discovery):

| commit | scope |
| --- | --- |
| `6d8ea86` | Codex commands keep the git pin whatever `shell_environment_policy` says: the pin is sent as `shell_environment_policy.set` on every thread (a repo's or the operator's `ignore_default_excludes = false` strips every `*KEY*` name, so `GIT_CONFIG_COUNT` survived without its keys and every git command failed); an active `include_only` is extended by the pin's names |
| `621a21b` | MCP policy fails closed: non-project layer types allowlisted (codex-cli 0.159.3), anything else refuses; any `config/read` failure refuses while `allow_mcp` is false; run note naming the servers turned off; `skill_mcp_dependency_install = false`; trust probe on new threads only |
| `9fb0792` | every new Claude session gets the `claude_code` preset (see "Decisions as built", 15) |
| `30e1c5e` | resumed runs re-check their plugins and drop a rejected one with a run note |

## Rulings during execution

1. **Parallel worktrees** (user request): from Task 6 on, independent tasks ran in their
   own worktrees and the controller merged them. Reviews ran read-only in detached
   scratch worktrees.
2. **Task 4 (not ready)**: fix by allow-lists, not deny-lists: each read-only Bash
   command has explicit allowed options, `git grep` is no longer auto-allowed, a strict
   unquoted-character set, `nlink == 1` for artifacts. `diff.external` is **not**
   overridden: an empty value makes git try to run `""` and breaks every `git diff`;
   with config pinned to the immutable real config and `--ext-diff` not allowed, only the
   operator can configure one.
3. **Task 4 re-review residuals** became the security round A1 to A5 above. Accepted and
   recorded instead of fixed: the hard-link check is time-of-check/time-of-use (a build
   run of the same task could swap the file between check and write); the pin is
   computed once per session, at open.
4. **Task 5 Important 1 and 2** (Codex MCP fail-closed when `.codex/config.toml` cannot be
   parsed; structured `mcp_servers` overrides, since a server may be named `a.b`) were
   given to the Task 6 implementer rather than a separate fix agent.
5. **Deferred from Task 2/3 to Task 7**: PATCH checks only newly added plugins (the
   seeded Planner and Builder name the stock `superpowers`, which the scan rejects, so
   editing a preset would otherwise 422); the plugin scan runs before the DB write lock;
   a pydantic `ValidationError` from a patch is a 422; the queue route checks the
   persona's runtime, not `default_runtime`. All done in `83b84af`.
6. **Task 6 review** (ruled by the controller): non-project config layers are an
   allowlist; any `config/read` failure refuses the run while `allow_mcp` is false
   (ruling 6, with or without a `.codex/`); `skill_mcp_dependency_install = false` is
   sent with the MCP overrides (ruling 7); every new Claude session gets the
   `claude_code` preset (ruling 3) and `test_defaults_match_the_m2_options` was changed
   deliberately to say so.
7. **Codex read-only sandbox**: kept as `read-only` with `.switchboard/` writes only
   through file-change approvals. The alternative (thread read-only plus a turn with
   `cwd = <worktree>/.switchboard` and `workspaceWrite` with no writable roots) was
   proven on macOS only and is not adopted; revisit only if read-only tools need a temp
   dir.
8. **`qa` role**: the plan is silent; a `qa` persona may have either capability (only
   `plan`/`review`/`review_stack` require `read_only` and `build` requires `build`), and
   it serves `code` and `deliver` tasks.
9. **Disabling every account of a provider** is capacity, not a refusal (final review
   P1, reversing the Task 3 fix rule "all disabled -> park", which was a regression from
   M3a): "Start now" queues the task (201 with a `note`; the orchestrator's result
   carries the same note) and the queue keeps that runtime's tasks QUEUED, as for a
   cooldown, so they start once the operator enables an account. Only a runtime with no
   account CONFIGURED is refused, before the task is created (API 422, orchestrator tool
   error, CLI exit 2); a queued task whose runtime lost its last configured account is
   parked as a draft (`task.start_failed`).
10. **Dashboard runtime**: New task no longer sends `runtime`; the server derives it from
    the persona, so a Codex persona never meets a hard-coded `claude` (422).

## Final review and fix wave

The final review of `switchboard-m3b` at `5234969` (1317 passed, 4 skipped, 8 deselected)
ruled one product round and one security round, applied in parallel on separate branches
and merged by the controller.

### Final review: security fixes

Controller rulings S1 to S4 from the final security review, fixed on `switchboard-m3b`
(failure-mode tests written first and seen failing, then the fix). Full suite after the
wave: 1367 passed, 4 skipped, 8 deselected (live); `ruff check` clean.

1. **S1a (important): runtime lock per worktree** (`20f92e4`). A repo's
   `.claude/settings.json` `env` block reaches the Claude CLI and its Bash commands on
   top of `options.env`, and Codex's `workspaceWrite` sandbox can write that file; a
   task whose persona runtime is PATCHed from Codex to Claude reused the worktree.
   `start_task` now refuses a run whose runtime differs from the task's FIRST run
   (source of truth: the task's existing run rows, the oldest `runs.runtime`; no new
   column or event), before any claim, worktree or run row. `RuntimeLocked` subclasses
   `RuntimeUnavailable`, so the existing handlers give the readable reason: 409 from
   `start_or_409`, a tool error from the orchestrator's `start_run`, and the queue parks
   the task (`task.start_failed`). The message names both runtimes, the first run and
   the fix (switch back to a persona of the first runtime, or create a new task). The
   lock is per task, not per worktree directory: a released and re-created worktree
   checks out the same branch, which carries what the first runtime committed.
   `core/runs.py` was touched only for this check (and the exception class).
   Tests: `tests/test_runtime_lock.py` (Codex run, persona PATCHed to Claude, start
   refused; the reverse; no run row, no held claim, no session; same runtime allowed;
   409, tool error, queue park).
2. **S1b: defence in depth** (`3aab494`). `detect_setup` reports the env names of
   `.claude/settings.json` (`RepoSetup.claude_env`, capped like other names) and the
   unsafe ones (`claude_env_unsafe`, computed over ALL names, so the cap cannot hide one;
   an over-long name is shown cut with `...`). `agent_setup.claude_env_problem(root)` is
   the `pin_problem`-style reason; `ClaudeRuntime._open` checks it at every session open
   and resume (both capabilities) and refuses with `WorktreeError("[switchboard] refused
   to start a Claude session: ...; fix: ...")`, so the run fails with that text before a
   CLI starts. Unsafe: any `GIT_*`, `LD_*`, `DYLD_*`, `PAGER`, `EDITOR`, `VISUAL`,
   `SHELL`, `BASH_ENV`, `ENV`, `PATH`, compared upper-cased. Doctor's `repo setup
   <alias>` FAILs on the same reason, and `describe_setup` (doctor and `switchboard repo
   setup`) shows `env [...]` and `Claude runs refused: settings env sets ...`.
   Tests: `tests/test_claude_settings_env.py`.
3. **S2 (minor): Codex hooks in `.codex/config.toml`** (`daabfeb`). codex-cli 0.159.3
   also loads project hooks (`HookSource: project`) from the `hooks` table of the
   project config.toml, in the `ConfiguredHookMatcherGroup` shape. `detect_setup` parses
   it from the same size-capped read as `mcp_servers` and reports it through the same
   `_hooks` shape handling as `.codex/hooks.json` (source `.codex/config.toml`, at most
   `MAX_HOOKS` per file, missing binaries warned). Decision 13 holds: reported, never
   stripped. Tests: `tests/test_codex_toml_hooks.py`.
4. **S3 (minor): `codex-worker` requires both safety pairs** (`aa1dec2`). Whenever
   `GIT_DIR` is set, the `GIT_CONFIG_COUNT` pairs must include `core.fsmonitor=false`
   and `core.hooksPath=/dev/null` (both pins in `core/worktrees.py` set them); each pair
   is still validated alone as before. New bad-env cases in
   `test_codex_worker_validates_the_git_pin`: no pairs, fsmonitor only, hooksPath only,
   fsmonitor twice, read-only pin with only the pager.
5. **S4 (minor): a Claude build run rewrites `.codex/config.toml` for a later Codex run**
   (M2). Covered by S1a's lock; the reverse direction is pinned by the same parametrized
   test (`test_a_task_cannot_switch_runtime[claude]`: Claude run, persona PATCHed to
   Codex, start refused).

Deviations from the rulings, and why:

- S1b refuses more names than the ruling lists, for the same reason (each lets a
  repo-controlled env run a program or undo the pin): `HOME` and `XDG_CONFIG_HOME`
  (git's global config: filters, aliases, `core.sshCommand`), `BASH_FUNC_*` (exported
  bash functions, e.g. a `git` function), `NODE_OPTIONS`, `PROMPT_COMMAND`, `ZDOTDIR`.
- S1b fails closed: a `.claude/settings.json` that Switchboard cannot check (larger
  than 256 KB, a symlink out of the repo, a hard link, invalid JSON, an `env` that is
  not an object) also refuses a Claude session (and FAILs doctor), because the CLI may
  still load it.
- S1a "API 409": the API has no route that starts an EXISTING task directly.
  `start_or_409` (used by `POST /tasks` with `start`, and the M1 form) answers 409 for
  `RuntimeLocked` (tested); `POST /tasks/{id}/queue` still answers 200 and the queue
  parks the task with the reason (`task.start_failed`), because `web/api.py` belongs to
  the parallel product fix wave. A pre-check there (`queue` refusing a locked task with
  409) is a small follow-up (done in "Last fixes", `df89805`).

Unverified:

- "A settings `env` block wins over the SDK's `options.env`" is from the review, not
  observed: the Claude live test cannot run here. The S1b refusal makes it moot either
  way (no Claude session opens with such a key).
- `shellcheck` is not installed on the Mac; the changed `codex-worker` passed `bash -n`
  and its tests only.

### Final review: product fixes

On `m3b-final-product` (off `5234969`). Tests first for every item (each new test failed
before its fix). Result: 1337 passed, 4 skipped, 8 deselected; `ruff check` clean; web-ui
130 passed and `npm run build` ok (the OpenAPI schema and `schema.d.ts` were regenerated
for the new `note` field).

| commit | item | scope |
| --- | --- | --- |
| `2a6541c` | P1 (Important, regression from M3a) | "Start now" with every account of the runtime disabled answered 409 and left a draft, one more per retry. Now (ruling 9): no account configured is refused before the task exists; configured but all disabled or cooling down queues the task (201 with `note`; the orchestrator's result has the same note) and the pump leaves it queued. `start_task` lost its `has_usable_account` refusal (a small local edit in `core/runs.py`); `capacity.waiting_note` words the note |
| `30eea79` | P2 | `default_persona` prefers personas whose runtime can run here (a configured account; for the API and the orchestrator also a registered runtime), then creation order |
| `5e34765` | P8, P9, P2 (CLI) | `repo setup` prints "path does not exist (<path>)"; `persona list` help "list personas (seeds the presets on a new database)"; `task add` passes the configured providers |
| `546e026` | P5 | the orchestrator's persona lookup uses `persona_store.name_key`; `mode` capped at 32 characters; the unknown-persona list capped at 20 names with "…and N more" |
| `5fbf1f9` | P6 | a PATCH that changes the `role` of a persona named by tasks that are not done or cancelled is a 409 naming the count (checked inside the write transaction); other edits and archive stay allowed |
| `7249f19` | P7 | snapshot queue and run entries carry `mode` and `persona`; `personas_total`; the prompt states the 20-persona cap. No E2E artifact changed (regenerated: no diff) |
| this commit | P3, P4, P10 | README Modes and Accounts, roadmap "As built (M3b)" (NFKC wording, pre-M3b Codex task, default persona preference, disabled accounts), this record |

Existing tests changed deliberately:
- `test_persona_resolution.py`: `test_persona_runtime_without_a_usable_account_parks_and_queue_moves_on[disabled]`
  pinned the reversed rule; the test keeps only "not configured"
  (`..._without_a_configured_account_parks_...`) and the "disabled" case moved into the
  cooling-down test, now parametrized (`..._cooling_down_or_disabled_keep_it_waiting`).
- `test_render.py::test_status_snapshot_and_format`: pins exact snapshot entries; gains
  the `mode` and `persona` keys (P7).

Notes:
- P3: the code was checked. A NULL-persona task resolves the mode's default for its
  `default_runtime` at start, and `code` accepts a `qa` persona too, so the docs say "a
  Codex `build` (or `qa`) persona".
- P1 consequence: the queue is one FIFO, so a task waiting for a disabled provider at
  the head holds back the tasks behind it, as a cooldown already did (open item for M3c;
  since lifted, the queue is FIFO per runtime: see the last fixes below).
- P2 test that did not fail first: the CLI test, because the CLI change went in with the
  core change; the API, orchestrator and core tests for P2 failed first.

### Last fixes

- `7a2d703` the queue is FIFO per runtime (a runtime with no pickable account holds back
  only its own later tasks; the global slot limit still stops the whole queue);
  `df89805` `POST /api/tasks/{id}/queue` answers 409 with the lock reason for a task
  locked to another runtime (the S1a follow-up); this commit merges the two "Final
  review and fix wave" sections. Result: 1393 passed, 4 skipped, 8 deselected; `ruff
  check` clean; no E2E artifact or API schema changed. Changed deliberately:
  `test_persona_resolution.py::test_persona_runtime_accounts_cooling_down_or_disabled_keep_it_waiting`
  pinned that the Claude task behind a waiting Codex task stays queued; it now starts.

## Decisions as built

The plan's decisions (numbered as there), then decisions taken during execution.

1. **Artifacts path `<worktree>/.switchboard/`**: as planned, excluded from git through
   the common dir's `info/exclude`. An existing artifact must be a regular file with one
   link (`lstat`, `nlink == 1`); a symlink, directory, FIFO or hard link is refused for
   both runtimes.
2. **A repo's permission rules cannot widen a read-only role**: Claude registers an
   in-process `PreToolUse` hook whose deny/ask wins over the repo's `permissions.allow`,
   and `can_use_tool` applies the same decision. Codex read-only runs use the
   `read-only` thread sandbox and `sandboxPolicy: readOnly` on every turn: commands can
   write nothing, not even the private `TMPDIR`. Approved file changes are applied by
   Codex outside the sandbox, so the path check (`lstat`, `nlink == 1`, inside
   `.switchboard/`) is the only limit; anything else is declined, never asked. Command
   approvals stay the operator's, titled "... can write product source".
3. **`ClaudeAgentOptions.skills` is never set**: as planned.
4. **Repo first**: as planned. A found `roles:` mapping drops the persona's plugins and
   fallback skills. `enabledPlugins: false` is honoured by the daemon and is checked
   before the host's plugin rejection (a repo-disabled plugin is reported as disabled,
   not as unusable).
5. **Mode picks the role, persona picks runtime and config, capability is the stricter**:
   as planned, plus ruling 8 (`qa`).
6. **The API and tools store the resolved persona id**: as planned. A NULL-persona task
   resolves the mode's default for its runtime at start, so existing NULL-persona Claude
   `code` tasks now run as the Builder (role text, effort, plugins); the legacy snapshot
   is used only when no persona fits.
7. **Presets**: as planned (Planner, Builder, Reviewer on Codex, Stack Reviewer).
8. **Seeding keyed by `seed_key`**: as planned; a concurrent seeder or an exhausted list
   of fallback names skips the preset with a warning instead of failing startup.
9. **Repo MCP servers are off by default**: Claude `strict_mcp_config`
   (`--strict-mcp-config`). Codex differs from the plan: the servers to turn off come from
   Codex's own `config/read` view of the project layer (it parses `.codex/config.toml`
   whatever Switchboard's detection made of it), sent as a structured thread `config`
   that repeats each server's transport key (codex-cli 0.159.3 rejects a bare
   `enabled = false` for a server it cannot resolve). The run fails closed
   (`CodexSetupRefused`) when that view cannot be read or understood, gets a note naming
   what was turned off, and sends `features.skill_mcp_dependency_install = false`.
   `EffectiveSetup.disable_mcp` is what detection found (report only).
10. **Codex trust: superseded.** The plan said the operator trusts each repo once per
    Codex account. As built: Codex itself writes `trust_level = "trusted"` for the MAIN
    repo path into the account's `CODEX_HOME/config.toml` on any workspace-write
    `thread/start`. After one build run, every later Codex run on that account trusts the
    repo, read-only Reviewer runs included. Read-only starts write nothing. So
    `switchboard codex-trust` and doctor's `codex trust` check only matter for accounts
    that have not run a build in the repo (for example one that only serves the
    Reviewer); the CLI help, doctor's detail and the deploy README (step 5b) say so. The
    run-time probe (`config/read` after a new thread) still posts a note when Codex
    skipped the project layer.
11. **The stock `superpowers` plugin is rejected as shipped** (`hooks/`): as planned; the
    deploy README (step 6b) gives the copy recipe without `hooks/`, and PATCH checks only
    newly added plugins so the presets naming it stay editable.
12. **`Skill` calls are auto-allowed** (plain names) for both capabilities. Change from
    M2, where they were asked.
13. **Hooks are reported, never stripped**: as planned. What a missing hook binary does in
    a live Claude run is not verified (the live test was not run).
14. **Migration version 2**: as planned.

Taken during execution:

15. **Claude system prompt.** M2 and M3a Claude workers ran with an EMPTY system prompt:
    with `system_prompt=None` the SDK (0.2.162) sends `--system-prompt ""`. Since M3b
    every new Claude session gets Claude Code's `claude_code` preset (no prompt flag:
    the CLI's own prompt), with the composed persona and repo instructions appended
    (`--append-system-prompt`). A resumed pre-M3b session (`RunSpec.legacy_setup`) keeps
    its old options, so a session is not changed mid-way. Deliberate, and the biggest
    behaviour change for existing Claude work.
16. **Git pin for every run.** Read-only and build runs of both runtimes get a pinned git
    env (`GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE`, `GIT_CONFIG_COUNT/KEY_n/VALUE_n`
    forcing `core.fsmonitor=false` and `core.hooksPath=/dev/null`; read-only runs also
    `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_OPTIONAL_LOCKS=0`,
    `GIT_PAGER=cat`, `core.pager=cat`). A tampered admin-dir `commondir`, a main
    `.git/commondir`, `extensions.worktreeConfig`, or any other unsafe pin refuses the
    run, for build runs and Codex runs too (a read-only Claude run instead loses the git
    auto-allow). Consequences: repo hooks never run for agent commits; `git -C
    /elsewhere` or `git clone` inside a run still carries the task's pin and may break;
    Codex repos must live under `/srv/switchboard/repos` (`codex-worker` validates the
    paths). The sudoers `env_keep` of both workers gains 14 `GIT_*` names, and
    `codex-worker` validates their values. Doctor's `repo permissions` flags
    `include.path`/`includeIf` and `extensions.worktreeConfig`.
17. **Codex developer instructions are always composed** (repo-first rule, read-only rule,
    skills), also for a run without persona text: a behaviour change for M3a Codex tasks.
18. **Runtime from the persona.** `start_task` checks the runtime the persona resolves to
    (unregistered or no configured account -> `RuntimeUnavailable`, parked by the
    queue; configured but all disabled or cooling down -> queued, ruling 9), not
    `Task.default_runtime`; the orchestrator's `start_run` no
    longer pre-checks `default_runtime`.
19. **A task's worktree stays with its first run's runtime** (final security review S1a,
    S4): a later run on the other runtime is refused (`RuntimeLocked`) before any
    claim, worktree or run. To switch runtime, create a new task.
20. **A repo settings `env` that could undo the git pin refuses Claude sessions**
    (final security review S1b): `GIT_*`, pager/editor/shell names, loader preloads,
    `PATH` and the extras listed above, or a settings file that cannot be checked.
    Reported in the repo setup report; doctor FAILs.
21. **Codex hooks in `.codex/config.toml` are reported** like `.codex/hooks.json`
    (final security review S2; decision 13 unchanged).

## Deviations from the plan

- Branch `switchboard-m3b` (plan: `switchboard-m3`), off `main` `e2e1a16`.
- Task order: Task 8 was implemented before Task 7 and merged into Task 7's branch; Tasks
  9 and 10 were implemented in parallel and merged (`4c585a0`; the agreed dedupes of
  types, hooks and fixtures).
- Task 4: the banned-option approach was replaced by per-command allowed options (ruling
  2); `git grep` is not auto-allowed; the read-only Claude git pin (`563593c`) and its
  sudoers names (`c788bc3`) were not in the plan.
- Task 6: Codex MCP via `config/read` and structured overrides, fail closed, two
  `config/read` calls per new thread (one before `thread/start` for MCP and env, one after
  for the trust probe); the trust probe runs on new threads only. The `claude_code`
  preset for every new Claude session (decision 15) replaced the plan's "append only when
  there are instructions".
- Security round A1 to A5 and the git pin for build and Codex runs (decision 16) were not
  in the plan.
- Decision 10 superseded (Codex writes trust itself).
- Task 12 (this task), adapted to the code:
  - `describe_setup` says per role whether only one runtime can see the mapped skill
    ("Claude only: Codex reads .agents/skills"); hook binaries are de-duplicated.
  - `plugin dir` FAILs for group/other write anywhere inside the plugin tree (the plan
    checked the top directory only: a writable plugin subdirectory would let a worker add
    `hooks/` after the scan); `plugin dir readable by worker` probes the directory and
    each plugin directory, after the `probe python` guard (the plan put it before).
  - `codex trust` accepts the repo path or its realpath as the key, tells a server-mode
    read failure (`could not read ... as sbcodex`) from a missing file, never crashes on
    an odd `config.toml`, and names the build run as the other fix.
  - `persona list` prints the model too; `codex-trust` prints its explanation on stderr
    (stdout stays appendable TOML); `task add` matches persona names with `name_key`
    (NFKC, casefolded; an active persona wins over an archived one) and refuses a runtime
    with no configured account, as the API does.
  - The plan's `test_plugin_dir_checks` called `cfg()` twice on one `tmp_path`
    (`FileExistsError`); the test reuses the config. `test_doctor_personas.py` reuses
    `test_doctor.py`'s server-host fixtures for the worker probe.
  - `test_isolated_host_passes` deliberately lists the two checks every host now reports
    (`repo setup app`, `plugin dir`).
  - The deploy README gained `sbcodex`'s git config in step 6 (`safe.directory`,
    `user.*`: Codex build runs run git as `sbcodex` in worktrees owned by
    `switchboard`), not verified on a host.
- Task 11: the plan's Codex thread config expected only `mcp_servers.linear.enabled=false`;
  as built the runtime disables from `config/read` (transport key kept) and also sends
  `skill_mcp_dependency_install=false` and the git pin, so the scripted project layer
  carries `linear` with its `url`. The plan read Core from the test thread, which breaks
  the single sqlite connection; the E2E goes through the HTTP API or `client.portal.call`.
  Extra probes beyond the plan: the symlink route, `git commit`, `echo >`, `tee`, the
  NFKC clash, the out-of-repo skill symlink, the archived name via the orchestrator.

## Live results

Codex: **5 passed** against codex-cli 0.159.3, run by the controller after the Task 6
fixes (`tests/live/test_persona_setup_live.py` Codex tests and
`tests/live/test_codex_live.py`), with a throwaway `CODEX_HOME`:

- MCP: the repo's servers `{'a.b', 'evil'}` were turned off (the run note names them),
  `codex_apps` connected; `skill_mcp_dependency_install` enabled = False on the thread.
- `AGENTS.md` loaded on a repo that was not trusted beforehand (the workspace-write thread
  start trusts it: the finding behind decision 10).
- Git pin: a Codex build turn ran git with the pin under a repo policy that drops `*KEY*`
  names; printed `GIT-OK`.
- Read-only: an approved `fileChange` wrote only `.switchboard/ok.md`. The decline path
  (a change outside `.switchboard/`) was not exercised live.
- Sandbox: `codex sandbox: file outside the worktree readable = True` (the documented
  laptop-mode read risk stands); the M3a turn/deny/resume test passed.

Command, from `switchboard/`:
`SWITCHBOARD_LIVE_CODEX_HOME=/path/to/throwaway-codex-home uv run pytest tests/live/test_codex_live.py tests/live/test_persona_setup_live.py -m live -q -s`.

Claude: **not run** (needs `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR`). Not verified live: what a
missing hook binary does in a read-only Claude run
(`test_read_only_claude_run_with_a_dead_hook_binary_finishes_and_cannot_edit_source`),
that the CLI's own startup `git status` does not run a planted `core.fsmonitor`
(`test_claude_startup_git_does_not_run_a_planted_fsmonitor`), that a hook `ask` reaches
`can_use_tool`, that our deny beats a repo allow in a real session, that
`--strict-mcp-config` ignores the repo's `.mcp.json`, and whether `--plugin-dir` honours
the repo's `enabledPlugins` (the daemon drops disabled plugins itself, so the run is
correct either way). `tests/live/test_claude_live.py` has no skip guard when the env
variable is missing (pre-existing).

## Open items and unverified

- Claude live tests (above): run once with `SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR` and record
  the printed lines here.
- `safe.directory` on the host: read-only runs set `GIT_CONFIG_GLOBAL=/dev/null`, so
  `sbworker`'s global `safe.directory '*'` does not apply to their git commands; whether
  git then refuses the switchboard-owned worktree ("dubious ownership") needs one host
  run (deploy README checklist item 13). The `sbcodex` git config added to deploy step 6
  is unverified too.
- The daemon's own git calls through the task admin dir read the worker-writable
  `config.worktree` when a repo enables `extensions.worktreeConfig`; doctor's `repo
  permissions` FAIL is the only guard.
- Accepted risks: the `.switchboard/` hard-link check is time-of-check/time-of-use; the git
  pin is computed once per session.
- Task 8 minors: the `mode` cap, the capped unknown-persona list and the `name_key`
  lookup were fixed in the final review (P5). Still open: `create_task(start=True)` whose
  start is refused (workspace busy, a persona mismatch, a runtime that became
  unavailable between the check and the start) leaves a draft and the error has no task
  id, so the model may create a duplicate (pre-existing M2 behaviour). The disabled
  accounts case no longer refuses (P1).
- `shellcheck` and `visudo` were not available on the Mac: run `visudo -cf deploy/sudoers`
  on the host (the sudoers file changed).
- Codex read-only runs cannot use tools that need a writable temp dir (ruling 7 names the
  alternative).
- web-ui tests were not re-run on `m3b-task12` (no web-ui change; 130 passed at
  `ac964c9`).
- From M3a, still open: Codex DB writes on every notification (M2), account homes must be
  dedicated (M5), `requestUserInput` keyed by question text (M8), `ruff format --check`
  not clean for pre-existing files.

- Final security review: "settings `env` wins over SDK env" unverified (S1b makes it
  moot); `POST /tasks/{id}/queue` parks a runtime-locked task instead of answering 409
  (follow-up for `web/api.py`); the S1b list does not cover names that leak rather than
  execute (`ANTHROPIC_BASE_URL`, `HTTPS_PROXY` and similar in a repo's settings `env`
  could redirect the Claude account's traffic): repos are operator-trusted, the
  runtime lock stops a Codex run from planting them, and a Claude run cannot write
  `.claude/` (its sandbox), so only a committed file can set them; doctor's `env [...]`
  line shows them.

## Open items for M3c

- Keep `capacity.pick_account(core, provider, preferred)` (persona
  `preferred_accounts`) and the `RunSpec` fields `instructions`, `skills`, `plugins`,
  `capability`, `effort`, `allow_mcp`, `disable_mcp`, `legacy_setup`.
- `switchboard account login` for Codex (the wrapper is pinned to `app-server`).
- A provider whose accounts are all disabled keeps its tasks queued (final review P1)
  until an operator re-enables one. The queue is FIFO per runtime (final fixes), so such
  a task holds back only its own runtime's later tasks; health checks that re-enable
  accounts would let it start without the operator.
