# Switchboard M3c: execution record

Companion to the [M3c plan](2026-10-02-switchboard-m3c-accounts-repos.md), the
[roadmap](../specs/2026-10-01-switchboard-roadmap.md) ("As built (M3c)") and the
[M3b execution record](2026-10-02-switchboard-m3b-personas-execution.md). The plan says
what was intended; this record says what was built, where it deviates and why, what the
reviews found, and what is still open. The plan was written before M3b was built, and
M3b changed a lot underneath it: where the plan and the code differ, the code is what is
described here. Keep it up to date when M3c code changes.

- Branch: `switchboard-m3c`, off `main` at `f064d5a` (M3b merged as PR #6 on
  2026-10-04). First code commit `3014cee`; integration head when this record was written
  `db4afda` (2026-10-04, every task merged except Task 13, the E2E flow, and the Task 12
  fix round). This record and the docs were written on `m3c-task14` (off `db4afda`).
  Since then: the Task 12 fixes (`13d3969`, `70fb9fd`) merged as `44206e9`, Task 14
  merged as `0ad8256`, Task 13 is `1ca51da` on top of it.
- Method: subagent-driven development, as in M1 to M3b, but in **parallel waves from the
  start** (user preference): implementer, then a separate read-only reviewer, then a fix
  agent, for every task. Every task ran in its own git worktree and branch
  (`m3c-task<N>`, fix rounds `m3c-task<N>-fixes`, plus `m3c-sec-fixes` and
  `m3c-int-fixes`); reviewers worked read-only in detached scratch worktrees; the
  controller merged the branches into `switchboard-m3c` (merge conflicts and a test
  reordering were handed to a merge agent once, `e9df513`). Because the plan predates
  M3b, every agent read a shared, controller-maintained briefing (`m3c-briefing.md` in
  the session scratchpad: migration numbers, the M3b rules M3c must keep, the env/sudoers
  rules for any new worker variable, the git and `vitest` hook workarounds, "never spend
  the user's quota"). Waves, from the plan's file lists:
  - Wave 1: Tasks 1, 2, 8, 11 (all off `f064d5a`).
  - Wave 2: Task 3 (needs 1, 2), Task 9 (needs 8).
  - Wave 3: Task 4 (needs 3), Task 5 (needs 4's `runs.py`), Task 6 (needs 3).
  - Wave 4: Task 7 (needs 5), Task 10 (needs 3, 5, 9).
  - Then Tasks 12, 13 and 14, with an integration review of the merged fix rounds.

  Nothing was deleted at any point (standing user instruction).
- Result: at `4be22c1` (the merge of Task 12, `751d998` and `390c3dd`: Tasks 1 to 12
  and every fix round except Task 7's and Task 12's merged):
  2085 passed; web-ui 143 passed, `npm run build` ok, the M2b browser E2E ok, no artifact
  drift. At `db4afda` (Task 7 fixes merged): 2112 passed, 4 skipped, 9 deselected (live);
  `ruff check` clean.
  At `1ca51da` (Task 13 on top of `0ad8256`, which has the Task 12 fixes and Task 14):
  2119 passed, 4 skipped, 9 deselected (live); web-ui 147 passed; `npm run build` ok;
  `ruff check` clean. Final counts (2187 passed at `08d3db7`): see "Final review and fix wave".
- E2E artifact (Task 13): `switchboard/tests/e2e/artifacts/m3c_flow.e2e.json`.
  sha1 `bbafb4147b1db13b5c2414bfb3120f03a480536e` at Task 13 (after the final review's `move_kind` fix: `8d07cabfc71fd42e58ceb2c31b915ae427412609`), generated 3 times while the test was
  written (the last one final), then run 3 more times without
  `SWITCHBOARD_UPDATE_ARTIFACTS`: byte-identical. Times in it come from the injected
  clock only (2026-10-05 08:00Z on); temp paths are `<tmp>`, ids are aliases. Steps
  (Review Focus numbers in brackets):
  1. `account login` refuses the same Anthropic login under a second alias (exit 1,
     `duplicate login` + `fix:` with `--config`); a re-login fixes it [1].
  2. Startup with a hung `claude auth status`: the API answers while the startup check
     still runs; the hung account ends `probe error` (timed out after 3 s), still usable;
     Codex usage recorded (95% / 20% weekly) [3].
  3. A re-login into another account outside Switchboard: "Check now" flags `login
     changed` (not usable), one notice; `check --accept-login` with nothing pending
     exits 2 with a fix; on the drifted alias it exits 0 and the account is ready [1].
  4. Repos: four hostile slugs 422 and a hostile CLI slug exit 1 with nothing started;
     `POST /api/repos` 202, the same slug again 409, a simultaneous CLI add of it exits 1
     ("already registered"); add-status `added`; a CLI add of a second repo is loaded by
     the running daemon's tick (API repo list, picker `registered`, a task on it 201,
     orchestrator status); the orchestrator is told to ask about an unknown repo;
     `repos_file` comments kept, 2 backups, no leftover clone dirs [5].
  5. Codex: the 95%-used account is passed over while another is free (reason in
     `run.account_chosen`), picked when it is the only one (`over_limit`); a third task
     queues with "every codex account is cooling down or busy. Why: ..." (5a); a rate
     limit and "retry on another account" is a handoff (fresh thread, task restated,
     last summary quoted) (5b) [4].
  6. Claude: a weekly 429 gives a weekly cooldown and offers the other two accounts, no
     move before the answer (6a); the chosen target disabled before the answer is
     refused with its reason and a new question offers the remaining account (6b); the
     move to it copies the transcript and its side directory and resumes the same
     session while the open is held: a second answer is 409, a message sent meanwhile is
     held and delivered once after, one `run.account_switched`, the old files untouched
     (6c); no transcript in the old account restates the task (`run.session_not_copied`,
     handoff) (6d); on one account, "Feb 30" and a year-2100 epoch fall back to 1 hour,
     an already-past "7am" clamps to the 5-hour ceiling, a weekly limit extends to Oct 9,
     and a later 5-hour limit does not shorten it (6e) [4, 2]; with every Claude account
     cooling, API and orchestrator get the same waiting note with each reason (6f).
  7. On the health tick a garbage and a hung probe end `error`, neither disabled, and
     the queue starts the waiting task on the hung account when its cooldown ends; the
     other task waits with "busy 1/1" [3].
  8. Account health over the API and `account list`: cooling accounts show the
     `--clear-cooldown` override with `fix_warning` / `warning:`, every fix line carries
     `--config`; a worker's env blanks `GH_TOKEN` and `GH_CONFIG_DIR` and the sandbox
     denies the gh dir and `$HOME` while allowing the clone.
  9. Server mode (a second daemon, fake `lsattr`, platform Linux): `POST /api/repos`
     202, add-status `needs_root` with both `chattr +i` steps, a task on the repo 409
     with the same commands [5].
- Live tests: **none run** (see "Live results"). No user quota was spent.

## What shipped

Commits (`git log --oneline f064d5a..db4afda`). Review verdicts are the separate
reviewer's; "fix commits" are the fix agent's answers to that review.

| task | commits | scope | review verdict | fix commits |
| --- | --- | --- | --- | --- |
| 1 | `3014cee` | account state storage (migration 3), `core/account_state.py`, Core account API | ready with fixes (I1: a cooldown stored with a non-UTC offset compared as a string) | `5ea4943` (every account time stored as UTC, naive refused; one bad `usage_json` row tolerated), `c2ee9f2` (API test: "start now" with every account disabled is 201 + note) |
| 2 | `3d54c6d` (merged `6778ded`) | probes: `claude auth status --json`, Codex `account/read` + `account/rateLimits/read`, timeouts, fingerprint, `claude-worker --sb-fingerprint` | ready with fixes (I1: a server-mode timeout killed sudo and leaked the `sbworker` CLI, one per tick; I2: Codex `auth` too loose, a schema drift would disable the account) | `ec67bac` (wrapper refusals are fixed text), `50b26c1` (SIGTERM then SIGKILL of the process group; outer cap +2.5 s; Codex `auth` only on `account: null` + `requiresOpenaiAuth: true`; Claude `auth` only on exit 1 + a "Not logged in" line; `TMPDIR` dropped from the probe env; shielded reap on cancel) (merged `4bbfabe`) |
| 11 | `ea423b0` (merged `c5b1b0f`) | laptop home read confinement, `doctor --canary` | reviewed with 8 | see 8 |
| 8 | `f82a937` (merged `37cb937`, conflicts with 11 additive) | GitHub for the daemon only: env scrub, `denyRead`, credential helper, doctor | ready with fixes (8 + 11 + merge): a repo or `worktree_root` under `~/.config` re-opened the gh token; credential list incomplete (`~/.claude`, `~/.codex`, Keychains, git-credentials); the default allow `.config/git` re-opened a credentials file; an allow inside an account dir re-opened it; doctor crashed on a bad allow; the Keychain is not a file read | `52dd975` (credentials always denied; repos and `worktree_root` checked; `check_read_allow`; `CREDENTIAL_PATHS` extended, uv credentials included; overlap with `sandbox_deny_read` refused; doctor FAILs instead of crashing; `claude keychain` existence check under `--canary`; resolved forms in `sandbox_deny_read`), `e3c2017` (scrubbed names stripped from git's env; askpass blanked, `core.askPass=`; bounded git kills its process group) (merged `5508b05`) |
| 3 | `9e65a0d` | health monitor: startup and tick probes, duplicate and drift, notices | ready with fixes (I1: an `ok` probe without a fingerprint cleared duplicate/drift; I2: the Codex fingerprint switched source when `rateLimits` failed, a false drift on a network flake) | `4d0cb52` (flags kept without a fingerprint; Codex fingerprint = `account/read` email only; one-time silent re-baseline from the old derivation; `error` never overwrites `auth`; non-logout reasons kept) |
| 9 | `517bcca` (merged `c5ebea4`) | `repo add` / `repo list`, text-preserving `repos.yaml` append, live reload | ready with fixes (I1: renaming or removing an alias in use stalled the pump; I2: the reload skipped confinement checks; I3: the documented server layout (root-owned `/etc`) made `repo add` impossible; I4: a new repo was live before root's `chattr +i`) | `924a672` (additive reload for in-use aliases, unknown repo parked, vanished-repo task closes; reload runs `home_confinement` and a new-path hook; `Settings.repos_file` + doctor `repos file`; `core/repo_guard.py`; CRLF/BOM/`repos: ~`; harden before rename; Ctrl-C exit 130; alias and `codex-trust` hints) (merged `d9415b7`) |
| 4 | `1b9adbb` | cooldowns from provider reset times, weekly vs 5-hour vs other, extend-only | ready with fixes (I1: a session limit could lock for 24 h or 8 days; I2: probe windows ranked by raw reset time, a past one gave the 7-day fallback; I3: a text-only auth decision disabled without a probe and never recovered) | `590bc81` (per-kind ceiling, session 5 h; just-past clock time = +1 min; past windows dropped, ranked by resolved end; always probe, text only when the probe fails; nearest kind for mixed text; more formats; escalation; `failed()` guarded by the run's latest status event) (merged `9c1b154`) |
| 6 | `dd6441f` (merged `6379a3c`) | `account login/list/check/disable/enable`, fix lines; `codex-worker` login argv | ready with fixes (server Codex login needs device auth; `--config` default; `enable` too broad; `claude-worker` did not bound `CLAUDE_CONFIG_DIR` on every call) | `60f8301` (wrappers: only `login --device-auth`; account-root check on every `claude-worker` call), `02a3e93` (`--config` default; fix lines carry `--config`; `operator_enable` in one transaction, refuses auth/duplicate/drift, `--clear-cooldown`; `accept_drift` one transaction; `shlex.quote`; `check` exits 0 for cooling + ok; exit codes in `--help`) (merged by a merge agent, `e9df513`) |
| 5 | `5904d72` (merged `5d28cad`) | `capacity.select_account`, `Selection`, refusal reasons, `run.account_chosen`, `task.no_capacity` | ready with fixes (I1: the wait dedupe scanned every run event, 782 ms per tick at 1M events) | `2243388` (bounded indexed query, 3 ms at 1M events; "Why: ..." in the waiting note, capped 400; bad `used_percent` dropped; usage more than 5 min in the future is stale; `_until` always dated) (merged `ef1b910`) |
| 7 | `61476d1` | "retry on another account": Claude session copy (`claude-worker --sb-session-copy`), Codex handoff, `Core.switch_run_account` CAS | ready with fixes (I1, reproduced: a message sent during the copy opened the old session after the check, leaving two live sessions, one untracked) | `9c353ae` (copy through directory fds and `O_NOFOLLOW`, `O_EXCL` random temp, 512 MB cap, own timeout `session_copy_timeout_seconds`, append on move back, quoted handoff summary), `d500aed` (messages held during a move; target re-checked inside the switch transaction; a refused move offers retry again; restart mid-move records a refusal and asks again) (merged `db4afda`) |
| 10 | `821141a` (merged `c9e4a01`) | account health API (`AccountOut`, `POST /api/accounts/{alias}/check`), GitHub repo picker, `POST /api/repos` (202 + status), orchestrator status carries the live repo list | ready with fixes (I1: dashboard fix lines lacked `--config`; I2: the cooling override lost its warning; I3: API adds dropped the root steps) | `f87f1f5` (`config_hint`; `fix_warning`; `root_steps` + state `needs_root`; `repo.add_refused`; same slug under a second alias 409; picker stale-while-revalidate + 60 s failure cache; Check now 30 s minimum interval; shutdown cancels checks and picker; stuck "cloning" detected by a flock probe; `check_new_repo_paths` wired to `check_read_allow`) |
| integration | `3b8037c`, `3b1d813`, `3ca2b30`, `0424406` (merged `5d60374`) | integration review of the merged fix rounds | sound with fixes (I1, a real merge break: Task 3's fix called `limit_from_probe(r)` after Task 4's fix changed it to `(r, now)`: a TypeError on every tick for a flagged `ok(None)` account, cooldown never applied, tests green; I2: contradictory re-enable rules, a revoked-token loop) | in the same row: clock passed; ruling 6 (below); per-alias in-flight probes, `result_for` joins; doctor `claude homes` on every server, `codex-worker` pinned text, deploy README section 5 paragraph |
| 12 | `751d998`, `390c3dd` (merged `4be22c1`) | dashboard: Settings health + Check now, Add repo, "Retry on another account", feed lines for the new run events, Telegram label | ready with fixes (phone table lost its ARIA roles; identical "Check now" labels) | `13d3969` (Telegram puts "Retry on another account" on its own keyboard row), `70fb9fd` (explicit table/row/cell roles, the header row visually hidden on a phone; "Check <alias> now" names; a running check polled with backoff, capped at 30 s, given up after 2 minutes; pending state and errors per account; `aria-controls` on the retry disclosure) (merged `44206e9`) |
| 13 | `1ca51da` | M3c E2E flow and artifact (`tests/e2e/test_m3c_flow.py`, `m3c_flow.e2e.json`): steps 1 to 9 above | no production bug found (two observations for the final review, below) | |
| 14 | this branch (`m3c-task14`) | READMEs, deploy README, config example, roadmap "As built (M3c)", plans index, this record, `tests/test_docs_m3c.py` | final review (below) | |

Existing tests changed deliberately (each by a ruling or a reviewed behaviour change):

- Task 11: `test_worker_sandbox_denies_reading_every_account_config_dir` (laptop config
  now carries home entries); the laptop "codex read isolation" FAIL text.
- Task 8: the `test_env` scrub list (plus a prefix test), the orchestrator brain env, the
  doctor check names.
- Security fixes: the doctor Codex gh test (merged into `codex read isolation`), a
  `github` argv slice, the worktrees bounded-run test, `test_cli`'s `write_config`
  account dir.
- Task 3 fixes: two Codex fingerprint expectations (email from `account/read` only).
- Task 5: the `m1_flow` and `m3a_flow` artifacts gained `run.account_chosen` lines.
- Task 6: two `test_deploy` assertions (the `codex-worker` login argv); the merge agent
  adapted more for the `claude-worker` reordering and added
  `test_claude_worker_helpers_share_one_root_and_one_check`.
- Task 7: `tests/test_cooldowns.py` (the failure question now also offers
  `retry_other_account`). Task 7 fixes: the server-mode copy test expects
  `session_copy_timeout_seconds`; `test_a_session_reopened_while_copying_is_not_switched`
  became `test_a_message_sent_while_copying_waits_for_the_new_account`.
- Integration fixes: a monitor test renamed `..._stays_off` (ruling 6); `0424406` gave
  `test_doctor.py`'s `host` and `codex_homes` fixtures server-shaped Claude account dirs
  (directly under `/srv/switchboard/accounts`, owned by the worker, 0700, and the
  `root:root 0711` parent), since doctor now checks them on every server.
- Task 10 fixes: `test_api_github.py` (`root_steps` key, 422 detail shape, background
  refresh).
- Task 12: the `m2b_flow` artifact (settings block, `overflow_px.settings`, "account
  claude-a chosen", stale since Task 5); `Settings.test.tsx`'s "no buttons" assertion
  (`queryByRole("button")` null) became an exact list ("Add repo" and one "Check now"
  per account), since M3c adds those actions.
- Task 12 fixes (merged `44206e9`): `13d3969`, `test_render`'s readable-label test
  expects the two-row keyboard; `70fb9fd`, `Settings.test.tsx` finds Check now by its
  per-account name ("Check claude-a now"), `web-ui/e2e/m2b.spec.ts` matches the
  claude-a cell exactly (`exact: true`: the Health cell's name now contains "Check
  claude-a now") and records the table roles at phone width, so `m2b_flow.e2e.json`
  gained `settings.account_roles`.

## Rulings during execution

1. **Parallel waves from the start** (user preference), with a shared briefing because
   the plan predates M3b. Reviews ran read-only in scratch worktrees.
2. **Disabled accounts** (Task 1): the `disabled` flag is honoured by `pick_account` and
   `has_usable_account` at once; all accounts disabled is still capacity (queue + note,
   the M3b rule), not a refusal.
3. **Usage is a preference** (Task 5, against the plan): when every free account is at
   or above `usage_skip_percent`, the least used one still runs.
4. **Server Codex login** (Task 6 review): `codex login --device-auth` (verified to exist
   in codex-cli 0.159.3's help), pinned in `codex-worker` as the only login argv; bare
   `login` and `login status` dropped (the controller accepted the narrowing). `--config`
   defaults to `$SWITCHBOARD_CONFIG`, else `/etc/switchboard`, and every fix line carries
   `--config`. `enable` clears only `disable` and a run's switch-off, refuses for needs
   login, duplicate or drift, and touches a cooldown only with `--clear-cooldown`.
   `claude-worker` bounds `CLAUDE_CONFIG_DIR` under the accounts root on every call (a
   pre-existing gap).
5. **Repo list on a server** (Task 9 review): `Settings.repos_file` (daemon-owned, e.g.
   `/var/lib/switchboard/repos.yaml`), so `/etc/switchboard` stays root-owned; the reload
   is additive for aliases in use; no task starts on a Linux server repo until root's
   `chattr +i` (RepoGuard, cached `lsattr`).
6. **One re-enable rule** (integration review I2): the monitor re-enables only a
   logout a probe confirmed (reason `LOGGED_OUT`). A login failure judged from a run's
   text alone (the probe failed or hung) is a run switch-off with an empty reason and
   needs the operator, because a local status check still says "logged in" on a revoked
   token.
7. **Codex fingerprint** (Task 3 review I2): the `account/read` email only, from one
   stable source. Trade-off accepted: two ChatGPT workspaces on one email are not drift.
   A one-time silent re-baseline from the old derivation (`legacy_fingerprint`) was
   accepted.
8. **Wait dedupe** (Task 5 review): the `task.no_capacity` dedupe is bounded by the last
   such event's id (3 ms vs 657 ms at 1M events); accepted.
9. **Retry on another account** (Task 7 review): messages sent during a move are held and
   delivered after it (not refused); a refused move offers retry again; a restart
   mid-move asks again rather than resuming on the old account.
10. **Dashboard retry** (Task 12): "Retry on another account" is a disclosure button
    that opens one button per offered account (the plan had direct per-account buttons).
    Telegram renders actions generically and sends no account, meaning "best other
    account". Recorded as a decision (below, 22).
11. **Laptop Codex reads of the gh dir** (Task 8): accepted risk, reported once inside
    `codex read isolation` (not a separate FAIL).

## Final review and fix wave

Two read-only reviewers over `f064d5a..6da8303`, in parallel: security/runtimes and
product/API/UI/docs. Both: **ready with fixes**, no Critical. The product reviewer
migrated a real M3b database built with the `f064d5a` code (user_version 2 -> 3, every
row kept, a running task resumed, a queued task started).

Important findings and rulings:

- Security I1: an `auth` probe followed by an `ok` probe without a fingerprint dropped a
  `duplicate`/`drift` flag and re-enabled the account. Ruling: a probe with no
  fingerprint never records `ok` over `auth` and never re-enables an account that has a
  baseline or a pending flag ("login not verified"); `account login` follows the same
  rule (`26031f5`).
- Security I2: `account check --accept-login` accepted a login another alias already
  held. Ruling: refuse (`LoginHeld`, nothing written, `fix:` line) (`787bd3a`).
- Security I3: laptop confinement checks were case-sensitive while APFS and the macOS
  sandbox are not (`home_read_allow: [~/.SSH]` re-opened `~/.ssh`, proven with
  `sandbox-exec`). Ruling: case-folded comparisons on case-insensitive volumes in every
  check (`4234b13`).
- Both reviewers: a second refused "retry on another account" lost the other accounts and
  recorded reason "crash". Ruling: the refusal question carries `move_kind`, used for the
  offer, the switch reason, the resume text and `_interrupted_move` (`59e9521`). The M3c
  E2E artifact changed in exactly those two words: new sha1
  `8d07cabfc71fd42e58ceb2c31b915ae427412609` (byte-identical over two more regenerations).
- Product I2: deploy step 7 installed the example repo list with a placeholder `app`
  repo. `config.example/repos.yaml` is now `repos: []` (`14c9726`).
- Product I3: this record was stale on the Task 12 fixes and some deliberate test
  changes (`98f60c3`).

Security minors fixed: npm/mise/asdf `npmrc` denied by glob inside default allows and a
doctor warning for a token in a git URL (`3cf7d37`); `RepoConfig.path` must be absolute
(`1082781`); `claude-worker -v|--version` only with one argument (`d0a2398`); the gh
login fix line has no `sudo` on a laptop and `--canary` checks for a `gh:github.com`
Keychain item (`854eac7`). Product minors: see the subsection below.

Added at the operator's request during the final wave (2026-10-04): `switchboard github
login|status|logout`, `GET /api/github` and a GitHub row on the dashboard Settings page
(branch `m3c-github-login`: `f59b22c`, `956c856`, `4887fde`; E2E
`tests/e2e/test_m3c_github_login_flow.py` with artifact `m3c_github_login.e2e.json`).
The daemon's login lives in its own dir (server `/srv/switchboard/gh`, laptop
`<state dir>/gh`, never `~/.config/gh`), is created 0700 for the daemon user, and is
never typed into the browser; doctor's and `repo add`'s fix lines point to the command.

Tests changed deliberately in the final wave: two `claude-worker` version-line
assertions in `test_deploy.py` (`d0a2398`); `test_doctor.py`
`test_expired_login_fails_with_the_login_command` (`f59b22c`) and
`test_laptop_gh_login_fix_has_no_sudo` (adapted at the merge `08d3db7` to the new
command; it still pins no `sudo` on a laptop and `sudo` on a server); the product
subsection lists its own.

Merges: `m3c-final-product` (clean) and `m3c-github-login` (one `doctor.py` conflict:
the fix line now comes from `github_setup.login_fix`) into `switchboard-m3c`.

Final counts at `08d3db7`: 2187 passed, 4 skipped, 9 deselected (live); web-ui 153
passed; `npm run build` ok; browser E2E ok; `tests/e2e` 6 passed with no artifact drift;
`ruff check` clean.

### Final review: product fixes

Branch `m3c-final-product` off `6da8303`, in parallel with the security fix agent on
`switchboard-m3c` (which owns `health_monitor.py`, `account_state.py`, `home_confine.py`,
the `runs.py` move kind, `deploy/claude-worker`, doctor's gh checks and the
`m3c_flow` artifact). Tests first: `tests/test_m3c_final_product.py` (17) and more
`tests/test_docs_m3c.py` guards.

- `14c9726` (code):
  - API `GET /api/accounts` lists configured accounts only, like `account list` (a
    removed alias's fix line would refuse it). `health_detail` drops the monitor's
    `; fix: ...` part (cut at 300 characters it could split a long `--config`); `fix`
    carries the whole command. The `m3c_flow` E2E already stripped the same part, so
    its artifact is unchanged.
  - A missing default `<config dir>/repos.yaml` is an empty repo list, logged once (the
    reload stays quiet until the file appears); an explicit missing `repos_file` is
    unchanged. A file that cannot be read for another reason still fails.
  - `add_repo` checks the slug against `registered_slugs` under the registry lock, so
    `switchboard repo add` refuses the same repo under another alias (exit 1) and of a
    CLI and an API add racing under two aliases only the first registers it (the other
    is a 409 / `repo.add_refused`).
  - `waiting_note(core, provider, *, skip_percent, config_hint)`: with every account
    switched off it lists each one's `account_status` label, one runnable fix
    (`switchboard account enable <alias> --config ...` for a disabled account, else the
    first account's own fix) and `switchboard account list --config ...`; the prefixes
    and "Why: ..." stay. The API and the orchestrator pass `usage_skip_percent` and the
    same `--config` (`capacity.config_hint_of`), so their notes are identical.
    `Core.switch_run_account` takes `skip_percent` (one line in `runs.py` passes it; the
    refusal text is the only effect, the target is selected alone).
  - Account commands: a database that cannot be opened prints one line and exits 2 (the
    catch is in `cli.py`; each `--help` lists it). `doctor --canary` in server mode
    prints a note. `serve`, `task` and `task add` have help text.
  - doctor `repos file`: the file (and, with `repos_file`, its directory) must be owned
    by the daemon user (`--daemon-user`; doctor's own user on a laptop) or root (root
    accepted in the docs commit below: a root-owned list is safe, `repo add` refuses
    it and says why; a worker-owned one is not). The
    `codex home reads` check is marked UNUSED (run_checks drops it), not deleted.
  - `config.py`'s `TODO(Task 14)` comment points at the deploy README.
- This record's commit (docs): `config.example/repos.yaml` installs `repos: []` with
  the old entry kept as a comment (deploy step 7 copied a live placeholder `app` repo);
  the deploy README no longer says a `fix:` line "runs as written" (a bare
  `switchboard` is not on root's `PATH` and must run as the daemon user); doctor's
  `github env` is documented as reading its own environment and `--env-file`, not the
  unit (`systemctl show switchboard -p Environment`); the `repos file` owner rule, the
  exit 2 for an unopenable database and `--canary` in server mode are documented; Codex
  dirs are `/srv/switchboard/accounts/<codex alias>` everywhere.
- Tests changed deliberately: `test_deploy.py`'s Codex isolation test pins
  `/srv/switchboard/accounts/<codex alias>` instead of `.../codex-<alias>` (one name
  for Codex dirs). `test_docs_m3c.py` gained guards, among them that every doctor check
  name the docs give is produced by a real `run_checks` (server with Codex and GitHub,
  laptop with `--canary` on macOS), using `test_doctor.py`'s fixtures.
- Counts on `m3c-final-product`: after `14c9726` 2136 passed, after the docs commit
  2143 passed, 4 skipped, 9 deselected (live); `ruff check` clean; every E2E artifact
  unchanged. web-ui untouched.

## Decisions as built

The plan's decisions ("Decisions made in this plan", numbered in order), then decisions
taken during execution.

1. **Repos stay in `repos.yaml`**: as planned (text-preserving append with backups,
   re-read on the tick), plus `Settings.repos_file` for where it lives (ruling 5). The
   reload is additive: an alias an open task uses is never dropped or changed until a
   restart; a candidate list that fails `home_confinement` or `check_read_allow` is not
   taken.
2. **Claude usage is not read**: as planned. Claude cooldowns come from 429 text (and a
   probe that only decides `auth` vs limit); usage-aware skipping works for Codex only.
3. **Fingerprints**: first 16 hex characters of sha256 of Claude's
   `oauthAccount.accountUuid` or **Codex's `account/read` email** (plan: `accountId`,
   fallback email; changed by ruling 7). `set_fingerprint` rejects anything but hex
   16-64.
4. **Server helpers in the wrappers**: `claude-worker --sb-fingerprint` and
   `--sb-session-copy` as planned (stricter: `realpath`, a direct child of the accounts
   root, owned by `sbworker`, `TO` must equal the `CLAUDE_CONFIG_DIR` passed,
   `/usr/bin/python3 -I`); `codex-worker` gained only `login --device-auth`, not
   `login` / `login status` (ruling 4).
5. **Codex retry is a handoff**: as planned; always a fresh thread (codex-cli 0.159.3
   `ThreadResumeParams` has only `threadId`). The handoff quotes the last summary as
   unverified agent output.
6. **Probe policy**: only a definite "not logged in" makes an account unusable; `error`
   is recorded, never disabling; `duplicate` and `drift` are excluded until `account check
   --accept-login` or a re-login. The re-enable rule is narrower than planned (ruling 6):
   only a probe-confirmed logout comes back by itself.
7. **Probing is off when `build()` gets injected runtimes and no prober**: as planned.
8. **gh needs an explicit `gh_config_dir`**: as planned; plus `GIT_ASKPASS` /
   `SSH_ASKPASS` blanked and `core.askPass=`, `GIT_CONFIG_NOSYSTEM=1`, and the daemon's
   own `GH_*` / `GITHUB_*` dropped from every authed git call.
9. **Home confinement uses `denyRead: [$HOME]` + `allowRead`**: as planned; credential
   locations are explicit denies (so they stay denied inside any allow), and any allow
   that is `$HOME` or above, or overlaps a credential location, an account dir or the gh
   dir, is refused at startup.
10. **The canary is opt-in** (`doctor --canary`, `~/.switchboard-doctor/` reused, never
    deleted): as planned, plus the macOS `claude keychain` existence check.
11. **The failure question's actions are additive**: `retry_other_account` plus
    `other_accounts` and `limit`; Telegram sends no account (best other).
12. **Check now is the only account action in the dashboard**: as planned (enable,
    disable and login stay CLI-only); Check now has a 30-second minimum interval.

Taken during execution:

13. **Health monitor** has its own loop (`HEALTH_TICK_SECONDS = 10` asks whether a check
    is due); startup never waits; each result is recorded as it arrives (a duplicate is
    decided by finish order); only configured accounts count for duplicates; a drift
    back to the original login clears it; `on_recovered` pumps the queue. Notices go
    through `send_to_user` (orchestrator messages on the web).
14. **Cooldown rules**: local time via `TZ`, then `/etc/localtime`, stored as UTC; clamp
    one minute to the kind's ceiling (session 5 h, others 8 days); absurd (beyond 31
    days), past or unknown-zone times fall back by kind (7 d / 1 h / 30 min); a year-2100
    epoch falls back rather than clamping; a month-day up to 31 days past is stale; a
    wall-clock reset within 5 minutes past is now + 1 minute; extend-only; doubling for a
    repeated limit with no reset time (within an hour of the last one ending); an
    exhausted window found by a health probe becomes a cooldown too.
15. **Auth vs limit**: with a monitor, a run's rate limit is always probed; the text
    decides only when the probe fails, and an HTTP 429 is never `auth` by its text.
16. **Selection records**: `run.account_chosen` on every start, a deduplicated
    `task.no_capacity` per task (only the head task of a runtime's queue gets one), and a
    waiting note ending in "Why: <alias>: <reason>; ..." (capped 400 characters).
17. **Session copy**: one copy program in both modes (byte-identical in
    `core/session_move.py` and `deploy/claude-worker`), never overwrites or deletes,
    writes the transcript last, appends to an exact byte-prefix (move back), refuses
    a different copy (kept; the run restarts with the task restated), 512 MB cap,
    `session_copy_timeout_seconds` (default 120).
18. **Account API**: `AccountOut.usable` means switched on (not disabled, logged out or
    flagged), with a status label, a fix line (with `--config`) and `fix_warning` for a
    cooldown override; `POST /api/accounts/{alias}/check` joins the monitor's probe,
    waits up to 20 s, then answers `checking: true`.
19. **Repo add API**: `POST /api/repos` answers 202 with a status to poll; single-flight
    per alias and slug; events `repo.add_requested`, `repo.added` (with `root_steps`),
    `repo.add_failed`, `repo.add_refused`; the picker tolerates org failures, is cached
    stale-while-revalidate with a 60 s failure cache.
20. **RepoGuard**: server mode on Linux only; refuses a start before any claim when
    `.git/config` or `.git/hooks` lacks the immutable flag (409 / parked), cached 30 s.
21. **Orchestrator**: status and wake messages carry the live repo list (it no longer
    sees only the repos known at session start); it never registers a repo.
22. **Dashboard retry** as a disclosure button (ruling 10); under 600 px the accounts
    table becomes stacked cards (with explicit table roles since `70fb9fd`).

## Deviations from the plan

- Branch `switchboard-m3c` off `main` `f064d5a`; tasks on their own branches, merged by
  the controller (Method).
- Task 1: the plan's `kind` keyword was a bug (`event`); the event key is
  `cooldown_kind`; Task 1 already made the M1 `set_cooldown` clear the typed kind, and
  Task 4 moved `runs.py` onto the extend-only path.
- Task 2: `window_kind` classifies by length (weekly 9000-12000 minutes, session
  1-360); the plan's code made a 30-day window weekly. One overall probe deadline; Codex
  `account: null` with `requiresOpenaiAuth: false` is ok; the probe refuses server
  requests from the app-server. An `ImportError` fallback for Task 1's types stays in
  `account_health.py`, marked UNUSED.
- Task 3: duplicate and drift are excluded through `capacity.FLAGGED_HEALTH`; a failed
  probe keeps the flags; `HealthMonitor.result_for` (Task 4 fixes) lets a run's probe
  join one in flight instead of queueing behind a full check.
- Task 4: auth vs limit is decided by a probe (`check(pump=False)` with an outer cap +5 s,
  a deadlock fix); more reset formats than planned (on, weekdays, nine zone
  abbreviations, millisecond epochs).
- Task 5: ruling 3 (usage is a preference); refusal reasons also go into the waiting
  note; only the head task of a runtime's queue gets `task.no_capacity`.
- Task 6: the login re-enables a run-disabled account but never clears `disabled` or a
  cooldown; `os.stat` tells "missing" from "not allowed to look"; Codex login drops
  `TMPDIR`; `account check` prints only the label when a fix line follows (it no longer
  shows which alias a duplicate matches: open item).
- Task 7: a missing session file restates the task (plan: refuse); a different copy in
  the target is kept and the task restated; Codex always starts a fresh thread; strict
  UUID session ids; new event `run.session_not_copied`.
- Task 8: `github.py` has its own `run_cmd` (a duplicate of Task 2's); `GitHubAuth.env`
  sets `GIT_CONFIG_NOSYSTEM`; doctor runs gh with `env -u` for every token name;
  `run_git_authed` and `git_argv` added for M4.
- Task 9: clones go to a staging name and are renamed after the branch check; failures
  move to `<alias>.failed-*`; the whole add holds a `flock` in the state dir; the
  hardening is the deploy step 6 recipe as the daemon user (a `chgrp` failure is an
  error) and prints the two `chattr` lines for root; a remote-only default branch becomes
  a local `--no-track` branch; `repos.yaml.bak-<stamp>` backups.
- Task 10: `preflight(config, alias, default_branch)` reuses Task 9's `_preflight`;
  `registered_slugs` moved to `repo_registry`.
- Task 11: `~/Library/Caches`, `~/.bun` and `~/.npmrc` are not re-allowed (the operator
  adds what a project needs through `home_read_allow`; `~/.npmrc` is a credential
  location); `~/.cargo` as an operator allow is refused (it holds credentials).
- Task 12: the retry control (ruling 10); readable feed lines for `run.account_chosen`,
  `run.account_switched`, `run.account_switch_refused`, `run.session_not_copied`; the
  Telegram label applies to `retry_other_account` only.
- Task 14 (this task): the docs guards live in `tests/test_docs_m3c.py` (the M3b style)
  rather than appended to `tests/test_deploy.py`, and pin more names (`repos_file`,
  `session_copy_timeout_seconds`, the device-auth login, the doctor checks). The deploy
  README keeps a by-hand Codex login (with `--device-auth`) as a fallback, so the
  existing `test_readme_installs_and_verifies_the_codex_worker` holds unchanged. The
  server layout changed: `/etc/switchboard` holds `switchboard.yaml` and
  `accounts.yaml` (root:switchboard 0640, the directory 0750), the repo list is
  `/var/lib/switchboard/repos.yaml` (switchboard:switchboard 0600, in the 0700 state
  dir, with its backups and `repo-add.lock`), and the gh login is
  `/srv/switchboard/gh` (switchboard:switchboard 0700).

- Task 13: the flow follows the code, not the plan's sketch. Three Claude accounts and two
  Codex accounts (a refused target still leaves one to offer); the worker runtime is
  `FakeRuntime` (a `HeldRuntime` subclass can hold a session open, so a second answer and
  a message arrive during a move deterministically); the clock is injected as `Core`'s
  default clock, so the daemon and every CLI command share it; the queue and health loops
  tick every 0.1 s (`TICK_SECONDS`, `HEALTH_TICK_SECONDS` patched) and the health check
  still runs only when the injected clock passes the interval. The repo list is a
  `repos_file` in the state dir (the server layout) with comments. Doctor and the
  laptop canary are not in the flow (covered by their own tests); the server-mode part
  stands Linux in through `repo_guard.PLATFORM` and points `doctor.LSATTR` at a fake.
  The probe timeout is 3 s, so the flow takes about 9 s.

## Live results

**None run.** No provider quota was spent (standing rule). Every item below is
unverified until run on the operator's machine or the host; record the real output here,
and record a mismatch as an open item rather than adjusting a fake.

- (a) `claude auth status --json` on a logged-in config dir, compared with the parser
  (the code depends on `loggedIn` and the exit code / "Not logged in" line for `auth`).
- (b) Whether `claude auth status` rewrites any file in the config dir (the probe is
  meant to be read-only).
- (c) `switchboard doctor --canary` and
  `SWITCHBOARD_LIVE_CONFIG=<laptop config dir> uv run pytest -m live tests/live/test_home_confinement_live.py`
  on the installed Claude Code (2.1.287): whether `allowRead` re-opens a subtree inside a
  denied `$HOME` and whether a deny nested inside an allow wins (read from the CLI's
  macOS sandbox code by the Task 8/11 reviewer, not observed). The macOS
  `claude keychain` check is fake-tested only.
- (d) `gh auth status` and `gh repo list` against the real account; a real
  `switchboard repo add` (clone through the credential helper, hardening, `chattr` on a
  Linux host, the dashboard picker).
- (e) A real "retry on another account" of a rate-limited run, with the resumed Claude
  session continuing on the other account (the copied transcript loads under
  `--resume`), and a Codex handoff.
- (f) The Codex `account/read` and `account/rateLimits/read` replies from a real
  app-server compared with the fake's shapes (the fingerprint email, `rateLimitReachedType`,
  the window lengths behind `window_kind`).
- Claude 429 wording (the parser's formats come from Harness notes and docs).
- `codex login --device-auth` through `codex-worker` on the host, and whether a ChatGPT
  account must first allow device-code login.
- `claude auth login` through `worker-cli` / `claude-worker` on the host.

## Open items and unverified

- Everything under "Live results".
- `account check` no longer shows which alias a duplicate matches (stored in the health
  detail only): consider showing it. (The dashboard shows it since the final review:
  the API's `health_detail` keeps "same login as <alias>".)
- The health detail is cut at 300 characters, which may truncate a long `--config` fix
  line. Task 13 saw it: with a pytest temp path the drift detail's second command lost
  its `--config` (the API `fix` field is whole; the E2E records the detail only up to
  its fix line, so the artifact does not depend on the path length). Since the final
  review the API drops the detail's `fix:` part, so nothing shows a cut command; the
  stored detail is still cut.
- Task 13 observation: a move answered on the question a refused move raised records
  `reason: "crash"` on `run.account_switched` and tells the resumed agent it "stopped
  with crash", although the failure that started it was a rate limit (`_refused_kind`
  is used for the offered accounts only). Wording, not a wrong move; for the final
  review.
- `runs.task_id` has no index (the bounded wait-dedupe subquery scans `runs`): consider
  one in a later migration.
- A dashboard Add repo interrupted by a hard kill: the status is recovered from the
  `flock` probe, but the `<alias>.cloning-*` directory stays (it never blocks a retry).
- `shellcheck` and `visudo` were not run on the Mac: run `visudo -cf deploy/sudoers` on
  the host after reinstalling the wrappers.
- Done in the final review: `config.py`'s `TODO(Task 14, docs)` comment now points at
  `deploy/README.md` ("Layout", step 7).
- Done (`70fb9fd`, merged `44206e9`): the Task 12 review items (phone accounts cards
  lose table ARIA roles; identical "Check now" labels; polling cap and backoff;
  per-alias check state; `aria-controls`).
- From M3b, still open: `create_task(start=True)` refused after creation leaves a draft
  with no task id in the error; Codex read-only runs cannot use tools that need a
  writable temp dir; `ruff format --check` not clean for pre-existing files.

## Open items for M4

- Push and PR creation reuse the daemon-only GitHub path (`run_git_authed`, the scoped
  credential helper); worker `git push` stays blocked.
- Run the live checks above once and fold the results into the probes and parsers.
- Per-account OS users within one runtime (today one `sbworker` for every Claude
  account; `denyRead` and the permission policy are the boundary).
- Show the matched alias for a duplicate login; consider an index on `runs.task_id`.
- Claude usage stays unknown to selection unless a usage source Switchboard may read
  appears.
