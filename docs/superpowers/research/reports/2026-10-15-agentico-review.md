# agentico (DoorDash agentic-orchestrator) review

**Reviewed:** 2026-10-15. **Source:** github.com/doordash-oss/agentic-orchestrator at `5112067` (2026-10-12), shallow clone; read-only review, no code run, nothing installed. **Fit:** a strong idea source for verification and builder discipline; much weaker than Switchboard on security, accounts and intake.

Paths below are relative to the agentico repo root. Roadmap items taken from this review: [028](../../followups/README.md#028--failures-classified-against-the-base-commit), [029](../../followups/README.md#029--a-pass-that-admits-a-failure-is-not-a-pass), [030](../../followups/README.md#030--context-hand-off-before-auto-compact).

## 1. What it is

- A local Go server (`agentico server`) plus an Electron desktop app. It runs "features" through a long, staged AI pipeline and pauses at human checkpoints.
- For: one engineer on a laptop (macOS/Linux) who wants several large features in flight at once, each in its own worktree(s), possibly across several repos.
- Core loop: goal (feature prompt + profile Medium/Large/Moonshot) → per-repo knowledge base → Inquire → Research → Design → roadmap → per-phase plan → plan critics → implement loop (the harness runs the testing contract) → Final Review loop → `CodeReady` → Publish (commit, push, a PR per repo, cross-links) (`README.md` "The Feature Lifecycle").
- A "supervisor" chat agent (Claude, Codex or OpenCode) is now the main interface. It drives the server only through `agentico api` (`skills/supervisor/SKILL.md`, PR #206).
- Scale: about 153k lines of non-test Go, 532 Go test files, about 146k lines of desktop TypeScript, a 7.6k-line OpenAPI spec.

## 2. Architecture

**Server and entry point.**
- `cmd/agentico` opens or focuses the desktop app, or runs `server`.
- `internal/server` (26.7k lines) serves REST + SSE under `/api/v1` from generated code (`serverapi.gen.go`). The contract is `api/openapi.yaml` (73 paths), and CI fails on drift.
- Loopback with a bearer token in an owner-only discovery file. `--listen 0.0.0.0` switches to network bearer auth.
- Clients take a snapshot, then subscribe to events using `seq`/`epoch` cursors. The server keeps the last 4096 events for replay (`docs/api.md`).

**Runtimes.** One `llm.LLMProvider` interface (`internal/llm/provider.go`). Models are chosen per phase from the catalogs each CLI reports (`docs/model-selection.md`).
- **Claude Code CLI:** a subprocess using stream-json, `--permission-prompt-tool`, `--agents`, `--append-system-prompt` and `--resume` (`internal/llm/claude/provider.go:244-324`).
- **Codex:** the app-server JSON-RPC protocol (`internal/llm/codex/protocol.go:66`), with an isolated `CODEX_HOME` (`provider.go:173`).
- **OpenCode:** `opencode serve` plus an HTTP bridge, with a managed config per session (`internal/llm/opencode/bridge.go:92`). It can reach any backend, including a local model.
- **Accounts:** one login per CLI. No multi-account support.

**Orchestration and supervision.**
- `internal/orchestrator` (13k lines) runs the feature state machine, child features (refactor and review-feedback children), cascade delete and publish.
- `internal/agent` (26k lines) holds the phases: `implement.go`, `plan_validation.go`, `final_review_loop.go`, `verification_executor.go` and `report_integrity.go`.
- Prompts are Go templates with byte-exact golden snapshots.
- **Watchdog:** tracks every pending tool call, leaves human-wait time out of the idle clock, and allows a tool's declared timeout (`internal/session/watchdog.go`).
- **Completion protocol:** each iteration ends with `## Iteration State: SUCCESS|RETRY`, and its artifacts are checked with `agentico validate-artifacts`.
- **Context hand-off:** at 60% context use (models with windows of 1M tokens or more), the agent is told to write `progress.md` and return RETRY, and a fresh session carries on (`implement.go:2072-2095`).
- **Caps:** `max_iterations` 10, `max_consecutive_failures` 3 and `max_consecutive_no_progress` 3.
- **Provider errors:** transient ones (rate limit, cut stream) are retried; terminal ones fail the phase (`provider_failure.go:70-104`).
- **Read-only roles:** the worktree is snapshotted first. If the role changes it, the change is saved as a patch and reverted (`repo_mutation_guard.go:65-131`).

**Admission and concurrency.** `internal/workadmission/workadmission.go` counts reservations by category: feature, supervisor, clone, upload, origin and repository.
- It exists only so that a self-update can close admission once the server is quiet (`Acquire` :226, `CloseIfQuiesced` :262, `WaitForIdle` :357).
- There is no cap on concurrent features or sessions and no scheduling by quota or account.
- The only cap found is `maxConcurrentOriginChecks = 4` (`internal/server/origin_status_coordinator.go:32`).

**Workspaces and clones.**
- Each feature gets one worktree per target repo under `~/.agentic-orchestrator/worktrees/`.
- Multi-repo features get an execution plan ordered by dependencies, and their PRs are cross-linked.
- `internal/workspace/catalog.go` finds repos under the configured `workspace_roots`.
- `internal/clone` (3.4k lines) is a durable clone/create queue that recovers after a restart.
- `internal/git` (7k lines) covers rebase, merge state, ref compare-and-swap, checkout safety and publish.
- Worktree cleanup is manual.

**Permissions and sandboxing.** Agents run as you, with your git and `gh` credentials.
- **Rules:** read-only tools are auto-allowed. A curated read-only shell allow list (`internal/permission/defaults.go`) and per-repo remembered rules apply, with a redacted audit log (`audit.go`).
- **Shell-command classifier:** a deterministic fast path parses each command. It applies per-command flag policies (bounded and strict tiers, hazardous and long-running flags, writable-root checks) and auto-approves safe dev commands (`guardrail.go:59`, `guardrail_policy.go`). It is fuzz-tested.
- **Optional LLM reviewer:** a hidden, tool-less, one-shot ALLOW/DEFER check. Anything except an exact ALLOW goes to the human (`internal/autoreview/autoreview.go:15-60`). Off by default.
- **Dangerous modes:** an auto-approve-everything mode (PR #202) and `--dangerously-skip-permissions`.
- **Write guard:** Claude `Write` calls over 20 KB are denied, because they hang the CLI (`handlers.go:50-62`).
- **OS sandbox:** covers only review helpers (worktrees mounted read-only) and verification commands the planner wrote (filesystem read-only except listed roots). It uses Seatbelt on macOS and bubblewrap on Linux, and both fail open (`sandbox_darwin.go`, `sandbox_linux.go:61`). A write the OS denies can add a writable root, at most 3 per item (`sandbox_grants.go:37`).
- **Not covered:** there is no egress control, and the implementer itself is not sandboxed. "Never push" is a prompt rule only (PR #197, `prompts/templates/system.tmpl`).

**Observability.** `internal/observe` (4.6k lines), described in `docs/observability.md`.
- Per-feature JSONL event logs and summaries.
- Optional OTel traces, about 50 metrics with bounded labels, and "wide events" exported from an fsynced outbox.
- Defined outcomes: Output ready, Delivered, Agentico failure.
- Redaction, and no prompts, diffs or paths in telemetry.
- Cost per session (`internal/agent/cost.go`).

**API.**
- REST + SSE only; the MCP adapter was removed.
- A typed error catalogue with code, summary and remediation (`internal/errcat/catalog.go`).
- The server computes the action catalogue, `disabled_reasons` and an `impact_preview` for destructive actions.
- Revision checks return 409 on conflicts.

**Desktop app.**
- Electron + React (`desktop/src/{main,preload,renderer}`). It supervises a bundled server or attaches to a remote one (`docs/desktop/remote-servers.md`).
- 66 Playwright journeys run against the packaged app in CI.
- Self-update uses ed25519-signed release feeds (`internal/selfupdate/trust.go`).

**Skills, guidelines and agent definitions** (all embedded in the binary).
- `skills/` (27): one per phase, plus 9 plan validators, 5 implementation-review axes (cleanliness, craft, design, functionality-evidence, QA) and `supervisor`.
- `agents/` (9): read-only research subagents passed in through Claude `--agents`. Several are adapted from HumanLayer with attribution.
- `guidelines/` (7 languages): layered markdown indexes that agents read through the `guideline-reader` skill (`internal/guidelinedef`).

**GitHub.**
- `internal/github` (418 lines) uses go-gh with the user's credentials, and an environment variable lets tests point it at a fixture server.
- PR creation and cross-repo body updates go through `gh`.
- Unaddressed PR review comments become a review-feedback child feature, backed by a revisioned draft and a durable launch receipt (`internal/feature/review_feedback_{draft,launch}.go`, `skills/review-comments/SKILL.md`).
- No issue intake. Slack monitoring is done by the supervisor agent itself (`skills/supervisor/slack-monitoring.md`).

## 3. Notable ideas

1. **The harness runs the testing contract, and failures are classified against the base commit.**
   - The planner writes `testing-contract.yaml` rows with explicit `run` commands and policy flags (`required`, `allow_substitution`, `allow_blocked`, `allow_waiver`). The harness runs them after the implementer hands off.
   - A failing item is re-run at the anchored base commit:
     - fails the same way at base: inherited;
     - base passes and a confirmation re-run fails: regression;
     - base passes and the confirmation passes: flaky, counted as passed;
     - a broken command at both: contract error, sent back for plan revision.
   - Code: `verification_executor.go:131-135,405-460`, `testing_contract_baseline.go`.
2. **Capability gates.** Contract rows declare needs such as `docker`, `display`, `network(host)` or `authenticated-browser(host)`. Probes run before each iteration. A missing capability opens a gate with WAIVE, RETRY_AFTER_AUTH or ALLOW_SUBSTITUTE. Browser state is denied by default when the server is exposed on a network (`capability_registry.go`, `docs/api.md`).
3. **Evidence check.** Before any LLM review, a "passed" check is rejected if its evidence text contains phrases such as "caveat", "pre-existing bug", "fails on " or "cannot be verified". Repeated findings are collapsed by kind (`report_integrity.go:105-135`).
4. **Context hand-off** at 60% context use, below Claude's auto-compact point (`implement.go:2072-2095`).
5. **Permission layers in order:** static rules, then the shell-command classifier, then a one-shot hidden LLM check that defers when unsure, then the human.
6. **The sandbox grows only on evidence.** A writable root is added only after a real OS denial, at most 3 per item. Grants are saved next to the contract, and items proven to need no sandbox are marked as such (`sandbox_grants.go`).
7. **Read-only roles are snapshotted, reverted and the attempted diff is kept,** rather than relying on a sandbox alone (`repo_mutation_guard.go`).
8. **Agents answer their own questions when confident enough.** The feature's "inquireness" level sets the threshold: none 0.5, medium 0.7 (`internal/session/askuser_autopick.go:28-29`).
9. **Plan critics split by concern and gated by risk.** Architecture, scope and structure always run; security, performance and testing run only for high-risk work. They run in parallel and revise automatically.
10. **The server decides what the UI can do.** It sends the action catalogue, `disabled_reasons`, `impact_preview` and typed remediation, so the client never rebuilds that state itself.
11. **Built with itself.** Commits read "Phase 1/12 (tracer-bullet) … Phase 2/12 (tdd-fill-in) … fix round 1" with `Co-authored-by: Agentico` (`853a0a7`).

## 4. Comparison with Switchboard

| Area | agentico | Switchboard | Stronger |
| --- | --- | --- | --- |
| Interface | Electron app + supervisor chat; can attach to a remote server | Telegram + phone PWA; orchestrator with a closed tool list | Different targets; agentico's desktop UX is more built out |
| Runtimes | Claude CLI, Codex, OpenCode (any backend); model per phase | Claude SDK, Codex; personas set the model | agentico |
| Accounts and quota | One login per CLI | Several accounts, capacity, cooldowns, builder and reviewer on different accounts | Switchboard |
| Concurrency | No limits; admission only drains work for self-update | Admission checks, a queue that says why, one writer per workspace, port leases | Switchboard |
| Pipeline depth | KB → inquire → research → design → roadmap → phase plans → critics → implement → final review | plan → gate → build → validate → review → up to 5 corrections → publish | agentico, for large or ambiguous features |
| Plan gate | Optional; Medium can run with no human gate | Every plan waits for the operator | Switchboard for control; agentico runs critics before the human |
| Verification | Harness runs the contract; base-commit classes; capability gates; waivers | Core runs the repo's checks offline in a sandbox; Core's receipts | agentico on classification; Switchboard on isolation |
| Review | 5 review axes + Final Review loop | Independent reviewer on another account, verdict bound to SHAs | Tie: agentico broader, Switchboard more independent |
| Security | Runs as the user with credentials, "no push" in the prompt only, partial sandbox that fails open, no egress control | Rule of Two, worker OS users, network namespaces + allowlisting proxy, exfiltration scan, MCP pins, hook guard | Switchboard, clearly |
| Permissions UX | Rules + shell-command classifier + optional LLM check | Tool profiles, yolo per repo, grants with expiry | agentico on fewer prompts; Switchboard on bounded risk |
| Publish | A PR per repo, cross-repo links | Core alone; journaled exactly-one PR; scan before publish | Switchboard for safety, agentico for multi-repo |
| PR follow-up | Review comments → child feature | PR watcher, CI states, one notice per condition, Send to builder | Switchboard |
| Intake | Desktop and supervisor only | Telegram, dashboard, Linear, GitHub issues | Switchboard |
| Stalls and caps | Watchdog, iteration caps, context hand-off | Heartbeat with 6 causes, restart once then ask, caps on time, tokens and cost | Switchboard, except the context hand-off |
| Observability | OTel, durable outbox, defined outcomes | SQLite event log, dashboard, ledger | agentico |
| API | OpenAPI-first, generated code, drift-checked, typed errors | Internal dashboard API | agentico |
| Context building | Knowledge base per repo cached by HEAD; language guidelines | Repo instructions from a trusted commit | agentico |
| Multi-repo | First class | One repo per delivery | agentico |
| Evals and learning | None found | Evals with held-out tests; Miner, Scout, Improve page | Switchboard |
| Distribution | Signed self-update, Homebrew casks, installers | doctor; no self-update | agentico |
| Tests | 532 Go test files, fakes for all 3 CLIs, live provider tests, 66 desktop journeys | About 7k Python + 760 UI tests, deterministic E2E artifacts | Both strong |

## 5. Worth borrowing (ranked)

1. **Base-commit failure classification (inherited / regression / flaky / contract error).**
   - In agentico: `verification_executor.go:405-460`, `testing_contract_baseline.go`.
   - In Switchboard: validation re-runs failures at `base_sha` in the same offline sandbox, and only regressions reach the reviewer and the correction prompt.
   - Roadmap: 015 watch list "Baseline receipts". Size M.
2. **Hedge-phrase evidence check.**
   - In agentico: `report_integrity.go:105-135`.
   - In Switchboard: reject a `build/1` report or a verdict that says pass while its text admits a failure.
   - Roadmap: 015 W1/W3 and CC4. Size S.
3. **Context hand-off at a usage threshold.**
   - In agentico: `implement.go:2072-2095`.
   - In Switchboard: tell the builder to write its resume note and stop, then continue in a fresh session.
   - Roadmap: 015 W3 (resume note) and M4R checkpoints. Size S to M.
4. **Capability declarations with a waive / retry / substitute gate.**
   - In agentico: `capability_registry.go`.
   - In Switchboard: lets checks that need docker, a display, a network or a signed-in browser run beside the offline validation sandbox, which cannot run them today.
   - Roadmap: new. Size M.
5. **Deterministic shell-command classifier for auto-approval.**
   - In agentico: `guardrail.go:59`, `guardrail_policy.go`.
   - In Switchboard: a safer middle ground between asking every time and yolo.
   - Roadmap: 012 tool gateway, or the yolo/grants design. Size M.
6. **Plan critics gated by risk.**
   - In agentico: `skills/validate-*`, `plan_validation.go`.
   - In Switchboard: run before the operator sees the plan.
   - Roadmap: 015 W4/W8. Size M.
7. **Snapshot-revert-patch guard for read-only roles.**
   - In agentico: `repo_mutation_guard.go`.
   - In Switchboard: protects helpers and the reviewer in laptop mode.
   - Roadmap: new. Size S.
8. **Server-authoritative action catalogue with impact preview and typed remediation.**
   - In agentico: `docs/api.md`, `errcat/catalog.go`.
   - In Switchboard: the dashboard would show what the server says each action will do.
   - Roadmap: 025 (Phase 2e leftovers). Size M.

## 6. Not worth borrowing / weaknesses

- **Security for unattended use:** agents hold the user's credentials, "no push" is a prompt rule only, sandboxes fail open, and there is no egress control. Do not copy the auto-approve-everything mode.
- **No quota or concurrency scheduling:** several large features running in parallel will hit provider limits with nothing to queue them.
- **Pipeline cost:** knowledge base, inquire, research, design, roadmap, phase plans, 6 critics and 5 review axes are expensive per feature. Take only the critics.
- **Optional human gates:** auto-publish with no gate goes against "every plan waits".
- **Self-answering questions by confidence** conflicts with "only routine questions go to the orchestrator".
- **Very large modules:** `implement.go` is 121 KB, `session.go` 93 KB, `coordinator.go` 80 KB. This is the god-module smell CC11 warns about, though the recent "deepening passes" are reducing it.
- **Electron:** irrelevant to a phone-first operator.

## 7. Maturity signals

- **Activity:** 50 commits from 2026-09-03 to 2026-10-12 (PRs #152 to #209), about 1.4 merged PRs a day. 16 tags, latest `v0.161.0`. Authors: Ivar 40, dependabot 8, one other 2, so effectively one DoorDash maintainer.
- **Tests:**
  - 532 Go test files, with fakes for every CLI and for GitHub.
  - Live E2E tests for all three providers.
  - Integration tests for 1-repo and 3-repo implement loops.
  - A race-detector tier and fuzz tests.
  - 66 desktop journeys against the packaged app.
  - Test tiers are documented with timings (`docs/testing-baseline.md`).
- **Release:**
  - GoReleaser, Homebrew casks and an ed25519-signed update feed with test vectors. macOS builds are not notarized yet.
  - CI covers vet, tests, OpenAPI drift, E2E with the race detector, updater journeys, desktop security tests and packaging per OS.
- **Docs:** precise on the API, observability, model selection and the Codex contract. Design rationale is thin and lives mostly in code comments.
- **Open-source health:**
  - Apache-2.0 with a CLA, CONTRIBUTING, a NOTICE with attributions, and license headers enforced.
  - Dependabot is active.
  - Outside contribution is minimal: it is a company project developed in the open, largely by the tool itself.