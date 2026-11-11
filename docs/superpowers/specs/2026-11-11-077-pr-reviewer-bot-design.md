# 077: the PR reviewer bot (Slack, Codex, login failover): design

Status: design, 2026-11-11. Owner: the operator. Roadmap: the "PR reviewer bot" half of [002a](../followups/README.md#002a--pr-reviewer-bot-reviewer-fix-and-auto-merge), now its own item 077.

## Goal

Switchboard **replaces** the old Harness PR reviewer (`Jo-Solutions-Engineering/harness`, `src/harness/pr_review/`, launchd job `com.josystem.harness-pr-review`).

The behaviour stays the same. Someone mentions the bot in #pr-reviews with a PR link from jo-loans, platform, jo-data or secrets. The bot reviews the PR with Codex, switches to another login (and, when needed, to Claude) when one hits its usage limit, posts the review on GitHub under the operator's login, and reports back in the Slack thread.

Once Switchboard reaches parity and passes a shadow comparison, the Harness job is retired.

**Success:**
1. Every request type the Harness bot handles today gets the same result in Switchboard: the grammar, the modes, incremental re-review, folding, retake, needs-human, verdict posting and refusals.
2. A shadow replay over the last 14 days of Harness reviews agrees on the final status for at least 90% of PRs. Every disagreement has been read and explained.
3. A Codex limit during a review moves the call to the next login. The review still posts, and the post names the login that actually ran it.
4. After cutover, the Harness job is unloaded and the bot answers only from Switchboard.

**Sources:**
- The Harness design `docs/superpowers/specs/2026-09-30-slack-pr-review-design.md` and runbook `docs/operations/pr-review.md`, both in `Jo-Solutions-Engineering/harness`.
- The code at Harness `65d0cf22a` (#1212). That is the parity baseline. Later Harness commits are not ported.

## Decisions

| # | Decision | Rejected |
|---|---|---|
| D1 | **Port the Harness engine** (`pipeline`, `triage`, `findings`, `prompts`, `closure`, `status`, `render`, `guard`, `review`, `rereview`, `knowledge`, `learning`, `workspace`, `sessions`) into `switchboard/pr_review/` with the same stage contracts. Only the edges change: logins, Slack, storage, process, GitHub layer | Rebuilding on composed review agents and the CC4 pipeline, where parity is uncertain; wrapping Harness, which would keep it alive as a dependency |
| D2 | **Logins are Switchboard's accounts.** Failover reads and writes Switchboard's account state and cooldowns (`core/cooldowns.py`, `account_state`). A limit a review hits holds that account for the whole fleet | Harness's private `LimitBook` and its own login lists |
| D3 | **Order of logins for a role:** the role's provider first (accounts in `accounts.yaml` order), then the other provider when `fallback: any`. Skipped: an account that is cooling down, disabled, logged out or unhealthy. A review call does **not** take a builder run slot (`max_runs`) | Taking a run slot, which would starve builders, or ignoring cooldowns |
| D4 | **Claude logins for reviews** need a long-lived token for each account: `switchboard account review-token <alias>` stores the output of `claude setup-token` in the Keychain (`switchboard-review-token/<alias>`). A Claude account without one is skipped for reviews, and `doctor` warns. Codex sessions copy `auth.json` from the account's `config_dir` into a private `CODEX_HOME` and write a refreshed login back atomically, but only while the slot still holds exactly the copied file (ported) | Running Claude with the account's own `CLAUDE_CONFIG_DIR`, which would bring its settings, hooks and MCP servers into a review (Harness H4) |
| D5 | **Slack is a Switchboard channel:** `channels/slack.py` (Socket Mode, Web API, catch-up), using the same Slack app and Keychain tokens (`hermes-orchestrator-slack/{app,bot}`). Only one engine may be connected at a time, because Socket Mode spreads events across connections | A second Slack app, which would mean a second bot name in the channel |
| D6 | **It runs inside the daemon** as background tasks: a gateway, a worker pool (`review_concurrency`, default 3), and an outbox. Model calls are child processes in their own session. A self-restart **drains**: new claims stop, and the restart waits up to `pr_review.drain_minutes` (default 20) for running reviews. Leases requeue whatever was cut off | A separate launchd job, which would mean a second process to deploy and watch |
| D7 | **The GitHub review posts through `core/github`**, as the operator's `gh` login. `review_event: verdict` is kept: `merge-ready` approves, `needs-changes` requests changes, `incomplete` and `needs-human` comment, and the operator's own PR always gets a comment | A bot identity, which comes later with 036's GitHub App |
| D8 | **Marker:** Switchboard writes `<!-- switchboard-pr-review sha=<head> release=<id> -->` (findings: `finding=Fn`). Dedup and the closure audit treat **both** `switchboard-pr-review` and `harness-pr-review` markers as the agent's own. An incremental re-review starts only from Switchboard's own posted review. The first Switchboard review of a PR Harness already reviewed is a full review | Reusing the Harness marker, which would make the two engines' releases indistinguishable during the shadow period |
| D9 | **Knowledge lives in harness-app:** `switchboard/prompts/pr-review/` (SKILL.md, references, calibration, examples), copied as-is at the baseline. The per-repo `rules` (guidance paths, passes, lender check, escalation) go in `~/switchboard-config/pr-review.yaml`, the same schema as the Harness config | Reading the Harness repo at runtime |
| D10 | **Storage:** new tables in Switchboard's SQLite through a versioned migration: `pr_review_requests`, `pr_review_runs`, `pr_review_effects`. Same columns and states as Harness migrations 0149, 0187 and 0188 | |

## Architecture

```
Slack ──Socket Mode──▶ switchboard daemon
   ▲                    ├─ pr_review gateway: allowlists + closed grammar → request (received), 👀
   │                    ├─ pr_review workers (≤ review_concurrency): lease → fold → review → run + effects (one txn)
   │                    │     └─ FailoverSession(role) ──▶ codex-a ─limit→ claude-a/b/c (cooldowns shared with builders)
   │                    └─ pr_review outbox: effects → core/github (review) · Slack Web API (reply, reactions)
   └──── replies, reactions ◀──┘                      dashboard: PR reviews page · CLI: switchboard pr-review
```

### Modules (`src/switchboard/pr_review/`)

| Module | Source | Change from Harness |
|---|---|---|
| `pipeline.py`, `triage.py`, `findings.py`, `prompts.py`, `closure.py`, `status.py`, `render.py`, `guard.py`, `review.py`, `rereview.py`, `knowledge.py`, `learning.py` | Harness, same name | Import paths; the marker (D8); `knowledge.py` hashes `switchboard/prompts/pr-review` |
| `workspace.py` | Harness | Mirrors and worktrees under `<state>/pr-review/`, never under `~/switchboard-worktrees` |
| `sessions.py` | Harness | `ClaudeSession` takes the review token (D4); `CodexSession` takes the account's `config_dir` |
| `logins.py` | Harness `accounts.py`, rewritten | `FailoverSession` over Switchboard accounts (D2, D3); a `UsageLimited` goes through `cooldowns.apply_limit`; `CredentialProblem` goes through `account_state.record_health` |
| `config.py` | Harness | Reads `<config>/pr-review.yaml`; off when the file is missing |
| `store.py` | Harness | Switchboard `Core` connection, migration (D10) |
| `worker.py`, `service.py` | Harness `worker.py`, `serve.py` | asyncio tasks in the daemon, leases, drain (D6) |
| `channels/slack.py` | Harness `slack.py` | A Switchboard channel; secrets through the existing Keychain/env reference helper |
| `doctor.py`, `cli.py` | Harness | `switchboard pr-review run|list|show|usage|learn|doctor [--live]` |
| `web/pr_reviews_api.py` + web-ui page | new | **PR reviews** page under Agents: each request with its latest run, status, findings and blocking count, requester, the logins used, and a link to the review |

## Request flow

1. **Grammar** (closed, from the runbook):
   - `@bot <PR link>… [profile:<id>] [context: <paths>] [review-thread|review-emoji|review-silent]`
   - `re-review [full] [mode]` in a thread.

   **Gate:**
   - a bot message, a subtype message or a mention inside a quote: ignored;
   - a channel, requester or repo not on the allowlist: one 🚫 reply;
   - text it can't parse: ❓ plus the help text.
2. **Fold and retake.** Several queued requests for one PR fold into the newest, and each folded thread is told so. When a review of a PR starts, every request for that PR that failed in the last 24 hours swaps ⚠️/❌ for 👀 and gets the new review's final mark.
3. **Skip.** A merged or closed PR ends `refused` with 🚫 and "⏭️ Skipped: already merged". No model is called.
4. **Duplicate or replay.** If this head was already reviewed by this release, the thread gets a link to that review. If a finished review failed to post, the next request for the same head and release posts it without calling a model.
5. **Review.** The ported pipeline: triage, the reviewer, a verifier per candidate (with the jo-loans production-lender check), the closure audit, then the status (`merge-ready`, `needs-changes`, `incomplete` or `needs-human`). Incremental re-review works as described in the runbook, with no size cut-off.
6. **Failover** (each model call):
   - Try the role's logins in D3 order.
   - A `UsageLimited` records the account's cooldown, with the provider's reset time or a 1-hour default, and moves to the next login.
   - A credential problem marks the account unhealthy and moves on.
   - Any other error is the call's own failure.
   - When every login is held, the review fails and the thread says only that the review is unavailable until `<earliest reset>`. `show` lists every login it passed over.
   - Each call records its provider, account, model, usage and outcome in `calls_json`.
7. **Post.**
   - The run, the request's state and its effects are written in one transaction.
   - The outbox reads the PR's reviews for this run's marker before posting.
   - A failed post is retried at once, then after 1, 5 and 10 minutes. The last attempt moves the inline findings into the body.
   - The Slack marks follow the mode, and failures are never silent: ❌, 🚫 and ❓ always come with a reply.

## Safety (carried over unchanged)

- **Sessions are read-only.**
  - Claude: `--restricted --tools Read,Grep,Glob`, an empty config dir, under `sandbox-exec`.
  - Codex: a generated permission profile, read-only, no network, home denied, plus its bundled `rg`.
- **Isolation:** each call has a private directory that no model can read, deleted at the end. The environment is an allowlist, and no GitHub or Slack token reaches a model.
- **PR instruction files** (`CLAUDE.md`, `AGENTS.md`, `.claude`, `.codex`, `.mcp.json`, …) are deleted from the PR head. Guidance is read at the merge base.
- **The output guard** blocks anything secret-shaped: nothing is posted, and the body is not stored.
- **Labelling:** the first line of every review names who requested it and whose account posted it.
- **Separation:** the reviewer never touches agent worktrees, the orchestrator, or the Core push path.

## Cutover

1. **Build, then dry run.** Everything ships with `pr_review.enabled: false`. `switchboard pr-review run <PR> --dry-run` works without Slack.
2. **Shadow replay.** `switchboard pr-review shadow --days 14` reads the PRs the Harness bot posted on (by its marker), reviews each one at the same head with `--dry-run`, and writes a comparison report: status, finding counts, matched findings, and the logins used. Success criterion 2 is judged from this report. Nothing is posted and Slack isn't touched.
3. **Switch** (the operator runs it, on a quiet hour):
   1. `launchctl bootout gui/$UID/com.josystem.harness-pr-review`;
   2. set `pr_review.enabled: true` (the daemon restarts on the config change and connects to Slack);
   3. send one real mention in #pr-reviews.

   Catch-up handles any mention made during the swap.
4. **Rollback:** set `enabled: false`, then `launchctl bootstrap` the Harness job again.
5. **Retire** after 7 clean days:
   - drop codex-a's `shared` flag, since no other tool drains it now;
   - mark Harness `pr_review` retired in its README;
   - close 002a's bot half.

## Testing

- **Unit tests:** `logins.py` failover order, skips, writing limits into cooldowns, and the all-held message; the grammar and modes; folding and retake; the marker and dedup across both markers; the drain.
- **E2E**, a port of the 10 Harness `tests/e2e/test_pr_review.py` scenarios onto Switchboard's test world. Fakes only at the boundaries: `gh` backed by a bare git origin whose head plants a hostile `CLAUDE.md`, the Slack Web API and socket, the Keychain, and `claude`/`codex` fake CLIs that record argv, environment names and what they could see. Plus three new scenarios:
  1. Codex is limited mid-review, the call moves to Claude, the post names `claude-*`, and the cooldown is visible to `pick_account`;
  2. a daemon self-restart during a review drains, or requeues and finishes;
  3. a PR already reviewed by Harness (its marker) gets a full Switchboard review, and the closure audit lists no Harness threads.
- **Live:** `switchboard pr-review doctor --live` (the canary check, one real call per login), run once before cutover.
- **Test scope** follows the light-local rule: the new package's tests plus the touched tiers. No full suite.

## Out of scope

- Later Harness commits after `65d0cf22a`.
- Design mode (reviewing specs against Linear).
- A bot identity (036).
- The weekly calibration agent (the `learn` brief is ported; the agent is not).
- Reviewing Switchboard's own PRs through Slack. Composed review agents keep doing that.

## Risks

- **Size.** The engine is about 10k lines. The plan splits it so that the pipeline port, which is mostly mechanical, runs in parallel with the edges (logins, Slack, storage, process).
- **Shared cooldowns** mean a busy review day can push builders onto Claude, and the other way round. That's the intended trade-off, and it's visible on the capacity bar.
- **Restart drain** delays self-update by up to 20 minutes while a review runs. The drain is logged and shown on Home.
