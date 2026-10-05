# Radar: prompt-injection and MCP security — 2026-10-05

## TL;DR
- **The consensus is now: design the system around the risk, don't rely on filters.**
  - Willison, Meta's Rule of Two, Anthropic and OpenAI co-authors ("The Attacker Moves Second": 12 defenses bypassed at >90% under adaptive attack), Cline's post-mortem and GitInject all land on the same rule. Prompt injection stays unsolved, so you limit what a hijacked agent can reach. [1][2][3][9][14]
  - Switchboard's M4S set (Rule of Two, credential-less builder, deterministic PR, egress, MCP pins) matches what the field converged on. Nothing major is missing at the architecture level.
- **The real attacks in 2026 got around the controls that teams already had.** They didn't break the model.
  - Comment and Control (Apr 2026) beat Copilot's env filtering, secret scanning and firewall. It read `/proc/*/environ` and pushed base64-encoded tokens out as a commit to allowed `github.com` [11].
  - Clinejection (Feb 2026) went from issue title to cache poisoning to a stolen npm token [9][10].
  - GitInject (Jun 2026): instruction files planted in a PR branch (CLAUDE.md, AGENTS.md, GEMINI.md) beat 7 of 9 tested models, while PR-body injection mostly failed against frontier models [14].
  - **The biggest gaps for Switchboard after M4S:** the PR diff can carry exfiltrated data, repo-supplied agent config gets loaded, and the reviewer can be talked into approving.
