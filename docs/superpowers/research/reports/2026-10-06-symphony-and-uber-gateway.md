# Radar: Symphony and Uber's MCP gateway, compared with M4R and 012 — 2026-10-06

Agent: Claude (claude-sonnet-5-5) in Claude Code. Web access only, read-only. No code was cloned or run. Switchboard text was read only from the files named in the brief.

## TL;DR

- **Symphony exists and matches the operator's description.** It is `openai/symphony`: ★ 27,571, Apache-2.0, Elixir, a spec plus a reference implementation (2026-10-06, GitHub API). It is labelled "a low-key engineering preview for testing in trusted environments".
- **M4R is ahead of Symphony on stalls, hooks and caps.** Symphony judges a stall by one signal (time since the last Codex event, 5 min default). On a stall it kills the run and retries with backoff, with no attempt cap and no human question. It has no time or cost cap. Switchboard measures more signals, restarts once, then asks, and caps time and spend.
- **Symphony is ahead on three small things.** Hot reload of its workflow file with last-known-good fallback. Re-checking tracker state for every running issue on every tick. A written adapter contract for trackers (two read operations).
- **Uber's article is verified (2026-10-01).** Its design points match 012 closely. Two details differ: the article has **no audit log**, and Uber's policy is per caller actor type (human, service, agent), not per role.
- **No contradiction with what M4R built.** There are two corrections to 011 (Symphony's handoff and merge are not what 011 says) and two to 012 (Uber's date and audit). Details below.

## Ranked findings

| # | Name / approach | Link | Adoption evidence (dated) | Momentum | Confidence |
| --- | --- | --- | --- | --- | --- |
| 1 | Symphony, tracker-driven orchestrator for Codex | https://github.com/openai/symphony | ★ 27,571; 2,867 forks; 8 open issues; 9 contributors (incl. anonymous); 47 commits on main; v0.0.3 released 2026-09-15 (all 2026-10-06, GitHub API). OpenAI claim, via press: "500% increase in landed pull requests" for some teams in three weeks (Help Net Security, 2026-04-28; vendor claim, not checked at source) | steady (last push 2026-09-15; star growth unverified) | high for the numbers, medium for momentum |
| 2 | Uber MCP Gateway (CLI-first Code Mode, disabled-by-default registry) | https://www.uber.com/us/en/blog/designing-mcp-gateway/ | Uber's own figures: "over 800 MCP servers and over 5000 tools" (article dated 2026-10-01). One post, vendor self-report. Secondary coverage (Yahoo Tech, Port newsletter, others) repeats it and is not independent | rising | medium |

## Notes per finding

### 1. Symphony (`openai/symphony`)

- **What it is:** a long-running service that polls an issue tracker, makes a workspace per issue, and runs a Codex app-server session in it. It ships as a language-agnostic spec (`SPEC.md`, 2,312 lines) and an Elixir reference implementation. README says to "tell your favorite coding agent to build Symphony" from the spec.
- **Identity checks (2026-10-06, GitHub API):** owner `openai`; description "Symphony turns project work into isolated, autonomous implementation runs..."; licence Apache-2.0; created 2026-02-26; public announcement 2026-04-28 (Help Net Security); homepage `openai.com/index/open-source-codex-orchestration-symphony/` (returned 403 to me, so the post itself is **unverified**). All code citations below are at commit `be10a1b79df723d6d7612b5651c8522704dafb2e` (2026-09-15, "ci: publish nightly binaries on main pushes"), paths relative to the repo root.
- **Why people use it:** the board becomes the control plane; engineers manage tickets, not agents (`README.md:3-4`). Community forks exist that add Claude Code, Gemini and other CLIs (for example `cskwork/oh-my-symphony`; fork stars not checked).
- **Known problems:** engineering preview for trusted environments (`README.md:10-11`). Scheduler state is in memory only (`SPEC.md:1692-1704`). It never gives up on a failing issue (below). It has no prompt-injection model.
- **Relevance:** a reference for lifecycle and tracker adapters. Not for security or stall handling: Switchboard is further along there.

**Verified facts, by topic**

