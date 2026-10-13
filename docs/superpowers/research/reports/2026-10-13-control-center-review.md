# control-center review

**Reviewed:** 2026-10-13. **Source:** github.com/Jo-Solutions-Engineering/control-center (an agent control tool for a team; read-only review, no code run). **Grade: B.**

Follow-ups taken from it are CC1 to CC11 in the [roadmap](../../followups/README.md).

## Strengths

- Safe shell quoting throughout.
- Deliberate restart recovery: what was in flight is set aside or resumed on purpose, not by accident.
- Race fixes come with tests that reproduce the race.
- Feedback triage is isolated: no tools, no MCP, items fenced as untrusted text.
- Strict types and 153 test files.

## Weaknesses

- **CC11 (a)** Web auth fails open: a request without the edge header is admin, while agents on the same box run with permission checks skipped, so a prompt-injected PR could `curl` the local admin API.
- **CC11 (b)** PR review sessions get none of their untrusted-input isolation.
- **CC11 (c)** Tests default to the production DB, and 37 DB tests silently skip.
- **CC11 (d)** A 3.5k-line god service and free-text job status.
- No CI and no PRs (work lands directly), and a 1,163-line README.

## Where Switchboard is better

- M4S security (egress allowlist, no credentials in workers, Rule of Two) against their skip-permissions agents.
- Typed runtime events against reading a tmux screen.
- Phone answers through Telegram.
- E2E world tests with committed artifacts.

## Ideas taken, and where they went

| ID | Idea | Phase | Value / effort |
| --- | --- | --- | --- |
| CC1 | PR fix-watch: code polls, a cheap model judges only new replies (design for 017) | [2](../../followups/README.md#017--one-correct-pr-watcher-owned-by-core) | high / M |
| CC2 | Spend spare weekly quota (bucket list) | [1](../../followups/README.md#cc2--spend-spare-weekly-quota-bucket-list) | high / S to M |
| CC3 | Error mining over transcripts, with a size-guarded prompt edit | [5](../../followups/README.md#cc3--error-mining) | high / M |
| CC4 | Review pipeline in code (checked list, second pass, post-filter) | [4](../../followups/README.md#cc4--review-pipeline-in-code) | high / M |
| CC5 | Eval method: blind re-runs, contamination check, judged match pairs (into 008) | [3](../../followups/README.md#008--private-evals) | high / M to L |
| CC6 | `send_feedback` tool with isolated triage | [5](../../followups/README.md#cc6--send_feedback-tool-for-agents) | medium to high / S to M |
| CC7 | Capped operator memory | [5](../../followups/README.md#cc7--capped-operator-memory) | medium / M |
| CC8 | Stop hook against "shall I...?" | [4](../../followups/README.md#cc8--stop-hook-no-shall-i) | medium / S |
| CC9 | Delta re-review | [2](../../followups/README.md#cc9--delta-re-review) | medium / S after 017 |
| CC10 | Prompt-cache TTL check | [1](../../followups/README.md#cc10--prompt-cache-ttl-check) | low to medium / S |
| CC11 | Don't repeat their weak spots (audit) | [6](../../followups/README.md#cc11--dont-repeat-control-centers-weak-spots) | S |

Lesson from their eval work (CC5): a wiki injected into the reviewer gave no gain and leaked earlier reviews. Measure before adding context.

## CC10 measured numbers

The idea comes from github.com/kuzyakiev/agents, `claude/skills/1h_subagent_check` (`SKILL.md` and `cache_ttl_analyze.py`). Run on this laptop on 2026-10-13 over 14 days (46,934 calls; 38 main and 922 subagent transcripts):

- A 1-hour prompt-cache TTL costs **+3.5%** in total (1h writes cost 2x; 5m writes cost 1.25x).
- Subagents **+5.8%**: Opus subagents +4.6%, Sonnet +11.3%.
- 264 cache expiries after gaps of 5 to 60 minutes; 63M tokens rewritten.
- **Decision: do not enable `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL=1h`.**
- Caveat: Sonnet 5.5 is missing from the script's price table and was priced as Opus.
