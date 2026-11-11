# 077 PR Reviewer Bot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Port the Harness Slack PR reviewer into Switchboard (`switchboard/pr_review/`), with login failover over Switchboard's accounts, and retire the Harness job after a shadow replay.

**Architecture:**
- The engine (pipeline, closure, render, guard, sessions, workspace) is ported from Harness `65d0cf22a`. It stays **synchronous**, as in Harness, and each review runs in one worker thread (`asyncio.to_thread`).
- The edges are new or rewritten for Switchboard: logins over its accounts and cooldowns, a Slack channel, SQLite tables, an asyncio service inside the daemon, a restart drain through `restart.in_flight`, the CLI and a dashboard page.
- Everything is off unless `<config>/pr-review.yaml` exists and says `enabled: true`.

**Tech Stack:**
- Python 3.13, FastAPI, sqlite3, pydantic, `slack_sdk` (the Socket Mode client and Web API, pinned exact);
- the `gh`, `claude` and `codex` CLIs;
- React + TanStack Query for the page;
- pytest with fakes at the process boundaries.

**Spec:** `docs/superpowers/specs/2026-11-11-077-pr-reviewer-bot-design.md` (D1–D10 are cited by number below).

**Source of the port:** `~/Repos/jo-solutions/harness` at commit `65d0cf22a`. "Port X" means: copy `src/harness/pr_review/X.py` into `src/switchboard/pr_review/X.py`, change the imports to `switchboard.pr_review.*`, replace each Harness-only dependency as listed in that task, and change nothing else. Behaviour changes are listed explicitly. Port the matching Harness tests the same way. They must pass unchanged, apart from imports and fixtures.

## Global Constraints

- **Off by default.** No `pr-review.yaml`, or `enabled: false`: no Slack connection, no worker, no tables read on the request path. The daemon starts normally.
- **Marker (D8):**
  - Write `<!-- switchboard-pr-review sha=<head> release=<id> -->`, and `<!-- switchboard-pr-review finding=Fn -->` on inline comments.
  - Read both `switchboard-pr-review` and `harness-pr-review` markers as the agent's own.
- **Login order (D3):** the role's provider first, then the other provider when `accounts.fallback: any`. Within a provider, `accounts.yaml` order. Skip an account that is cooling down, disabled, logged out or unhealthy. Review calls never count against `max_runs`.
- **Unknown reset:** a usage limit with no reset time holds the account for **1 hour**, through `cooldowns.apply_limit`.
- **Claude review token (D4):** Keychain service `switchboard-review-token`, account `<alias>`. A Claude account without one is skipped, and `doctor` warns.
- **Slack secrets (D5):** Keychain `hermes-orchestrator-slack/app` and `hermes-orchestrator-slack/bot` by default, or `{env: NAME}`. No secret appears in config, argv or logs.
- **Workspaces:** under `<state dir>/pr-review/`, never under `~/switchboard-worktrees`.
- **Defaults:** `limits.review_concurrency` 3. `pr_review.drain_minutes` 20 (it feeds `restart.in_flight`, bounded by `self_update.max_wait_minutes`). Post retries at once, then after 1, 5 and 10 minutes, and the last one moves inline findings into the body.
- **Migration:** the next free version after main's newest (48 at `d0b0e73c`). Renumber if another migration lands first.
- **Tests:** the task's own tests plus the touched tier, through `sb-test`. No full suite, and CI stays off.

## Review Focus

1. **A Slack event delivered twice** (a Socket Mode retry, or catch-up overlapping live delivery) must create one request. That's the unique key (channel, ts, repo, pr). Test in Task 9.
2. **A builder hitting codex-a's limit while a review is mid-call.** The review's next call skips codex-a. When every account is held, the thread reads "review unavailable until <earliest reset>". Test in Task 6.
3. **A lost GitHub response, followed by a restart.** On replay, the outbox finds this run's marker and never posts twice. Test in Task 9.
4. **A force-push during a review.** The post anchors to the reviewed SHA (`commit_id`), not the new head, and the body says which head it reviewed. Test in Task 3.
5. **A malformed `pr-review.yaml`, or a missing Slack token, with `enabled: true`.** The reviewer fails closed with one Home notice, the daemon still starts, and `doctor` names the cause. Test in Task 1.