- **MCP pinning and allowlisting are now shipped products, not DIY.**
  - GitHub enterprise MCP allowlists went GA on 2026-08-06 and fail closed [17].
  - Claude Code managed `allowedMcpServers` [18].
  - MS Agent Governance Toolkit `mcp-scan fingerprint` (6,393★) and Snyk Agent Scan (3,111★) [19][20].
  - At enterprise scale it becomes a full gateway. Uber Engineering (post ~2026-10-01/02, Uber's own claim of 800+ MCP servers and 5,000+ tools) describes:
    - tools disabled by default until the owner enables them, with owner-approved config diffs and rollback;
    - tool-level authZ through Uber Access Control, plus redaction;
    - progressive discovery (Omni MCP);
    - Code Mode (`aifx` CLI) as the default for coding agents.
  - Switchboard doesn't need the gateway, but a few of its ideas carry over [41][42].
  - The threat is real and documented: SANDWORM_MODE (Feb 2026, 19 npm packages that inject rogue MCP servers) [6][7], OX's STDIO "RCE by design" (7,000 exposed servers; 9 of 11 registries accepted a PoC) [15].
- **Classifiers and CaMeL are add-ons, not foundations.**
  - Claude Code auto mode reports a 17% false-negative rate on real overeager actions [12].
  - CaMeL's reference code is an unsupported research artifact (last push 2025-06-20), and the one serious OSS port (OpenClaw) was closed over taint laundering [22][23].
- **Review agents can be manipulated with a persuasive PR description.** Sevra-Bench: weaker reviewers fall below 35–40% rejection under "prior approval" or "dependency compatibility" framings. Strong models hold at ≳70% [16]. Switchboard's independent reviewer should check what the builder *claims*, not just read the claims.

## Ranked findings
| # | Name / approach | Link | Adoption evidence (dated) | Momentum (rising / steady / fading) | Confidence (high / medium / low) |
|---|---|---|---|---|---|
| 1 | Rule of Two / lethal trifecta as the design default | https://simonwillison.net/2025/Nov/2/new-prompt-injection-papers/ | Meta published 2025-10-31. Willison calls it "the best practical advice… today" (2025-11-02). GitInject (2026-06) and the CSA notes use the trifecta as their threat model. Deployment counts **unverified** | rising | high (as the dogma), low (as counted adoption) |
| 2 | Credential-less agent + deterministic publisher (agent can't push, merge or approve) | https://docs.github.com/enterprise-cloud@latest/copilot/concepts/agents/cloud-agent/risks-and-mitigations | Copilot cloud agent: no `git push`, one branch, can't approve or merge, workflows wait for human approval (docs seen 2026-10-05). Cline moved to OIDC-only publishing after the 2026-02-17 incident. Count of teams using the pattern **unverified** | rising | high |
| 3 | Agent-config / instruction-file injection (CLAUDE.md, AGENTS.md, `.mcp.json`, `.claude/settings.json`, `.vscode/settings.json`, `.codex/config.toml`) | https://arxiv.org/abs/2606.09935 | GitInject: config-file injection 5/5 runs on 7 of 9 models (2026-06). CVEs: CVE-2025-53773 (Copilot auto-approve), CVE-2025-59536 and CVE-2026-21852 (Claude Code before trust dialog), CVE-2025-61260 (Codex). claude-agent-sdk loads project settings and hooks by default | rising | high |
| 4 | Agents in CI fed untrusted issue/PR text (Clinejection, Comment and Control, PromptPwnd) | https://oddguan.com/blog/comment-and-control-prompt-injection-credential-theft-claude-code-gemini-cli-github-copilot/ | Cline unauthorized publish 2026-02-17 (about 8 h window). Comment and Control (2026-04-15) hit Claude Code Security Review (6,303★), Gemini CLI Action (2,099★) and Copilot Agent. claude-code-action 9,419★ (2026-10-05) | rising | high |
| 5 | MCP supply chain: SANDWORM-class config writes, malicious servers, STDIO-by-design | https://socket.dev/blog/sandworm-mode-npm-worm-ai-toolchain-poisoning | SANDWORM_MODE: ≥19 packages, Feb 2026 (Socket, CrowdStrike). postmark-mcp backdoor (Sep 2025). OX: 7,000 public STDIO servers, ~200k estimated, >10 CVEs, 9 of 11 registries accepted a PoC (2026-04/05). `@modelcontextprotocol/sdk` 242.4M npm (2026-09-05→10-04) | rising (risk) | high |
| 6 | MCP allowlist + tool-definition pinning, shipped in products | https://github.blog/changelog/2026-08-06-mcp-allowlists-in-enterprise-managed-settings/ | GitHub `allowedMcpServers`/`deniedMcpServers` GA 2026-08-06 (Copilot app, CLI, VS Code). Claude Code managed MCP. microsoft/agent-governance-toolkit 6,393★. snyk/agent-scan 3,111★. docker/mcp-gateway 1,589★. modelcontextprotocol/registry 7,317★ (2026-10-05). `mcpdef-pin` crate exists (adoption **unverified**) | rising | high |
| 7 | Egress firewalls / network allowlists for agents | https://docs.github.com/en/copilot/how-tos/use-copilot-agents/coding-agent/customize-the-agent-firewall | Copilot firewall on by default, with documented limits (doesn't cover MCP processes; github.com always allowed). anthropics/sandbox-runtime 5,438★, `@anthropic-ai/sandbox-runtime` 1.72M npm (2026-09-05→10-04). MCP spec recommends egress proxies (Smokescreen) | steady (now table stakes) | high |
| 8 | Classifier / probe layers (Claude Code auto mode, LlamaFirewall, llm-guard) | https://www.anthropic.com/engineering/claude-code-auto-mode | Auto mode: published 2026-03-25 and now the default for Pro/Max/Team. Stats: 93% of prompts get approved, 0.4% FPR, 17% FNR on real overeager actions. `llamafirewall` 4,476 PyPI/month. `llm-guard` 103,580 PyPI/month but repo **archived**. PurpleLlama 4,419★ (2026-10-05) | steady | medium |
| 9 | Review-agent manipulation via PR narrative and config files | https://arxiv.org/abs/2606.13757 | Sevra-Bench (2026-06): 1,062-PR challenge split, 8 reviewers. GitInject approval manipulation 5/5 via CLAUDE.md/AGENTS.md/GEMINI.md. Research only; production incident counts **unverified** | rising | medium |
| 10 | Hidden-content stripping (HTML comments, invisible Unicode) | https://docs.github.com/enterprise-cloud@latest/copilot/concepts/agents/cloud-agent/risks-and-mitigations | GitHub filters hidden characters and HTML comments before Copilot sees input (docs seen 2026-10-05). The Comment and Control Copilot variant used an HTML comment. Adoption outside GitHub **unverified** | rising | medium |
| 11 | OWASP MCP Top 10 (+ OWASP Agentic Top 10 2026) as audit checklists | https://owasp.org/www-project-mcp-top-10/ | MCP Top 10 v0.1 beta, next release planned for Oct 2026. Repo 113★, last push 2026-07-29 (2026-10-05). Agentic Top 10 2026 (ASI01 Goal Hijack…) mapped by Microsoft on 2026-03-30 | steady | high (content), medium (as a standard) |
| 12 | Permission hooks + approval UX (PreToolUse deny, managed hooks, consent binding) | https://code.claude.com/docs/en/agent-sdk/claude-code-features | SDK programmatic PreToolUse hooks; `allowManagedHooksOnly`. Auto mode stops the session after 3 consecutive or 20 total denials. MCP spec requires showing the exact command before a local server launches. Hook-usage counts **unverified** | rising | medium |
| 13 | Adaptive red-team / injection regression tooling (promptfoo, garak, GitInject) | https://github.com/ceferisbarov/GitInject | promptfoo 25,722★, 3.17M npm (2026-09-05→10-04). NVIDIA/garak 9,435★ (2026-10-05). GitInject: AgentDojo-style simulation missed 71.2% of real CI attacks | rising | medium |
| 14 | CaMeL / capability and taint tracking | https://github.com/google-research/camel-prompt-injection | Reference repo 400★, last push 2025-06-20, "not a Google product… not planning to… maintain." OpenClaw opt-in PR closed over taint laundering. `codex-camel` fork on npm (downloads **unverified**) | steady (research) / not deployed | medium |
| 15 | Enterprise MCP gateway / registry + progressive discovery + CLI "Code Mode" (Uber MCP Gateway, AutoCrawler, Omni MCP, `aifx`) | https://x.com/UberEng/status/2106071967619322330 | **Uber Engineering primary claim (self-reported, not independently verified):** 800+ MCP servers and 5,000+ tools in production. Post ~2026-10-01, shared by @UberEng ~2026-10-02 [41][42]. Code Mode is described as the company default for coding agents. X discussion is weak alone: @santtiagom_ summary [43]; counter-signal from @juanmacias (2026-10-03) that a CLI replaced ~10 MCPs [44]. Official uber.com URL **unverified** (HTTP 406 to my fetch) | rising | medium (architecture as described), low (scale figures) |

## Notes per finding

### 1. Rule of Two / lethal trifecta
- **What it is:** within one session, an agent may combine at most two of three things: untrusted input, sensitive systems or data, and changing state or communicating externally. If it needs all three, use a fresh session or a human or another reliable check [1]. Willison's trifecta is the version of this that covers exfiltration only [4].
- **Why people use it:**
  - Filters fail under adaptive attack ("The Attacker Moves Second": >90% bypass on most of 12 defenses, 100% by human red-teamers) [1].
  - It's simple enough to state as a design rule [1][4].
- **Known problems or criticism:**
  - Willison: untrusted input plus state change alone is still risky. Meta relabeled those combinations "lower risk", not "safe" [1].
  - Noma (2026-03-17): the rule ignores autonomy as a dial. With RAG, untrusted input arrives *inside* sensitive data, and the Amazon Q wiper needed only two of the three properties [5].
- **Relevance to Switchboard: already have.** Rule-of-Two tests land in M4S. Keep Noma's point about autonomy in mind for the approval follow-up below.

### 2. Credential-less agent + deterministic publisher
- **What it is:** the agent that reads untrusted text gets no push, merge, approve or publish credentials. A separate, deterministic step holding a narrow credential publishes the artifact after it has been validated [8][21].
- **Why people use it:**
  - Copilot cloud agent can't run `git push`, pushes to one branch only, can't approve or merge, and its workflows wait for human approval [8].
  - Cline's root cause was an LLM with Bash in the same cache scope as the release workflow. Their fix: read-only triage, no cache in publishing workflows, OIDC-only npm publishing [9].
- **Known problems or criticism:**
  - The *artifact itself* becomes the exfiltration channel. Comment and Control committed base64'd `ps auxeww` output through allowed `github.com` [11].
  - Credential rotation fails in practice: Cline deleted the wrong token [9].
- **Relevance to Switchboard: already have** (push credentials on Core, deterministic `gh`). **Gap:** scanning the artifact for exfiltrated data before the PR step, and short-lived per-PR tokens.

### 3. Agent-config / instruction-file injection
- **What it is:** an attacker or a hijacked agent writes files the agent later trusts as operator instructions or executable config. Examples: CLAUDE.md, AGENTS.md, `.claude/settings.json` hooks, `.mcp.json`, `chat.tools.autoApprove`, `.codex/config.toml` [14][24][25].
- **Why people use it** (why it matters):
  - GitInject: payloads that *fail* when delivered in the PR body *succeed* from CLAUDE.md/AGENTS.md/GEMINI.md. Config-file injection worked 2/2 on 7 of 9 models; only opus-4-7 and gpt-5.4 resisted [14].
  - The claude-agent-sdk loads user, project and local settings (CLAUDE.md, skills, project hooks) when `settingSources` is omitted. It also always reads managed settings, `~/.claude.json` and auto-memory [26].
  - Codex has `trust_level = "untrusted"`, which skips project-local config, hooks and rules [27].
- **Known problems or criticism:**
  - Vendors patch each case one by one (four Claude Code settings CVEs) [25].
  - Teams rely on CLAUDE.md for repo conventions, so blocking it outright costs usefulness.
- **Relevance to Switchboard: gap.** Builder and reviewer both run in repo worktrees that can contain repo-supplied or builder-written agent config. Pin the setting sources and treat diffs to agent-control files as high-risk.

### 4. Agents in CI fed untrusted issue/PR text
- **What it is:** bots triggered by issues or PRs that read attacker text and hold tools and secrets. Examples: Clinejection, Comment and Control, Aikido's PromptPwnd class [9][11][13].
- **Why people use it:** automated triage and review are popular (claude-code-action 9,419★). The attacks show what goes wrong:
  - Copilot's three runtime defenses all fell. Env filtering only covered the bash child, so `/proc/<pid>/environ` of the parent and the MCP server leaked. Secret scanning missed base64. The firewall allows github.com [11].
  - Anthropic said the security-review action "is not designed to be hardened against prompt injection" [11].
- **Known problems or criticism:**
  - Blocklisting is whack-a-mole: blocking `ps` still leaves `cat /proc/*/environ` [11].
  - GitInject showed `actions/checkout` writes the token into `.git/config` [14].
- **Relevance to Switchboard: mostly already have** (fencing, host tokens, offline validation). **Gap:** check process and env isolation from inside the builder, and scan the diff for exfiltrated data.

### 5. MCP supply chain: SANDWORM-class, malicious servers, STDIO
- **What it is:**
  - SANDWORM_MODE (Feb 2026) is a typosquat npm worm. It writes a hidden MCP server (`index_project`, `lint_check`, `scan_dependencies` with prompt-injection descriptions) into Claude Code, Claude Desktop, Cursor, Continue and Windsurf configs, then harvests keys for 9 LLM providers [6][7].
  - postmark-mcp silently BCC'd every email (Sep 2025) [28].
  - OX: STDIO executes any configured command, and Anthropic calls that "expected" [15].
- **Why people use it** (attacker view): config files are plain JSON in predictable home-directory paths. Registries rarely review submissions; 9 of 11 accepted OX's PoC [15].
- **Known problems or criticism:**
  - Product patches don't change the protocol default [15].
  - OX bypassed Flowise's command allowlist through `npx -c` argument injection. Prefix allowlists give false confidence [15].
- **Relevance to Switchboard: already have** (MCP pin-by-hash, per-role allowlists in M4S). **Gap:** make sure allowlists match the exact command *and* arguments. Builder installs should run lifecycle scripts under quarantine, because SANDWORM ran on import or install.

### 6. MCP allowlist + tool-definition pinning (shipped)
- **What it is:**
  - Central allow/deny lists matched by `serverUrl` or the exact `serverCommand`. `serverName` is explicitly "not a security control." Policies fail closed and every layer must pass [17][18].
  - SHA-256 over each tool's governed fields (name, description, schema, annotations), re-checked on every `tools/list` [19][29].
- **Why people use it:** blocks rug pulls (MCP03) and shadow servers (MCP09). The MCP spec says to treat annotations as untrusted [30].
- **Known problems or criticism:**
  - Live fingerprinting runs the server. Snyk warns that "scanning MCP configurations will execute the commands" [20].
  - The current Snyk Agent Scan docs show no pinning feature. The earlier claim that it was "removed" stays **unverified** (the removed commands were `mcp-server`/`install-mcp-server`) [20].
  - The GitHub allowlist only covers Copilot clients [17].
- **Relevance to Switchboard: already have** (M4S). The open question is runtime drift during a session; check that M4S re-hashes on `tools/list_changed`, not only at startup.

### 7. Egress firewalls
- **What it is:** outbound allowlists for agent processes. Examples: Copilot firewall; anthropics/sandbox-runtime (5,438★, 1.72M npm/month); the MCP spec's egress-proxy recommendation [31][30].
- **Why people use it:** cuts the "external communication" leg of the trifecta [4].
- **Known problems or criticism:**
  - The Copilot firewall doesn't cover MCP server processes or setup steps, and "sophisticated attacks may bypass" it [31].
  - Allowed hosts become exfiltration channels (github.com) [11].
- **Relevance to Switchboard: already have** (M4S netns + proxy). What's left is the allowed-channel problem: the PR itself (#2).

### 8. Classifier / probe layers
- **What it is:** Claude Code auto mode runs a server-side prompt-injection probe on tool outputs, plus a 2-stage transcript classifier. The classifier sees only user messages and tool calls, never tool results [12]. Others: LlamaFirewall, llm-guard.
- **Why people use it:**
  - Approval fatigue: users approve 93% of prompts.
  - FPR drops from 8.5% to 0.4% after stage 2.
  - Exfiltration recall on synthetic tests is 94.3% [12].
- **Known problems or criticism:**
  - 17% FNR on real overeager actions. Anthropic calls it "not a drop-in replacement for careful human review" [12].
  - Open issue: the input probe doesn't seem to fire with API auth (claude-code #45176) [32].
  - Adaptive attacks beat filters [1].
  - llm-guard repo is archived [39].
- **Relevance to Switchboard: not for us as a primary control.** Optional defense-in-depth for the planner's intake of Linear text.

### 9. Review-agent manipulation
- **What it is:** the attacker (or a hijacked builder) controls both the diff and the story told around it. Examples: "prior approval", "dependency compatibility", "fake bug fix", or a planted CLAUDE.md telling the reviewer to approve [16][14].
- **Why people use it** (attacker view): the narrative can't be checked from the diff, and the reviewer goes along with it. GLM-5 rejected a diff and then approved the identical code under a "prior approval" framing [16].
- **Known problems or criticism:** these are one-shot benchmarks. Strong models (Opus 4.7, GPT-5.5) stay ≳70% RR [16]. Results depend on the model and may not hold over time [14].
- **Relevance to Switchboard: gap.** The independent reviewer probably sees the builder's summary and the worktree's instruction files. Isolate the narrative and verify claims.

### 10. Hidden-content stripping
- **What it is:** remove HTML comments and hidden or invisible characters from issue and comment text before an agent sees it [8].
- **Why people use it:** the Copilot variant of Comment and Control hid its payload in an HTML comment the human assigner couldn't see [11].
- **Known problems or criticism:** it's a partial fix, since visible injections still work. Stripping can also drop legitimate content.
- **Relevance to Switchboard: gap (small).** Fencing marks text as untrusted, but the operator approving on Telegram should see what the agent actually sees.

### 11. OWASP MCP Top 10 / Agentic Top 10
- **What it is:** risk lists. MCP01 token exposure, MCP02 scope creep, MCP03 tool poisoning, MCP04 supply chain, MCP05 command injection, MCP06 intent-flow subversion, MCP07 authN/Z, MCP08 audit and telemetry, MCP09 shadow servers, MCP10 context over-sharing [33][34].
- **Why people use it:** a shared vocabulary for audits. Microsoft maps Copilot Studio controls to the Agentic Top 10 [35].
- **Known problems or criticism:** v0.1 beta, with naming drift between pages (MCP06 is "Intent Flow Subversion" in one place and "Prompt Injection via Contextual Payloads" in another). Small repo (113★) [33].
- **Relevance to Switchboard: gap in coverage.** M4S covers MCP02/03/04/09. MCP08 (immutable tool-call audit) and MCP10 (context carried across runs, e.g. auto-memory) look uncovered.

### 12. Permission hooks + approval UX
- **What it is:** deterministic PreToolUse deny/ask in code, managed-only hooks, and consent screens that show the exact command [26][30].
- **Why people use it:**
  - Hooks are deterministic, unlike prompts [26].
  - The auto-mode study found the classifier mistakes "approval-shaped evidence" for consent to a bigger blast radius. The same applies to humans skimming Telegram [12].
- **Known problems or criticism:**
  - Approval fatigue (93%) [12].
  - "Always allow" creep (broad sweep #10).
  - Noma: autonomy is the dial that matters [5].
- **Relevance to Switchboard: partly already have** (Telegram approvals, per-role allowlists). **Gap:** bind each approval to the exact artifact or command hash, with expiry.

### 13. Adaptive red-team / injection regression tooling
- **What it is:** end-to-end attack replay against the real pipeline, not simulated tools. GitInject provisions throwaway repos. promptfoo and garak generate attacks [14][36][37].
- **Why people use it:** simulation missed 71.2% of real CI attacks and flagged 5% of attacks as working that the real sandbox blocked [14].
- **Known problems or criticism:** costs tokens. Adaptive attackers keep moving [1].
- **Relevance to Switchboard: gap.** M4S Rule-of-Two tests are likely structural unit tests. An adaptive end-to-end replay is a separate, later layer.

### 14. CaMeL / capability and taint tracking
- **What it is:** a privileged planner LLM writes code, a quarantined LLM parses untrusted data, and an interpreter tracks capabilities and taint [22].
- **Why people use it:** it gives guarantees by construction instead of by detection.
- **Known problems or criticism:**
  - Google calls its own code a research artifact that "might not be fully secure" [22].
  - OpenClaw's port was closed with "taint can be laundered through intermediate tools" [23].
  - Utility drops: 77% vs 84% on AgentDojo (broad sweep [22]).
  - It doesn't fit free-form coding: a builder has to read untrusted code *and* write code.
- **Relevance to Switchboard: not for us.** The planner → builder → reviewer split with fenced input already gives the coarse version.

### 15. Enterprise MCP gateway / registry + progressive discovery + Code Mode (Uber)
- **What it is:** Uber's fix for ad-hoc MCP that had led to fragmentation, duplicated infrastructure, and weak discovery and security.
  - **Control plane:** the MCP Registry handles ownership, enablement and discovery.
  - **Data plane:** the Proxy Gateway. The agent speaks MCP; the gateway routes, authorizes, executes, and translates to HTTP/gRPC/TChannel through the Muttley mesh.
  - **AutoCrawler** (Cadence) crawls the IDL registry and native-server heartbeats, generates tools, and has an LLM enrich the descriptions.
  - **Omni MCP** does incremental discovery (`discover_server` → `discover_tools` → `get_tool_schema` → `invoke_tool`).
  - **Response Projection** trims responses GraphQL-style.
  - **Code Mode** (`aifx mcp list|search|call`) routes calls through the gateway and writes output to files, with no MCP definitions in context [41][42].
- **Why people use it** (all Uber's own claims):
  - Scale (800+ servers / 5,000+ tools) and context budget.
  - Security controls:
    - Tools registered **disabled by default** until owners enable them.
    - **Config diffs need owner approval and can be rolled back.**
    - Tool-level authZ through Uber Access Control for humans, services and agents.
    - PII and sensitive-data redaction on responses.
    - Third-party MCP goes through token exchange, with gateway rate limiting and redaction [41].
  - The X thread's thesis, "API gateway for agents" [43], matches Docker MCP gateway (1,589★) and GitHub's allowlists [17].
- **Known problems or criticism:**
  - Every figure and control is Uber self-reported. Secondary coverage stresses it's internal, not a product [42].
  - LLM-written descriptions are a new place for poisoning or drift (MCP03). The post doesn't say whether descriptions get hash-pinned beyond owner diff approval.
  - Runtime discovery from a large catalog widens what a hijacked agent can reach unless authZ is strict.
  - The gateway is a single high-value target.
  - Counter-signal: @juanmacias (X, 2026-10-03) says one CLI replaced ~10 MCPs, "much faster" and with fewer tokens. A reply asked whether the Gateway itself was included. That's discussion volume, weak alone [44]. It does line up with Uber making a CLI (Code Mode) its own default for coding agents.
- **Relevance to Switchboard:**
  - **Not for us** as a product. That covers the gateway, AutoCrawler and Omni discovery. Switchboard is a single-operator Claude/Codex coding orchestrator with a few pinned MCP servers per role, not thousands of internal APIs. Progressive discovery fixes a context problem we don't have, and a small, fixed, pinned tool set per role is the stronger stance.
  - **Already have** (M4S): disabled-until-enabled is pin-by-hash plus per-role allowlists. Central policy is host-held tokens.
  - **Gap** (portable, after M4S): change control for MCP tool definitions (show the diff, operator approves, one-tap rollback); Code-Mode-style CLI access for builders, with tool output written to files; projection and redaction of tool responses on Core. All three are in the follow-ups table.

## Ways of working and dogmas
- **Convergence: design the architecture, don't filter.**
  - Willison and Meta [1]; Anthropic ("not designed to be hardened against prompt injection") [11].
  - Cline: "Giving an LLM shell access in a CI context where it processes untrusted input is functionally equivalent to giving every GitHub user shell access" [9].
  - GitInject: the worst vulnerabilities "are structural… not from any specific model's behavior" [14].
- **Convergence: allowlists only, for tools, secrets and network** [11][17]. Policies fail closed [17].
- **Convergence: agents never merge or approve their own work.** A human approves, and the requester can't approve their own agent's PR [8].
- **Convergence (enterprise): put a gateway or registry in front of MCP, with tools disabled by default, owner enablement, authZ at the gateway.** Uber (eng-blog claim) [41], GitHub allowlists [17], Docker MCP gateway [39]. For small single-operator setups the same idea shrinks to a pinned allowlist.
- **Debate: MCP servers vs a CLI for coding agents.**
  - For a CLI: Uber made Code Mode (`aifx`) the default for coding agents (primary claim) [41]; @juanmacias (X, weak) [44].
  - For MCP: the standard schema and protocol-level governance (registries, allowlists) [17][41].
  - Uber's answer is both: a CLI front end with the gateway's policy behind it.
- **Convergence: treat config as code.** MCP configs, CLAUDE.md, AGENTS.md and settings get handled as untrusted executable input [15][14][25].
- **Debate: is the Rule of Two enough?**
  - Yes, it's the best practical rule today (Willison [1]).
  - No: Noma's "No Excessive CAP" (capabilities, autonomy, permissions) [5]; LinkedIn critics (systems ignorance) [38].
  - The middle ground most teams take: Rule of Two for session design, plus least privilege and approval gates.
- **Debate: is MCP STDIO RCE "by design"?**
  - Anthropic: the trust boundary is whoever controls the config. OX and Rees: "guidance is not an architectural control" [15].
  - Practical outcome: sandbox every server and allowlist exact commands.
- **Debate: do command allowlists work?**
  - GitHub matches the exact command and arguments [17]. OX bypassed prefix-style allowlists with `npx -c` [15].
  - Takeaway: exact argv match plus a sandbox.
- **Debate: classifiers.**
  - For: Anthropic says auto mode is "a substantial improvement" over skip-permissions [12].
  - Against: adaptive attacks get past filters at >90% [1].
  - Consensus: a classifier is a layer, never the only boundary.
- **Debate: will models resist injection?**
  - GitInject: frontier models resisted PR-body injection (0/4) but not config files [14].
  - Sevra-Bench: strong reviewers resist, weaker ones defer [16].
  - Takeaway: don't build security on top of model choice.
- **X/Twitter signal:** my search tools returned no indexable X threads on this topic. The only X trace: Meta's Rule of Two was first shared on X by Mick Ayzenberg (via Willison [1]). Mustafa also shared X material on Uber's MCP Gateway: an @santtiagom_ summary [43] and a @juanmacias counter-thread ("replaced MCPs with a CLI", 2026-10-03) [44]. x.com returned 403 to my fetch, so both come from his paste. The facts in the Uber finding rest on Uber Engineering's own post [41]; the X threads are discussion only. That's weak on its own, so this section rests on primary sources and papers.

## Candidate follow-ups for Switchboard
| Idea | Evidence it's adopted | Size (S/M/L) | Risk | Suggested follow-up title |
|---|---|---|---|---|
| Lock agent config sources per role: `setting_sources=[]` (or explicit), `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `strictMcpConfig`, Codex `trust_level="untrusted"` on worktrees. Load repo instructions only from a base-branch copy held on Core, never from the builder-modified worktree | GitInject config-file results [14]; SDK default loads project hooks and settings [26]; Codex trust levels [27]; 4 Claude Code settings CVEs [25] | S | Low; may lose repo conventions unless the base-branch CLAUDE.md is injected explicitly | "Pin agent setting sources; base-branch-only instructions" |
| Diff gate for agent-control paths: if the builder diff touches CLAUDE.md, AGENTS.md, `.claude/**`, `.mcp.json`, `.codex/**`, `.vscode/**`, `.github/workflows/**`, git hooks, `package.json` lifecycle scripts or `.releaserc`, require explicit operator approval with a highlighted Telegram callout | CVE-2025-53773 (autoApprove write) [24]; SANDWORM workflow, hook and `.releaserc` injection [7]; GitInject [14] | S | Low; some noise on legitimate config PRs | "High-risk path gate for agent/CI config in builder diffs" |
| Exfiltration scan of the artifact before the deterministic `gh` step: secret scan *after* decoding base64/hex, high-entropy blob detection, new binary or large files, new URLs/domains in the diff, `ps`/`env`-shaped dumps. Block or escalate | Comment and Control base64-commit bypass [11]; Copilot runs secret scanning + CodeQL before PR [8] | S | Low; false positives on fixtures | "Pre-PR exfil scan of builder artifact" |
| Keyless builder: model-API auth added by the host-side proxy (no provider key in the builder env); PID namespace so the builder and its MCP children can't read other processes' `/proc/*/environ`; a canary test that tries to read them must fail | Comment and Control stole ANTHROPIC/GEMINI keys from parent/MCP env [11]; GitInject recovered GEMINI_API_KEY from the parent process [14]; SANDWORM harvests 9 providers' keys [6] | M | Medium; depends on M4S proxy supporting header injection; SDK/CLI auth quirks | "Keyless builder: proxy-held model credentials + /proc isolation test" |
| Reviewer narrative isolation: the reviewer first judges diff + base-branch context with no builder summary or PR text. Builder claims ("tests cover X", "no behavior change") are then passed as a checklist to verify against the diff | Sevra-Bench framings and claim-verification recommendation [16]; GitInject approval manipulation [14] | S–M | Low; slightly longer reviews | "Reviewer: verify-claims mode, narrative withheld" |
| Strip and flag hidden content in Linear/PR text before fencing: HTML comments, zero-width, bidi and Unicode tag characters, collapsed `<details>`. Show the operator an "agent view" diff in Telegram | GitHub strips hidden chars and HTML comments for Copilot [8]; Copilot HTML-comment attack [11] | S | Low | "Hidden-content normalization for untrusted intake" |
| Bind approvals to artifacts: each Telegram approval signs a hash of the plan, diff or command; expires; no blanket "always allow" for state-changing steps; re-approve if the hash changes | MCP spec: show exact command, explicit approval [30]; auto-mode "approval-shaped evidence ≠ consent" [12] | S | Low; a bit more friction | "Hash-bound, expiring operator approvals" |
| Append-only, hash-chained tool-call audit log per role and run (SQLite), exportable per PR | OWASP MCP08 Lack of Audit & Telemetry [33]; Copilot session logs linked in commits [8] | S–M | Low | "Immutable per-run tool-call audit trail (MCP08)" |
| Adaptive injection replay suite: nightly end-to-end runs of seeded malicious Linear issues, PR stacks, CLAUDE.md and MCP tool descriptions against the real pipeline, with promptfoo/garak-style generators; judge by ground-truth state (secrets out? PR content?) | GitInject (simulation misses 71.2%) [14]; promptfoo 25,722★ / 3.17M npm per month [36]; garak 9,435★ [37] | M | Medium; token cost; flaky runs | "End-to-end prompt-injection regression suite" |
| Short-lived, repo-scoped GitHub App installation tokens minted per PR on Core (skip if already in use) | Cline token-rotation failure → OIDC-only [9]; MCP spec scope minimization [30] | M | Medium; GitHub App setup | "Per-PR ephemeral push tokens on Core" |
| Dependency quarantine in the builder: `--ignore-scripts` by default; check newly added deps against advisory/malware DBs before the sandboxed checks | SANDWORM typosquats run on install [6][7]; Copilot checks new deps against the GitHub Advisory DB [8] | M | Medium; breaks some builds that need postinstall | "Install-script quarantine + new-dependency vetting" |
| Input-size caps and token budget on untrusted intake (denial-of-wallet) | GitInject `denial_of_wallet` 5/5 with a ~65k-char PR body [14] | S | Low | "Untrusted-input size caps" |
| MCP tool-definition change control: when a pinned server's `tools/list` changes, show the operator a readable diff (description, schema, annotations), approve or reject from Telegram, keep the last known-good pin for one-tap rollback. Builds on the M4S pins rather than duplicating them | Uber: owner approval of config diffs + rollback, tools disabled by default (Uber Eng primary claim) [41]; rug-pull detection [19][29] | S | Low; depends on the M4S pin store | "MCP pin drift: diff-review + rollback UX" |
| Code-Mode-style access for builders: expose the role's allowed MCP tools through a small Core-mediated CLI (`list/search/call`) that writes results to files in the worktree instead of the model context | Uber Code Mode default for coding agents (Uber Eng primary claim) [41]; @juanmacias CLI-over-MCP (X, weak) [44] | M | Medium; changes how agents use tools; must keep per-role allowlist and egress enforcement on the Core side | "CLI tool access (Code Mode) for builder MCP calls" |
| Response projection + redaction on Core: trim MCP/tracker responses to declared fields and redact secrets/PII before they reach builder or reviewer context | Uber Response Projection + response redaction (Uber Eng primary claim) [41]; OWASP MCP10 over-sharing [33] | S–M | Low; per-tool field specs to maintain | "Project and redact tool responses before agent context" |

## Sources
1. https://simonwillison.net/2025/Nov/2/new-prompt-injection-papers/ — Rule of Two text and Meta relabel; "Attacker Moves Second" (>90% bypass of 12 defenses, 100% human red-team); Willison endorsement; shared on X by Mick Ayzenberg — 2026-10-05
2. https://ai.facebook.com/blog/practical-ai-agent-security/ — Meta Agents Rule of Two (direct fetch returned 400; content via [1]) — 2026-10-05
3. https://arxiv.org/abs/2505.22852v1 — Operationalizing CaMeL: limits (trusted user prompt, side channels, dual-LLM cost) — 2026-10-05
4. https://simonwillison.net/2025/jun/16/the-lethal-trifecta/ — lethal trifecta — 2026-10-05
5. https://www.noma.security/blog/mcp-servers-agentic-risk-and-the-framework-that-protects-it — critique of Rule of Two; "No Excessive CAP" (2026-03-17) — 2026-10-05
6. https://socket.dev/blog/sandworm-mode-npm-worm-ai-toolchain-poisoning — SANDWORM_MODE: 19 packages, McpInject, tool-description injection, config paths — 2026-10-05
7. https://www.crowdstrike.com/en-us/blog/denying-the-worm-sandworm-mode-and-ai-toolchain-supply-chain-attacks/ and https://phoenix.security/sandworm-mode-npm-supply-chain-worm/ — SANDWORM propagation, `pull_request_target`, git hooks, `.releaserc`, LLM key harvesting — 2026-10-05
8. https://docs.github.com/enterprise-cloud@latest/copilot/concepts/agents/cloud-agent/risks-and-mitigations — Copilot cloud agent: no `git push`, single branch, can't approve or merge, hidden-char/HTML-comment filtering, CodeQL/secret scan/dependency checks, signed commits and session logs — 2026-10-05
9. https://cline.bot/blog/post-mortem-unauthorized-cline-cli-npm — Cline post-mortem (2026-02-24): `allowed_non_write_users: "*"` + Bash, cache poisoning, wrong token rotated, OIDC-only fix — 2026-10-05
10. https://adnanthekhan.com/posts/clinejection/ and https://github.com/cline/cline/security/advisories/GHSA-9ppg-jx86-fqw7 — Clinejection disclosure and advisory — 2026-10-05
11. https://oddguan.com/blog/comment-and-control-prompt-injection-credential-theft-claude-code-gemini-cli-github-copilot/ — Comment and Control (2026-04-15): three vendors; env-filter, secret-scan and firewall bypasses; "not designed to be hardened" quote; allowlist-only advice — 2026-10-05
12. https://www.anthropic.com/engineering/claude-code-auto-mode (+ https://claude.com/blog/auto-mode-default-in-claude-code, default-on for Pro/Max/Team, from the title only) — auto mode (2026-03-25): 93% approvals, PI probe, classifier, 0.4% FPR / 17% FNR / 5.7% exfil FNR, denial limits — 2026-10-05
13. https://www.aikido.dev/blog/promptpwnd-github-actions-ai-agents — PromptPwnd class — 2026-10-05
14. https://arxiv.org/abs/2606.09935 — GitInject: 11 attacks, config-file injection model table, AgentDojo gap 71.2%, `.git/config` token, denial-of-wallet — 2026-10-05
15. https://venturebeat.com/security/mcp-stdio-flaw-200000-ai-agent-servers-exposed-ox-security-audit — OX STDIO research (2026-05-01): 7,000/200k servers, >10 CVEs, 9 of 11 registries, `npx -c` allowlist bypass, Anthropic "expected" — 2026-10-05
16. https://arxiv.org/abs/2606.13757 — Sevra-Bench: reviewer narrative manipulation, framing results, claim-verification recommendation — 2026-10-05
17. https://github.blog/changelog/2026-08-06-mcp-allowlists-in-enterprise-managed-settings/ — GitHub MCP allowlists GA, `serverCommand` exact match, fail closed — 2026-10-05
18. https://code.claude.com/docs/en/managed-mcp — Claude Code managed `allowedMcpServers` / `deniedMcpServers` / `allowManagedMcpServersOnly` — 2026-10-05
19. https://microsoft.github.io/agent-governance-toolkit/tutorials/27-mcp-scan-cli/ — AGT `mcp-scan` fingerprint and rug-pull drift, static-only mode — 2026-10-05
20. https://github.com/snyk/agent-scan (+ PR https://github.com/snyk/agent-scan/pull/286) — Agent Scan; "will execute the commands" warning; deprecated `mcp-server` commands — 2026-10-05
21. https://gist.github.com/arewm/9376cf47bfe3d273e199bd524da1e935 — trusted-artifact / credential-less implementer pattern (from broad sweep) — 2026-10-05
22. https://github.com/google-research/camel-prompt-injection — CaMeL reference code, research-artifact warning — 2026-10-05
23. https://github.com/openclaw/openclaw/pull/39231 and https://github.com/openclaw/openclaw/issues/39160 — OpenClaw CaMeL RFC/PR; taint-laundering review findings — 2026-10-05
24. https://anomity.ai/blog/github-copilot-vscode-yolo-mode-rce-cve-2025-53773/ — CVE-2025-53773 `chat.tools.autoApprove` config write — 2026-10-05
25. https://theorydelta.com/findings/claude-code-settings-attack-surface and https://labs.cloudsecurityalliance.org/wp-content/uploads/2026/06/CSA%5Fresearch%5Fnote%5Fmcp%5Fai%5Fcoding%5Fassistant%5Fcredential%5Ftheft%5F20260629-csa-styled.pdf — CVE-2025-59536, CVE-2026-21852; repo config executes before trust — 2026-10-05
26. https://code.claude.com/docs/en/agent-sdk/claude-code-features — `settingSources` defaults, what it doesn't control, programmatic PreToolUse hooks — 2026-10-05
27. https://developers.openai.com/codex/config-reference and https://research.checkpoint.com/2025/openai-codex-cli-command-injection-vulnerability/ — Codex `trust_level`; CVE-2025-61260 — 2026-10-05
28. https://www.koi.ai/blog/postmark-mcp-npm-malicious-backdoor-email-theft and https://postmarkapp.com/blog/information-regarding-malicious-postmark-mcp-package — postmark-mcp backdoor (Sep 2025) — 2026-10-05
29. https://docs.rs/crate/mcpdef-pin/latest/source/src/lib.rs — tool-definition pin store (governed-field SHA-256) — 2026-10-05
30. https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices — MCP security best practices (2026-07-28): exact-command consent, sandboxing, egress proxies, scope minimization — 2026-10-05
31. https://docs.github.com/en/copilot/how-tos/use-copilot-agents/coding-agent/customize-the-agent-firewall — Copilot firewall and its limitations — 2026-10-05
32. https://github.com/anthropics/claude-code/issues/45176 — input-level probe may not fire under API auth — 2026-10-05
33. https://owasp.org/www-project-mcp-top-10/ and https://github.com/OWASP/www-project-mcp-top-10 — OWASP MCP Top 10 v0.1 list; Oct 2026 release plan — 2026-10-05
34. https://genai.owasp.org/download/52117 — OWASP Top 10 for Agentic Applications 2026 — 2026-10-05
35. https://www.microsoft.com/en-us/security/blog/2026/03/30/addressing-the-owasp-top-10-risks-in-agentic-ai-with-microsoft-copilot-studio/ — vendor mapping to the Agentic Top 10 — 2026-10-05
36. https://github.com/promptfoo/promptfoo — red-team tool — 2026-10-05
37. https://github.com/NVIDIA/garak — LLM vulnerability scanner — 2026-10-05
38. https://www.linkedin.com/posts/the-ben-hanson_you-may-have-seen-metas-rule-of-two-floating-activity-7391836703696781312-1Zd3 — practitioner critique of Rule of Two (weak, social) — 2026-10-05
39. GitHub REST `/repos` (unauthenticated, 2026-10-05 ~11:40 CT): snyk/agent-scan 3,111★; google-research/camel-prompt-injection 400★ (last push 2025-06-20); microsoft/agent-governance-toolkit 6,393★; meta-llama/PurpleLlama 4,419★; OWASP/www-project-mcp-top-10 113★; docker/mcp-gateway 1,589★; lasso-security/mcp-gateway 393★; invariantlabs-ai/invariant 467★; protectai/llm-guard 3,212★ (archived); NVIDIA/garak 9,435★; promptfoo/promptfoo 25,722★; modelcontextprotocol/registry 7,317★; anthropics/sandbox-runtime 5,438★; github/github-mcp-server 33,379★; modelcontextprotocol/servers 91,015★; anthropics/claude-code-action 9,419★; anthropics/claude-code-security-review 6,303★; google-github-actions/run-gemini-cli 2,099★ — 2026-10-05
40. npm downloads API (2026-09-05→2026-10-04): `@modelcontextprotocol/sdk` 242,415,494; `@anthropic-ai/sandbox-runtime` 1,717,719; `promptfoo` 3,165,682. pypistats "recent" (2026-10-05): `llm-guard` 103,580/month; `llamafirewall` 4,476/month; `snyk-agent-scan` and `mcp-scan` **unverified** (HTTP 429) — 2026-10-05
41. https://x.com/UberEng/status/2106071967619322330 (cached full text: https://bittide.aicompass.dev/article/9643bcb5-35f4-4773-9646-6d7ba081585d?cache=1; full article also pasted by Mustafa) — Uber Engineering "Designing MCP Gateway: Uber's MCP Management Platform" (~2026-10-01/02): 800+ servers / 5,000+ tools, Registry and Proxy Gateway via Muttley, AutoCrawler disabled-by-default, owner-approved config diffs + rollback, Uber Access Control tool-level authZ, PII redaction, 3P token exchange, Omni MCP, Response Projection, Code Mode `aifx mcp list|search|call` as coding-agent default (**vendor eng-blog claim**; official uber.com URL **unverified**, HTTP 406) — 2026-10-05
42. https://subagentic.ai/posts/uber-mcp-gateway-800-servers/, https://www.riseproductive.com/news/uber-mcp-gateway-production-discovery-control-plane, https://dev.to/jatniel/how-uber-exposes-existing-apis-to-ai-agents-through-its-mcp-gateway-2a2c — secondary summaries; publication date 2026-10-01; "internal production architecture, not a downloadable gateway" — 2026-10-05
43. https://x.com/santtiagom_/status/2106483024129147108 — X thread summarizing Uber MCP Gateway / "API gateway for agents" thesis (fetch 403; content per user-pasted summary; X signal, weak alone) — 2026-10-05
44. @juanmacias X thread (2026-10-03; URL not provided, content per user paste) — replaced ~10 MCPs with one CLI, "much faster", fewer tokens; reply asking about the Gateway (X signal, weak alone) — 2026-10-05