- **Lifecycle.**
  - Poll every `polling.interval_ms` (default 30,000; the sample workflow uses 5,000). Each tick: reconcile running issues, validate config, fetch candidates, sort by priority then age, dispatch while slots remain (`SPEC.md:735-752`, `406-408`).
  - Eligibility: active state, not claimed or running, every `required_labels` label, free global and per-state slots (`SPEC.md:754-788`).
  - One workspace per issue, kept across runs and not deleted on success (`SPEC.md:853-866`). The sample `after_create` hook clones the repo (`elixir/WORKFLOW.md:22-27`).
  - Run: up to `agent.max_turns` (default 20) back-to-back Codex turns on one thread while the issue stays active (`SPEC.md:451-454`, `elixir/lib/symphony_elixir/agent_runner.ex:101-130`). After a clean exit the orchestrator schedules a continuation check after 1 s (`orchestrator.ex:208-222`), so there is no total cap on a task's turns.
  - Handoff is a **prompt-driven tracker state change**: the agent moves the ticket to `Human Review` through a tracker tool (`SPEC.md:1310-1322`; `elixir/WORKFLOW.md:107-116`). The "completion bar" is prose in the prompt, not checked by the orchestrator (`WORKFLOW.md:265-273`).
  - **Merge:** a human moves the ticket to `Merging`; then **the agent** runs the `land` skill and squash-merges with `gh pr merge --squash` (`WORKFLOW.md:114`, `249-251`; `.codex/skills/land/SKILL.md:15`, `97-98`).
  - Tracker adapters: Linear, GitHub Issues, Jira Cloud, Asana, GitLab (`elixir/README.md:16-17`). The adapter contract has two required reads, `fetch_issues_by_states` and `fetch_issues_by_ids` (`SPEC.md:1186-1228`).
- **Stall detection.**
  - One signal: time since the last Codex event (`last_codex_timestamp`), or `started_at` if none yet. Checked each tick. Default `codex.stall_timeout_ms` = 300,000 (5 min); `<= 0` turns it off (`SPEC.md:823-829`, `489-491`; `orchestrator.ex:581-657`; `config/schema.ex:195-197`).
  - Separate `turn_timeout_ms` (1 h): the longest silence inside a streaming turn, reset by each event (`SPEC.md:1147-1149`; `codex/app_server.ex:368-399`).
  - No tool-liveness, CPU, git-change or loop signal appears in the spec or `lib/`.
  - **On a stall:** terminate the worker and schedule a retry with exponential backoff (`SPEC.md:722-723`; `orchestrator.ex:624-634`).
  - **Exception:** if the last Codex event was "input required" or "approval required", the issue goes to an in-memory `blocked` map. It stays claimed, is not restarted, and shows in runtime state, the JSON API and the dashboard (`orchestrator.ex:608-623`, `659-701`; `elixir/README.md:33-36`). A restart of Symphony clears it.
  - It does not ask a human anywhere. The only outputs are the dashboard, the JSON API and logs (`SPEC.md:749`, `1390-1411`; a search for notification channels in the spec and README found none).
- **Retry and backoff.**
  - Clean exit: fixed 1,000 ms continuation. Failure: `min(10000 * 2^(attempt-1), max_retry_backoff_ms)`, exponent capped at 10, default max 300,000 (5 min), no jitter (`orchestrator.ex:13-14`, `1232-1243`; `SPEC.md:797-801`; `config/schema.ex:154`).
  - Each retry re-fetches the issue: terminal means clean the workspace and release; not active or not routable means release; otherwise dispatch if a slot is free (`SPEC.md:803-811`).
  - **No attempt cap** (no `max_attempts` or equivalent in `SPEC.md` §8.4 or `orchestrator.ex`). Retry timers are lost on restart (`SPEC.md:1697-1700`).
  - No time, token or cost cap beyond `max_turns` (a search of the spec, orchestrator and schema found none). Token accounting exists for display (`elixir/docs/token_accounting.md`).