---

## Wave plan

| Wave | Tasks (parallel within a wave) |
|---|---|
| 0 | 1 |
| 1 | 2, 3, 4, 5, 6, 7 |
| 2 | 8 |
| 3 | 9 |
| 4 | 10, 11, 12, 13 |
| 5 | 14 (docs, cutover runbook) |

---

### Task 1: Package, config, knowledge files and storage

**Files:**
- Create: `src/switchboard/pr_review/__init__.py`, `config.py` (port), `store.py` (port), `prompts/pr-review/**` (copy of Harness `prompts/pr-review/` at the baseline)
- Modify: `src/switchboard/core/migrations.py` (new version: `pr_review_requests`, `pr_review_runs`, `pr_review_effects`, the columns and indexes of Harness migrations 0149, 0187 and 0188)
- Create: `config.example/pr-review.yaml` (from the Harness example, with `enabled: false` and `accounts: {codex: [codex-a], claude: [claude-a, claude-b, claude-c], fallback: any}`)
- Test: `tests/pr_review/test_config.py`, `tests/pr_review/test_store.py`

**Interfaces:**
- Produces:
  - `load_pr_review_config(config_dir: Path) -> PrReviewConfig | None` (None when the file is missing; raises `PrReviewConfigError` when it's malformed);
  - `PrReviewConfig` (the Harness fields plus `enabled: bool = False` and `drain_minutes: int = 20`; `accounts.claude` and `accounts.codex` hold Switchboard aliases or `"auto"`);
  - `PrReviewStore(core: Core)` with the Harness store methods unchanged (`record_request`, `claim`, `renew_lease`, `finish_run`, `pending_effects`, `complete_effect`, `fail_effect`, `requests`, `request`, `runs_for`).
- Port changes:
  - `harness.db.Database` becomes Switchboard `Core.conn`.
  - `harness.keychain` becomes `pr_review/secrets.py: resolve_secret(ref: SecretRef) -> str` (`security find-generic-password -s <svc> -a <acct> -w`, or the environment variable). Raises `SecretMissing(ref_text)` and never prints the value.

- [ ] **Step 1:** Port `tests/test_pr_review_rules.py`'s config cases into `test_config.py`. Add `test_missing_file_is_off` (None), `test_malformed_yaml_raises_named_error` (the message names the file and the key), `test_enabled_defaults_false`, `test_switchboard_aliases_accepted`.
- [ ] **Step 2:** Write `test_store.py`:
  - `test_duplicate_slack_event_one_request`: the same (channel, ts, repo, pr) twice gives one row;
  - `test_expired_lease_requeues_until_max_attempts`;
  - `test_finish_run_is_one_transaction`: a failure while writing effects leaves no run row.
- [ ] **Step 3:** Run `uv run sb-test tests/pr_review/test_config.py tests/pr_review/test_store.py`. Expected: FAIL (module missing).
- [ ] **Step 4:** Port `config.py` and `store.py`, add the migration, `secrets.py` and the copied prompts and example config.
- [ ] **Step 5:** Run the same tests plus `tests/test_migrations*.py`. Expected: PASS.
- [ ] **Step 6:** Commit: `077 T1: pr_review package, config, store, migration, knowledge files`.

### Task 2: Pure engine port (no I/O)

**Files:**
- Create (port): `pr_review/findings.py`, `triage.py`, `status.py`, `guard.py`, `closure.py`, `render.py`, `rereview.py`, `knowledge.py`, `prompts.py`
- Test (port): `tests/pr_review/test_rules.py`, `test_size.py`, `test_incremental.py` (the pure parts of Harness `test_pr_review_incremental.py`), `test_closure.py`, `test_render.py`, `test_guard.py`

**Interfaces:**
- Consumes: `PrReviewConfig` (Task 1).
- Produces: the Harness signatures unchanged. Also `markers.py`:
  - `AGENT_MARKERS = ("switchboard-pr-review", "harness-pr-review")`
  - `WRITE_MARKER = "switchboard-pr-review"`
  - `marker_line(sha: str, release: str) -> str`
  - `finding_marker(fid: str) -> str`
  - `is_agent_body(text: str) -> bool`
- Port changes:
  - Every `harness-pr-review` literal goes through `markers.py`.
  - `knowledge.py` hashes `switchboard/prompts/pr-review`. `harness.local_data` becomes `<state dir>/pr-review/data`.

- [ ] **Step 1:** Port the Harness tests listed above, and add:
  - `test_render_writes_switchboard_marker`;
  - `test_closure_treats_harness_marker_as_agent`: a thread whose body carries `<!-- harness-pr-review` isn't listed and isn't an objection;
  - `test_guard_blocks_split_key`: an `sk-ant-` key split across a line break is blocked.
- [ ] **Step 2:** Run them. Expected: FAIL (modules missing).
- [ ] **Step 3:** Port the modules and add `markers.py`.
- [ ] **Step 4:** Run `uv run sb-test tests/pr_review/`. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T2: port the pure review engine (findings, triage, closure, render, guard, rereview)`.

### Task 3: GitHub layer

**Files:**
- Create (port): `pr_review/github.py`
- Test: `tests/pr_review/test_github.py` (port `test_pr_review_gh_read_retry.py` and add the new cases)

**Interfaces:**
- Consumes: `markers.py` (Task 2).
- Produces: the Harness `PullRequest`, `fetch_pr`, `pr_reviews`, `submit_review(pr, body, comments, *, event, commit_id)`, `find_marked_review(pr, sha, release)` and `GH_RUNNER` (sync).
- Port changes:
  - `GH_RUNNER` builds its environment from Switchboard's `core.github.github_auth(config)`, the daemon's gh login.
  - `harness.plain_text.hygiene` becomes Switchboard's `text.py` equivalent, or a local copy if none exists.
  - `state_authority` and `external_writes` go; Task 9's outbox owns ordering.

- [ ] **Step 1:** Write the tests:
  - the ported 5xx/timeout retries;
  - `test_submit_review_pins_commit_id_to_reviewed_sha`: a head that moved after the review still posts with `commit_id=<reviewed sha>`;
  - `test_find_marked_review_matches_both_markers`;
  - `test_own_pr_posts_comment_even_with_verdict`;
  - `test_422_anchor_retry_puts_findings_in_body`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Port `github.py` with the changes above.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T3: pr_review GitHub layer on the daemon's gh login`.

### Task 4: Review workspace

**Files:**
- Create (port): `pr_review/workspace.py`
- Test: `tests/pr_review/test_workspace.py`

**Interfaces:**
- Consumes: `github.PullRequest` (Task 3).
- Produces: `prepare(pr, *, root: Path, rules, context_paths) -> Workspace`, unchanged from Harness. `Workspace.tree`, `.inputs` and `.git_objects`. A context manager removes the worktree.
- Port changes: `root` is `<state dir>/pr-review/`. `allocation_lifecycle.record_in_root` becomes a plain `meta.json` in the workspace dir.

- [ ] **Step 1:** Write the tests:
  - `test_head_instruction_files_removed_case_insensitive` (`CLAUDE.md`, `claude.md`, `.Claude/`, `AGENTS.override.md`, `.mcp.json`, and a symlinked `.codex` that isn't followed);
  - `test_guidance_read_at_merge_base`;
  - `test_workspace_never_under_agent_worktrees`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Port.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T4: pr_review workspace (mirror, detached head, instruction files removed)`.

### Task 5: Sandboxed sessions and the Claude review token

**Files:**
- Create (port): `pr_review/sessions.py`
- Modify: `src/switchboard/account_cli.py` (add `account review-token <alias>`, which reads the token from stdin without echo and stores it under `switchboard-review-token/<alias>`; `account review-token <alias> --remove`)
- Test: `tests/pr_review/test_sessions.py`, `tests/test_account_cli.py` (add cases)

**Interfaces:**
- Produces:
  - `ClaudeSession(token: str, *, account: str, binary: str, sandbox_home: Path | None)`;
  - `CodexSession(config_dir: Path, *, account: str, binary: str, sandbox_home: Path | None)`;
  - both are callable `(SessionInput) -> SessionOutput`;
  - `UsageLimited(reset: str | None)` and `CredentialProblem` exceptions, as in Harness;
  - `review_token(alias: str) -> str | None`.
- Port changes: Harness's account-credentials class and seat borrowing are removed. Codex reads `auth.json` from the account's `config_dir`, and the atomic write-back is unchanged.

- [ ] **Step 1:** Port the Harness session tests, which use the fake `claude`/`codex` CLIs from `tests/e2e/pr_review_fakes.py` (ported in Task 12; copy the fake CLI script now into `tests/pr_review/fake_model_cli.py`). Add:
  - `test_claude_env_has_no_gh_token_and_empty_config_dir`;
  - `test_codex_refreshed_login_written_back_only_if_unchanged`;
  - `test_review_token_cli_never_echoes`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Port the sessions and add the CLI command.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T5: sandboxed Claude/Codex review sessions; account review-token`.

### Task 6: Login failover over Switchboard accounts

**Files:**
- Create: `pr_review/logins.py` (rewrite of Harness `accounts.py`)
- Test: `tests/pr_review/test_logins.py`

**Interfaces:**
- Consumes:
  - `ClaudeSession`, `CodexSession`, `UsageLimited`, `CredentialProblem` and `review_token` (Task 5);
  - Switchboard `account_state.get_state`, `cooldowns.parse_limit_text` / `apply_limit`, `account_state.record_health`, and `capacity`'s off and wait reasons (reuse `_off_reason` through a public wrapper `capacity.unusable_reason(core, alias) -> str | None` added here).
- Produces:
  - `FailoverSession(role: str, candidates: Sequence[Candidate], core: Core)`, callable `(SessionInput) -> SessionOutput`, which appends one `CallRecord(provider, account, model, outcome, usage, seconds)` to `.calls` per attempt;
  - `session_factory(profile, cfg: PrReviewConfig, config: Config, core: Core) -> Callable[[str], FailoverSession]`;
  - `AllLoginsHeld(earliest_reset: datetime | None, detail: list[str])`.

- [ ] **Step 1:** Write the tests:
  - `test_order_role_provider_then_other`: profile `codex` with `fallback: any` gives `[codex-a, claude-a, claude-b, claude-c]`;
  - `test_skips_cooling_disabled_logged_out`;
  - `test_limit_mid_call_moves_on_and_writes_fleet_cooldown`: `UsageLimited("resets 3pm")` leaves codex-a cooling, so `capacity.pick_account` refuses codex-a for a builder;
  - `test_limit_without_reset_holds_one_hour`;
  - `test_credential_problem_marks_unhealthy_and_moves_on`;
  - `test_other_error_is_raised_not_failed_over`;
  - `test_all_held_raises_with_earliest_reset`;
  - `test_claude_without_review_token_skipped`;
  - `test_fallback_none_uses_only_own_provider`;
  - `test_review_call_does_not_take_run_slot`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement `logins.py`.
- [ ] **Step 4:** Run, plus `tests/test_capacity*.py`. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T6: review login failover over Switchboard accounts and cooldowns`.

### Task 7: Slack channel

**Files:**
- Create (port): `src/switchboard/channels/slack.py` (the client, the Socket Mode loop with reconnect and backoff, catch-up) and `pr_review/grammar.py` (the request grammar, split out of Harness `slack.py`)
- Modify: `pyproject.toml` (add `slack_sdk==3.33.4`)
- Test: `tests/pr_review/test_grammar.py`, `tests/test_slack_channel.py`

**Interfaces:**
- Produces:
  - `parse_mention(text: str, *, bot_user: str) -> Mention | Help | Unparsable`. `Mention` has `prs: list[PrRef]`, `profile: str | None`, `context: list[str]`, `mode: Literal["review-thread","review-emoji","review-silent"] | None`, `rereview: bool` and `full: bool`;
  - `SlackChannel(app_token: str, bot_token: str, on_mention: Callable[[SlackEvent], Awaitable[None]])` with `start()`, `stop()`, `reply(channel, thread_ts, text)`, `react(channel, ts, name)`, `unreact(channel, ts, name)` and `catch_up(channels, hours) -> list[SlackEvent]`.

- [ ] **Step 1:** Port the grammar cases from Harness `tests/e2e/test_pr_review.py` scenario 6 and the runbook examples. Add:
  - `test_mode_word_after_context_is_not_a_path`;
  - `test_rereview_full_review_silent`;
  - `test_mention_inside_quote_ignored`;
  - `test_envelope_acked_before_handler` (the socket fake);
  - `test_reconnect_with_backoff`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Port and implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T7: Slack channel and the pr-review mention grammar`.

### Task 8: Pipeline and one review end to end

**Files:**
- Create (port): `pr_review/pipeline.py`, `pr_review/review.py`
- Test: `tests/pr_review/test_review.py` (port the review-level parts of `test_pr_review_incremental.py`, plus new cases)

**Interfaces:**
- Consumes: Tasks 2–6.
- Produces: `review_pr(pr_ref, *, cfg, config, core, profile_id, context, full: bool, dry_run: bool) -> ReviewResult` (the Harness `ReviewResult`, plus `calls: list[CallRecord]`).

- [ ] **Step 1:** Write the tests, with fake sessions and a fake gh:
  - `test_codex_profile_review_and_verify_on_codex`;
  - `test_codex_limited_verifier_moves_to_claude_and_body_names_it`;
  - `test_incremental_starts_from_own_review_only`: a Harness-marked prior review gives a full review;
  - `test_needs_human_posts_comment_with_owners`;
  - `test_lender_check_drops_test_lender_finding`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Port.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T8: pr_review pipeline and review_pr`.

### Task 9: Service in the daemon (gateway, workers, outbox, drain)

**Files:**
- Create (port): `pr_review/worker.py`, `pr_review/service.py`
- Modify: `src/switchboard/app.py` (start the `PrReviewService` when the config is enabled; on a config error, send one Home notice and skip). The drain uses the existing `restart.in_flight`; `restart.py` is unchanged
- Test: `tests/pr_review/test_service.py`

**Interfaces:**
- Consumes: `PrReviewStore` (Task 1), `SlackChannel` and `parse_mention` (Task 7), `review_pr` (Task 8), `github.submit_review` and `find_marked_review` (Task 3).
- Produces: `PrReviewService(core, config, cfg, slack: SlackChannel, *, clock)` with `async start()`, `async stop()` and `async submit(mention_event)` (used by the CLI and the tests). Each review runs inside `restart.in_flight(f"pr-review {repo}#{n}")` in `asyncio.to_thread`.

- [ ] **Step 1:** Write the tests, ported from Harness worker and serve behaviour and the runbook:
  - `test_fold_queued_requests_into_newest`;
  - `test_failed_request_retaken_within_24h`;
  - `test_merged_pr_refused_no_model_call`;
  - `test_duplicate_head_links_existing`;
  - `test_failed_post_replayed_without_model`;
  - `test_lost_response_then_restart_never_double_posts` (Review Focus 3);
  - `test_post_retry_schedule_0_1_5_10_then_body_only`;
  - `test_modes_emoji_silent_failures_still_loud`;
  - `test_restart_waits_for_running_review` (`Restarter.busy()` lists `pr-review jo-loans#n`);
  - `test_config_error_one_notice_daemon_starts` (Review Focus 5);
  - `test_concurrency_cap_3_same_pr_serial`;
  - `test_all_logins_held_reply_says_unavailable_until`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Port and wire into `app.py`.
- [ ] **Step 4:** Run, plus `tests/test_restart*.py tests/test_app*.py`. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T9: pr_review service in the daemon (gateway, workers, outbox, drain)`.

### Task 10: CLI, learning and doctor

**Files:**
- Create (port): `pr_review/cli.py`, `pr_review/learning.py`, `pr_review/doctor.py`
- Modify: `src/switchboard/cli.py` (register `pr_review.cli.add_parsers(sub)`)
- Test: `tests/pr_review/test_cli.py`

**Interfaces:**
- Produces: `switchboard pr-review run <PR> [--profile] [--context …] [--full] [--dry-run] [--json]`, `list [--state] [--limit]`, `show <id>`, `usage --days N`, `learn --days N [--out DIR]` and `doctor [--live] [--no-sandbox-probe]`.

- [ ] **Step 1:** Write the tests:
  - `test_run_dry_run_posts_nothing`;
  - `test_show_prints_body_and_calls_with_accounts`;
  - `test_doctor_reports_missing_review_token_as_warn`;
  - `test_doctor_reports_slack_token_missing_as_fail`;
  - `test_doctor_sandbox_probe_denies_home` (fake `codex sandbox`).
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Port.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T10: switchboard pr-review CLI, learn, doctor`.

### Task 11: Dashboard page

**Files:**
- Create: `src/switchboard/web/pr_reviews_api.py`, `web-ui/src/pages/PrReviews.tsx`, `web-ui/src/api/prReviews.ts`
- Modify: `web/api.py` (include the router), `web-ui/src/App.tsx` (route `/pr-reviews`), `web-ui/src/pages/AgentsLayout.tsx` (a "PR reviews" tab), `web-ui/src/api/schema.d.ts` (regenerate from `switchboard openapi`)
- Test: `tests/test_pr_reviews_api.py`, `web-ui/src/pages/PrReviews.test.tsx`

**Interfaces:**
- Produces:
  - `GET /api/pr-reviews?state=&limit=` returns `[{id, repo, pr_number, requester_name, state, status, findings, blocking, profile_id, accounts: [str], review_url, created_at}]`;
  - `GET /api/pr-reviews/{id}` returns the same plus `runs`.
  - When off, it returns `{"enabled": false, "items": []}`.

- [ ] **Step 1:** Write the tests:
  - `test_list_shows_accounts_used`;
  - `test_off_returns_not_set_up`;
  - in vitest, `renders status pill and account chips` and `shows "not set up" when disabled`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run `uv run sb-test tests/test_pr_reviews_api.py` and `pnpm -C web-ui vitest run src/pages/PrReviews.test.tsx`. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T11: PR reviews page`.

### Task 12: E2E scenarios

**Files:**
- Create (port): `tests/e2e/pr_review_fakes.py`, `tests/e2e/test_pr_review.py`

**Interfaces:**
- Consumes: everything. It uses a real daemon in the Switchboard test world (`M4RWorld` pattern), with fakes only for `gh` (a bare origin whose head plants a hostile `CLAUDE.md` and `.claude/settings.json`), the Slack socket and Web API, the Keychain, and `claude`/`codex`.

- [ ] **Step 1:** Port Harness scenarios 1–10, adjusting only the fixtures. Add:
  - scenario 11: codex-a limited mid-review, the review posts with the verifier on `claude-a`, and `pick_account` refuses codex-a;
  - scenario 12: a self-restart request during a review waits, the review posts, then the daemon restarts;
  - scenario 13: a PR carrying a Harness-marked review gets a full Switchboard review, and the closure audit lists no Harness threads.
- [ ] **Step 2:** Run `uv run sb-test tests/e2e/test_pr_review.py`. Expected: all 13 pass.
- [ ] **Step 3:** Mutation check: remove the head-instruction cleanup, and separately make `is_agent_body` return False. Scenarios 1 and 7/13 must fail. Restore.
- [ ] **Step 4:** Commit: `077 T12: pr_review e2e (10 ported + 3 new scenarios)`.

### Task 13: Shadow replay

**Files:**
- Create: `pr_review/shadow.py`
- Modify: `pr_review/cli.py` (`pr-review shadow --days N [--repo R] [--out FILE]`)
- Test: `tests/pr_review/test_shadow.py`

**Interfaces:**
- Consumes: `github.pr_reviews` (Task 3) and `review_pr(..., dry_run=True)` (Task 8).
- Produces: a markdown report at `--out` (default `<state>/pr-review/shadow-<date>.md`), with one row per PR: Harness status, Switchboard status, finding counts, matched findings (same file and line ±3), accounts used, and agreement. The summary line reads `status agreement: X/Y (Z%)`.

- [ ] **Step 1:** Write the tests:
  - `test_finds_prs_by_harness_marker_within_days`;
  - `test_reviews_same_head_dry_run_never_posts`;
  - `test_report_agreement_percent`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `077 T13: pr-review shadow replay against Harness reviews`.

### Task 14: Docs and cutover runbook

**Files:**
- Modify: `switchboard/README.md` (a "PR review from Slack" section: grammar, modes, setup, `review-token`, operating it), `docs/superpowers/followups/README.md` (a 077 row in Phase 4, and 002a's bot half pointing to 077)
- Create: `docs/superpowers/plans/2026-11-11-077-cutover.md` (spec §Cutover steps 1–5 as commands, with rollback)

- [ ] **Step 1:** Write the docs. Each command in the cutover file must exist in Tasks 9–13.
- [ ] **Step 2:** Commit: `077 T14: README, followups and cutover runbook`.