- **Hooks.**
  - Four workspace hooks: `after_create`, `before_run`, `after_run`, `before_remove`; one shared `timeout_ms` (default 60,000) (`SPEC.md:903-926`; `config/schema.ex:241`).
  - Fatality is fixed by phase: `after_create` and `before_run` are fatal; `after_run` and `before_remove` are logged and ignored (`SPEC.md:921-926`). It is not configurable per hook.
  - Registered only in the front matter of `WORKFLOW.md`, as shell strings run with `sh -lc` or `bash -lc` in the workspace (`SPEC.md:420-442`, `914-917`). Hooks are "fully trusted configuration" with no sandbox of their own (`SPEC.md:1760-1769`).
  - No agent-facing way to register or change a hook: the agent's only host tools are tracker tools (`SPEC.md:1091-1132`). The spec and `lib/` never mention agent-written CLI hook files (`.codex/hooks.json`, `.claude/settings.json`). **Inference, unverified:** if the orchestrator reads a `WORKFLOW.md` from a repo that agents open PRs against, a merged change reloads on the next poll (`SPEC.md:562-578`).
  - Hot reload is required, with last-known-good on an invalid file (`SPEC.md:562-578`).
  - There are no event hooks (notifications on stall or merge). A sample `before_remove` closes open PRs for the branch (`elixir/lib/mix/tasks/workspace.before_remove.ex:4-9`).
- **Workspace cleanup.**
  - Removed only when the tracker says terminal: on startup (`SPEC.md:841-849`; `orchestrator.ex:1160-1173`), during reconciliation (`orchestrator.ex:421-426`, `554-566`) and at a retry refresh (`orchestrator.ex:1114-1120`). `before_remove` runs first.
  - Path safety: key allows `[A-Za-z0-9._-]` plus a hash suffix; the path must stay under the root; symlinks are resolved (`SPEC.md:937-948`; `elixir/lib/symphony_elixir/path_safety.ex:4-50`). Commit `7cf29df610` (2026-07-20) is titled "Make terminal workspace cleanup safe".
  - No age-based or disk-pressure cleanup found.
- **Tracker credentials.**
  - Tracker tools (`linear_graphql`, `github_api`, `jira_rest`, ...) run in the Symphony host process; the agent gets results, not a token (`SPEC.md:1101-1117`, `1753-1758`; `elixir/README.md:24-28`).
  - Each adapter declares secret env names, and the launch command runs `unset <names>` before `exec codex ...` (`codex/app_server.ex:221-251`). Commit `8001b52e30` (2026-08-12) scrubbed GitHub and GitLab token aliases (#119).
  - Limits: a literal token in `WORKFLOW.md` stays readable by the agent (`SPEC.md:1111-1112`). The project's own sample workflow runs Codex with `shell_environment_policy.inherit=all`, `approval_policy: never` and network on (`elixir/WORKFLOW.md:34-39`), and the agent pushes and merges itself. Only **tracker** tokens are kept away; whether the sample's agent holds GitHub credentials is an inference from `inherit=all`.
- **Injection and sandboxing.**
  - The word "injection" appears nowhere in the spec, READMEs or `lib/` except "injected `linear_graphql` tool".
  - The spec only says implementations "SHOULD NOT assume that tracker data, repository contents, prompt inputs, or tool arguments are fully trustworthy" and lists optional hardening: stricter Codex approval and sandbox, external isolation, filtering which issues dispatch, narrowing tools, minimal credentials (`SPEC.md:1771-1797`).
  - Controls that exist: Codex sandbox pass-through; safer elixir defaults (`approval_policy` rejects sandbox, rules and MCP elicitations; `thread_sandbox: workspace-write`; `elixir/README.md:158-161`); opt-in dispatch by label (`SPEC.md:390-394`; commit `54b456b347`, 2026-06-04). No egress allowlist (only Codex's `networkAccess` on or off, `elixir/README.md:169-171`; a search for egress, allowlist, firewall and proxy found nothing), no fencing of untrusted text, no reviewer isolation.

### 2. Uber, "Designing MCP Gateway: Uber's MCP Management Platform"

- **URL and date:** https://www.uber.com/us/en/blog/designing-mcp-gateway/ , dated **October 1, 2026** on the page (012 says 2026-10-02, probably the post on X; not re-checked). Eight authors (first listed: Alok Srivastava, Principal Engineer). The article is on `www.uber.com/us/en/blog/`, not `eng.uber.com` (whether the old host redirects was not checked). Seen 2026-10-06, fetched and searched as raw page text.
- **Scale (vendor claim):** "over 800 MCP servers and over 5000 tools". A "1,000 tools" and "40% token" figure appears in some search snippets from third-party sites; it is **not on this page** and is unverified.
- **Design points, each checked in the page text:**
  - **Proxy layer:** translates MCP to HTTP, gRPC and TChannel with no change to the back-end services.
  - **Disabled by default:** AutoCrawler registers generated tools "in a disabled-by-default state"; "every MCP server and tool starts in a disabled state and must be explicitly reviewed and enabled by the owning team". Principle: "Discovery doesn't imply exposure."
  - **Change control:** "Every change to the tool description triggers a config change diff, which must be approved by server owners," with rollback "to a previous known version".
  - **Policy:** "Uber's internal Access Control System to apply different charter policies configured on detected caller actors (humans, services, and agents)", set per server with optional per-tool overrides. It is per caller **actor type**; the article never says "role".
  - **Redaction and limits:** out-of-the-box redaction of PII and sensitive data in tool responses; rate limiting is listed with authorisation and redaction as essential capabilities.
  - **Identity:** the gateway relays the caller's user token downstream; for third-party servers it exchanges it for a third-party token.
  - **Discovery on demand:** Omni MCP, one proxy with four tools, `discover_server` (by query intent), `discover_tools`, `get_tool_schema`, `invoke_tool`. Response Projection: the model adds a field listing the nested paths it wants and the gateway trims the response.
  - **CLI-first:** Code Mode through `aifx` (`aifx mcp list`, `search`, `call`): MCP calls go through the gateway with no MCP server installed; agents write output to files and grep it. "Code Mode is now the company default for MCP tool use in coding agents."
- **Audit: not in the article.** A case-insensitive search of the page text finds no "audit", "logging" or "role". Observability appears only as "built-in observability and security". The operator's "audit" point is Switchboard's own design (012), not something Uber describes.
- **Also absent:** prompt injection, sandboxing, treating tool responses as untrusted.
- **Relevance:** the pattern is already the core of 012. Take the registry and change-control details; do not take the trust model (Uber trusts tool responses beyond PII redaction; Switchboard must fence them).

## Comparison

| Topic | What Symphony or Uber does | What Switchboard does | Gap or match |
| --- | --- | --- | --- |
| Intake | Polls Linear, GitHub Issues, Jira, Asana, GitLab; two-read adapter contract (`SPEC.md:1186-1228`) | Linear (M4L); GitHub Issues is 010 (011 mapping) | Match for Linear. Gap for 010: reuse the two-read contract |
| Workspace | One per issue, kept; sanitised key (`SPEC.md:853-886`, `943-948`) | One `sb/<task>` worktree per task (011) | Match |
| Handoff | Agent moves the ticket to `Human Review`; completion bar is prose only (`WORKFLOW.md:265-273`) | Core runs and measures checks, an independent reviewer judges, Core pushes the one PR (011; radar prompt) | Switchboard stronger: enforced, not requested |
| Merge | Human moves ticket to `Merging`, then the agent squash-merges (`land/SKILL.md:97-98`) | Operator merges the one PR (011) | Differs by design. 011's "a human merges" is half true of Symphony |
| Stall signal | One: time since last Codex event, 5 min (`SPEC.md:823-829`) | Last output, last tool call, open tools plus CPU, git change, loop and no-progress rules; 20 min silent, 15 min idle tool, 90 min tool cap (README "Stalls, caps and hooks (M4R)") | M4R ahead. M4R is slower to trip on purpose; Symphony's 5 min probably trips on a quiet long command (inference, not tested) |
| Stall action | Kill, retry with backoff, no cap, no question; "input required" parks as `blocked` (`orchestrator.ex:608-635`) | One restart from a checkpoint, second stall asks (continue / take over / scrap); count in the DB (M4R spec §4) | M4R ahead. Open question: a "parked, waiting for input" state (see Worth adopting 5) |
| Retry and backoff | 1 s continuation; 10 s doubling to 5 min; no jitter; unlimited (`orchestrator.ex:1232-1243`) | No backoff; a human is asked after the second stall (M4R spec §4) | Differs by design. Do not copy unlimited retries |
| Caps | `max_turns` only; no time or cost cap | Per-task minutes, tokens and dollars; reaching a cap asks (README M4R) | M4R ahead |
| Hooks: phases | `after_create`, `before_run` fatal; `after_run`, `before_remove` non-fatal (`SPEC.md:921-926`) | The same defaults, plus `before_publish`, event hooks and a per-hook `fatal` flag (M4R spec §9.2) | Match, M4R a superset. 006's "as in Symphony" holds for the defaults only; per-hook fatality is Switchboard's own |
| Hooks: safety | Shell strings, unsandboxed, fully trusted (`SPEC.md:1760-1769`) | Argv only, sandboxed, operator config only (M4R spec §9.3-9.4) | M4R ahead |
| Agents registering hooks | No tool for it; silent on agent-written CLI hook files | Refused; the guard compares hook files with the base commit before every start (M4R spec §10) | M4R ahead |
| Config change | Hot reload of `WORKFLOW.md`, last-known-good on error (`SPEC.md:562-578`) | Hook and threshold edits need a daemon restart (README M4R, "To fix a failed hook") | Gap (Worth adopting 3) |
| Running work vs tracker | Every tick re-fetch states; terminal stops the run and cleans; non-active stops it (`SPEC.md:831-839`) | Not verified: M4L docs were outside what I was to read | Check first (Worth adopting 4) |
| Cleanup | Terminal-state sweep at start, on reconcile and on retry (`orchestrator.ex:1114-1173`) | `before_remove` hook when a worktree is released (M4R spec §9.2); a start-up sweep is not verified | Unverified |
| Credentials | Tracker tokens stay in the host; env names unset for the child (`app_server.ex:221-251`); the agent still pushes and merges | Core makes every GitHub and Linear call; agents hold none (011, 012) | Switchboard stronger |
| Injection and sandbox | None in the spec; trusted environments only (`README.md:10-11`) | M4S set: egress allowlist, bubblewrap, fenced untrusted text, operator-approved plan (2026-10-05 report) | Switchboard far ahead; take nothing |
| Uber: policy | Charter policies per caller actor type, per server with per-tool overrides; PII redaction | 012: per role and per tool (M4S allowlists), redaction reused | Match. Roles are finer. A server-level default is a small idea |
| Uber: audit | Not described in the article | 012: an audit line per call in the task timeline | Switchboard's own design; keep it, do not cite Uber |
| Uber: discovery | Omni MCP four tools; semantic `discover_server`; Response Projection | 012: `sb-tool list / search / call`; the four verbs for an MCP adapter; projection later | Match |
| Uber: CLI-first | `aifx mcp list / search / call`; output to files; "company default" for coding agents | 012: `sb-tool`; output to `.switchboard/` | Match |
| Uber: change control | Disabled by default; owner-approved config diff; rollback | 012: disabled by default, diff and approve, recorded version | Match. Add a per-run snapshot (Worth adopting 1) |
| Uber: identity | Relays the user token; exchanges for third-party tokens | Core-held credentials only | Match (solo operator needs less) |

## Ways of working and dogmas

- **Symphony's bet:** the repo owns the workflow (`WORKFLOW.md`: prompt, hooks, limits), and the tracker owns the state. It leaves the posture (approval, sandbox) to the deployer and says so (`SPEC.md:31-34`, `1721-1732`). Switchboard keeps the posture in Core instead, which suits an untrusted-input setting.
- **Convergence with Uber:** both keep credentials on the host and make the gateway or orchestrator the only door. Uber's CLI-first approach rests on one vendor post in this report. The 2026-10-05 report cites the same post [41][42]. Independent convergence on "CLI over MCP" was not re-checked here.

## Worth adopting

1. **Snapshot the tool registry per run (012).** Symphony requires tool specs and settings to be "bound to one session snapshot"; a reload applies to future sessions (`SPEC.md:1096-1098`). Uber gates every description change behind an approved diff. 012 says the registry is "read per call". Benefit: a policy or registry edit can never change what a running agent may call, and the audit shows which version a run used. **Size S.**
2. **Tool metadata and fail-fast errors (012).** Each tool states whether it can change external state, its scope and its error behaviour (`SPEC.md:1115-1120`). An unknown tool returns a structured error at once, never a hang (`SPEC.md:1083-1089`, `1113-1114`). Benefit: the operator and reviewer see which tools mutate; a typo cannot become a stall. **Size S.**
3. **Operator-triggered config reload with last-known-good (new small follow-up; 006 is shipped).** Symphony reloads on change and keeps the old config on a bad file (`SPEC.md:562-578`). M4R needs a daemon restart. Benefit: the phone-first operator fixes a hook or threshold without an SSH restart, and a bad edit cannot stop the daemon. Keep M4R's rules: root-owned files, per-task pin for open tasks. **Size S to M.**
4. **Tracker reconciliation (011).** Re-fetch the Linear state for every running task each tick and before any restart; stop a run whose issue was cancelled or moved out of the active states (`SPEC.md:803-811`, `831-839`). Benefit: no spend on work the operator already cancelled. **Size S.** First check whether M4L already does this.
5. **A "parked, waiting for input" outcome (011 or a new follow-up).** Symphony does not restart a run whose last event was an approval or input request; it parks it (`orchestrator.ex:608-623`). M4R has no such cause and treats a quiet waiting tool as `tool_hung` (README: "it likely waits for input or a lock"). Benefit: no pointless restart. **Size S.** Only worth doing if a Switchboard runtime can emit such a request that Core does not auto-deny; that was outside the sections I read, so **unverified**.

Also note for 010: take the adapter contract (two reads) and the rule that a refresh returns full snapshots, not only a state string (`SPEC.md:1227-1228`). Size S, inside 010.

**Not worth copying:** unlimited retries, a 5-minute single-signal stall rule, unsandboxed shell hooks, agent-side merge, repo-owned hooks, Uber's trust in tool responses and its AutoCrawler.

## Candidate follow-ups for Switchboard

| Idea | Evidence it's adopted | Size (S/M/L) | Risk | Suggested follow-up title |
| --- | --- | --- | --- | --- |
| Per-run registry snapshot | Symphony `SPEC.md:1096-1098`; Uber diff-and-approve | S | Low | 012 Next: snapshot the registry at run start |
| Tool metadata (mutating, scope) and fail-fast unknown tool | Symphony `SPEC.md:1083-1120` | S | Low | 012 Next: tool metadata |
| Config reload without restart | Symphony `SPEC.md:562-578` | S to M | Medium: must not let an agent change config | New: operator-triggered reload (after M4R) |
| Tracker reconciliation of running tasks | Symphony `SPEC.md:831-839` | S | Low | 011 Next |
| Park on input request | Symphony `orchestrator.ex:608-623` | S | Low; need unverified | 011 Next (check first) |

## Not verified

- The OpenAI announcement page (403 to me) and the "500% more landed PRs" claim: press report only.
- Symphony star growth over 30 and 90 days; fork or issue trends beyond today's counts.
- Whether Symphony's elixir tests cover stall or blocked behaviour (not read).
- The X thread on "MCP to CLI" quoted in 012, and Uber's "Solving the Identity Crisis for AI Agents" post (not read).
- Whether Switchboard stops a run when its Linear issue changes, and whether it sweeps worktrees on start (M4L files not read).
- Whether any Switchboard runtime can raise an approval or input request that is not auto-denied.
- Whether Symphony's long quiet commands trip its 5-minute rule (inferred from the signal, not tested).

## Sources

1. https://github.com/openai/symphony and https://api.github.com/repos/openai/symphony : identity, stars, forks, licence, issues, releases, commit and contributor counts; seen 2026-10-06.
2. https://github.com/openai/symphony/blob/be10a1b79df723d6d7612b5651c8522704dafb2e/SPEC.md : lifecycle, stall, backoff, hooks, cleanup, credentials, security (line ranges above); seen 2026-10-06.
3. `elixir/README.md`, `elixir/WORKFLOW.md`, `elixir/lib/symphony_elixir/{orchestrator,workspace,agent_runner,path_safety}.ex`, `codex/app_server.ex`, `config/schema.ex`, `.codex/skills/land/SKILL.md` at the same commit: implementation evidence; seen 2026-10-06.
4. https://www.helpnetsecurity.com/2026/04/28/openai-symphony-codex-orchestration-linear/ : release date 2026-04-28 and OpenAI's "500%" claim (vendor claim); seen 2026-10-06.
5. https://www.uber.com/us/en/blog/designing-mcp-gateway/ : Uber design points; dated 2026-10-01; seen 2026-10-06.
6. Switchboard files compared (this branch): `docs/superpowers/followups/{011,012,006}-*.md` and `README.md`; `switchboard/README.md` section "Stalls, caps and hooks (M4R)"; M4R spec §4, §9, §10 (`docs/superpowers/specs/2026-10-05-switchboard-m4r-stall-recovery-design.md`).
7. [2026-10-05 prompt-injection and MCP security report](2026-10-05-prompt-injection-mcp-security.md) : earlier radar on Uber and the M4S controls.
