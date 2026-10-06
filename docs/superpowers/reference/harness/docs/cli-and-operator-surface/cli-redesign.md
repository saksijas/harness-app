# CLI redesign (INFRA-582): a workflow-shaped surface

Status: design for operator review. Nothing here is implemented.
Branch: `feature/infra-582`. Inputs: `src/hermes_orchestrator/cli.py`
(`_parser`, cli.py:578-4520), the modules it dispatches to, the command
cards (`src/hermes_orchestrator/capabilities.py`, `prompts/*.md`), the
runbooks under `docs/operations/`, `docs/reference/cli.md`, and the
INFRA-580 behaviour matrix
(`~/Work/harness/artifacts/agent-orchestration/INFRA-580/cli-matrix.json`,
190 entries with `area` and `mutates` per command).

Every count below was derived by walking the built parser
(`cli._parser()`), not from memory: **147 distinct top-level subparsers
registered under 148 names** (`hermes-command` is an argparse alias of
`harness-command`, cli.py:2290), expanding to **180 leaf commands** once
the nested subparsers (`work`, `scratch-worktree`, `baseline-trial`,
`reviewer-seat`, `command-permit`, `jobs`, `work-graph`, `roles`,
`aggregate-pr`, `verification`) and the positional-action commands
(`candidate <action>`, `orchestrator-workspace <action>`,
`seat-store <action>`, `migration-env <action>`, `account-switch ...`) are
counted individually.

## 0. Summary

| Disposition | Leaf commands (180) | Top-level names (147) |
|---|---|---|
| keep | 22 | 22 |
| merge-into-X | 98 | 70 |
| move-under-repair | 27 | 27 (of which `work-graph` and `channel-trust-confirm` are split with merge) |
| move-to-tools | 29 | 26 |
| delete | 4 | 4 |

The 22 "keep" rows are dominated by installed hook entry points and the
seat protocol (`subagent-gate`, `review-gate`, `stop-callback`,
`cmux-hook`, `harness-command`, `child-start/stop`, ...). Their names are
baked into every seat's installed hook settings (`hook_install.py:142,
160, 264, 271, 353, 487`) and renaming them costs a hook reinstall on
every seat for no operator benefit, so they keep their names and are
hidden from `--help` under a `hook` group. The visible operator/agent
surface after the redesign is **16 nouns and 35 noun-verb commands**
(section 2), plus three hidden groups (`graph` with its 14 unchanged
verbs, `tools`, `hook`).

## 1. Inventory and disposition

Method: `cli._parser()` was walked with a script that records every
subparser, its aliases, its positional and option arguments, and whether
each option is required. Callers were counted by whole-token grep of the
command name across `prompts/`, `config/`, `docs/`, `tests/`,
`src/hermes_orchestrator/` (excluding `cli.py`), the live launchd agents
(`~/Library/LaunchAgents/*.plist`) and the live job table
(`~/Work/hermes-start-lane-recovery/config/jobs.yaml`). Names that are
also ordinary English words (`work`, `status`, `candidate`, `settle`,
`verify`, `daemon`, `reconcile`, `observe`, `explain`, `board`, `tell`,
`env`, `init`, `roles`, `jobs`, `stuck`) are marked `(~)`: their counts
are inflated by prose hits and should be read as "widely referenced",
not as exact caller counts. Prompt citations were verified separately by
intersecting the command-name set with each prompt file (section 5.2).

Live process callers found: the daemon launch agent
`com.<operator>.hermes-orchestrator.plist` runs `runtime-exec --interval 30`
with explicit `--repo-root`/`--state-dir`; `config/jobs.yaml` runs
`token-cost --record`, `token-census`, and `serve-console`, each with
explicit `--repo-root`/`--state-dir` (rendered by
`deploy/launchd.py:403-405, 476-478` and `jobs_migration`).

Disposition vocabulary: **keep** (name unchanged), **merge-into-X**
(behaviour survives under the named target; old name becomes an alias),
**move-under-repair** (behaviour survives as a `repair <thing>` branch
driven by `stuck`'s diagnosis; old name becomes an alias),
**move-to-tools** (research/deploy/admin tooling under a hidden `tools`
group; old name becomes an alias), **delete** (no replacement; alias
prints the reason for one release).

| # | Current command | Disposition | Target | Reason | Callers (P prompts / C config / D docs / T tests / S src / J launchd+jobs) |
|---|---|---|---|---|---|
| 1 | `init` | merge-into | system on | first-time state.db creation is the first `on`; cli.py:27737 already special-cases it | D12 T53 S8 (~) |
| 2 | `queue-add` | merge-into | issue add | one admission verb; `work add` and `queue-add` differ only in Linear-vs-explicit source | P2 D13 T12 S7 |
| 3 | `work add` | merge-into | issue add | same as queue-add | P6 C4 D172 T158 S157 (~) |
| 4 | `work park` | merge-into | issue park | noun rename only | P6 C4 D172 T158 S157 (~) |
| 5 | `work unpark` | merge-into | issue unpark | noun rename only | P6 C4 D172 T158 S157 (~) |
| 6 | `queue-list` | merge-into | board --queue | read-only listing belongs on the board | P2 D5 T7 S2 |
| 7 | `worktree-cleanup` | move-under-repair | repair worktree | reclaim of stale issue worktrees is a recovery sweep | D13 T5 S2 |
| 8 | `scratch-worktree add` | move-to-tools | tools scratch-worktree add | Builder convenience, not an operator workflow; name kept under tools | P6 D12 T10 S8 |
| 9 | `scratch-worktree remove` | move-to-tools | tools scratch-worktree remove | as above | P6 D12 T10 S8 |
| 10 | `artifact-dir` | merge-into | explain issue --artifact-dir | pure path lookup, read-only | P6 D3 T6 S3 |
| 11 | `duo-check` | move-to-tools | tools duo-check | research/liveness probe (matrix: Builder/Merger liveness probe) | D8 T5 S4 |
| 12 | `baseline-manifest-check` | move-to-tools | tools baseline manifest-check | research tooling (INFRA-305 native-vs-harness baseline) | D2 T1 |
| 13 | `baseline-fingerprint` | move-to-tools | tools baseline fingerprint | research tooling | D2 T2 S1 |
| 14 | `baseline-fingerprint-import` | move-to-tools | tools baseline fingerprint-import | research tooling | D2 T1 |
| 15 | `baseline-scorecard` | move-to-tools | tools baseline scorecard | research tooling | D3 T2 |
| 16 | `baseline-trial record` | move-to-tools | tools baseline trial record | research tooling | D2 T1 |
| 17 | `baseline-trial summary` | move-to-tools | tools baseline trial summary | research tooling | D2 T1 |
| 18 | `baseline-trial pairs` | move-to-tools | tools baseline trial pairs | research tooling | D2 T1 |
| 19 | `target-issue` | merge-into | issue claim | the routine claim; keeps --branch/--lane/--assignment-kind | P6 D27 T20 S16 (~) |
| 20 | `unwind-harness-followup` | move-under-repair | repair assignment | single-incident unwind of a harness follow-up | D2 T1 |
| 21 | `issue-requeue` | merge-into | issue requeue | noun rename; refusal codes (requeue_*) unchanged | D3 T2 S3 |
| 22 | `target-issue-ack` | keep | hook: target-issue-ack | seat-side protocol ack (Claude Code hook path); hidden from --help | D4 T5 S2 |
| 23 | `assignment-link-residual` | move-under-repair | repair assignment | orphan-link repair (issue_targeting.repair_residual_same_scope_link_in) | D2 T1 |
| 24 | `queue-complete` | delete | — | superseded by `settle` (composed successor); 4 tests, 2 prompt mentions move to `issue complete` | P2 D14 T4 S5 |
| 25 | `completion-dispose` | merge-into | issue complete --disposition | residual disposition is the second half of completion; refusal clears (5) re-rendered | D13 T9 S7 |
| 26 | `settle` | merge-into | issue complete | the canonical completion entry (dry-run kept) | P4 D71 T76 S55 (~) |
| 27 | `status` | merge-into | system status | one status command | P6 C4 D164 T229 S159 (~) |
| 28 | `system-wind-down` | merge-into | system off | noun-verb rename; --force kept | P1 D4 T4 S1 |
| 29 | `system-status` | merge-into | system status | duplicate of status | P2 D3 T2 S2 |
| 30 | `system-resume` | merge-into | system on | noun-verb rename | P1 D8 T8 S8 |
| 31 | `observe` | merge-into | system status --watch | read-only sampling is a status mode | P2 C1 D21 T69 S53 (~) |
| 32 | `reconcile` | merge-into | system daemon --once / repair lane | plain tick = daemon --once (exists); --bind-issue-lane/--bind-issue-branch/--linear are repairs | P5 C1 D104 T76 S72 (~) |
| 33 | `daemon` | merge-into | system daemon | launchd entry stays reachable via alias until deploy re-render | P3 C7 D146 T125 S100 J1 (~) |
| 34 | `dashboard` | merge-into | board --detail | two renderings of the same board | D54 T32 S55 (~) |
| 35 | `cmux-focus` | delete | — | 1 test, 2 docs, cmux UX only; `seat brief --focus` covers the need | D2 T1 S1 |
| 36 | `orchestrator-workspace` | merge-into | seat start --role coordinator / repair seat | ensure/smoke = start; focus/adopt-binding = repair seat | P1 C2 D10 T8 S11 |
| 37 | `candidate-ready` | merge-into | issue submit | candidate-ready is the older spelling of candidate submit (INFRA-275 notes) | D30 T16 S5 (~) |
| 38 | `candidate` | merge-into | issue submit | `candidate submit <issue>`; --correction kept | P7 C6 D252 T177 S178 (~) |
| 39 | `merger-turn` | merge-into | merge settle --turn | one settlement entry for the Reviewer/Merger | D10 T5 S5 |
| 40 | `review-hold` | merge-into | review hold | noun-verb rename | P2 D4 T2 S2 |
| 41 | `review-resume` | merge-into | review resume | noun-verb rename | P2 D5 T2 S1 |
| 42 | `review-reassess` | merge-into | review resume --reassess | same lifecycle step with a successor event | P2 D3 T3 S2 |
| 43 | `review-hold-revision` | merge-into | explain review | read-only | P2 D3 T1 S2 |
| 44 | `submit-review` | merge-into | review submit | noun-verb rename | P4 D29 T27 S19 (~) |
| 45 | `advance-review` | merge-into | review submit --advance | advance is submit for a queued candidate | P2 D5 T4 S5 |
| 46 | `advance-review-status` | merge-into | explain review | read-only; 0 tests | D3 S1 |
| 47 | `reviewer-fix` | merge-into | review fix | noun-verb rename; review-gate keeps recognising the alias | P2 D29 T13 S15 (~) |
| 48 | `merge-settle` | merge-into | merge settle | noun-verb rename | D30 T19 S7 (~) |
| 49 | `ci-settle` | merge-into | merge settle --ci | same settlement family | D11 T4 S7 |
| 50 | `post-merge-ab-retry` | merge-into | merge settle --ab-retry | post-merge follow-on | D2 T1 S3 |
| 51 | `ci-repair-merged` | merge-into | merge ci-repair merged | one ci-repair group | P2 D9 T13 S8 |
| 52 | `ci-repair-begin` | merge-into | merge ci-repair begin | one ci-repair group | D6 T2 S2 |
| 53 | `ci-repair-abandon` | merge-into | merge ci-repair abandon | one ci-repair group | D4 T2 S1 |
| 54 | `ci-repair-escalate` | merge-into | merge ci-repair escalate | one ci-repair group; refusal clears (3) re-rendered | P2 D7 T11 S8 |
| 55 | `ci-failure-regroup` | merge-into | merge ci-repair regroup | one ci-repair group | D2 T1 |
| 56 | `merge-reconcile` | move-under-repair | repair merge | post-merge settlement recovery (refusal settlement_failed_after_merge) | D15 T6 S6 |
| 57 | `integration-reconcile` | move-under-repair | repair merge | integration-branch recovery | P2 D7 T4 S4 |
| 58 | `rework-lease-reconcile` | move-under-repair | repair merge | lease recovery after rework | D10 T2 S1 |
| 59 | `verdict-skew-recover` | move-under-repair | repair verdict | single-incident (docs/operations/verdict-skew-recover.md) | D9 T1 |
| 60 | `verdict-recover` | move-under-repair | repair verdict | single-incident | D3 T1 S2 |
| 61 | `review-attest-administrative` | move-under-repair | repair verdict | administrative attestation is a recovery | D2 T1 |
| 62 | `merger-channel-reconcile` | move-under-repair | repair channel | channel recovery for the Merger | P1 D4 T1 S2 |
| 63 | `candidate-withdraw` | merge-into | review withdraw | withdrawal is a review-side act on a submitted candidate | P2 D18 T10 S8 |
| 64 | `worktree-relocate` | move-under-repair | repair worktree | one-time relocation after worktree_root changes | D7 T4 S4 |
| 65 | `subagent-gate` | keep | hook: subagent-gate | installed PreToolUse hook (hook_install.py:142); hidden | D12 T11 S4 |
| 66 | `review-gate` | keep | hook: review-gate | installed hook (hook_install.py:271); hidden | D7 T3 S2 |
| 67 | `checkout-guard` | keep | hook: checkout-guard | installed hook (hook_install.py:264); hidden | D2 T5 S2 |
| 68 | `resume-gate` | keep | hook: resume-gate | installed hook (hook_install.py:160); hidden | D2 T6 S1 |
| 69 | `first-turn-gate` | keep | hook: first-turn-gate | installed hook; hidden | D2 T2 S2 |
| 70 | `remote-auth-init` | move-to-tools | tools deploy remote-auth-init | deployment provisioning | D8 T2 S2 |
| 71 | `harness-command` | keep | harness-command (alias hermes-command) | the JSON intent gateway; 12 refusal clears and every MCP path use it; hidden | D5 T1 S1 |
| 72 | `child-start` | keep | hook: child-start | seat child accounting called by hooks; hidden | D5 T11 S4 |
| 73 | `child-stop` | keep | hook: child-stop | as above (3 refusal clears) | D15 T11 S7 |
| 74 | `runtime-activate` | merge-into | topology apply --runtime | activation is applying the runtime half of topology | C1 D21 T10 S7 |
| 75 | `config-adopt` | merge-into | topology apply --config | adoption is applying the config half | D9 T2 S4 |
| 76 | `env` | keep | env | the resolution probe; must keep working when settings fail to load (cli.py:16558) | P6 C1 D42 T80 S47 J1 (~) |
| 77 | `runtime-exec` | merge-into | system daemon --exec | launchd ProgramArguments name it; alias kept until deploy re-render | D3 T2 S2 J1 |
| 78 | `hooks-install` | merge-into | hook install | noun-verb rename | D11 T9 S6 |
| 79 | `mcp-keychain-exec` | keep | hook: mcp-keychain-exec | exec wrapper referenced from mcp.yaml; hidden | C1 D2 T1 S1 |
| 80 | `stop-callback` | keep | hook: stop-callback | installed Stop hook (hook_install.py:487); hidden | D3 T9 S3 |
| 81 | `cmux-hook` | keep | hook: cmux-hook | installed event adapter (hook_install.py:353); hidden | D3 T3 S2 |
| 82 | `hooks-verify` | merge-into | hook verify | noun-verb rename | D6 T5 S3 |
| 83 | `claude-launch` | keep | hook: claude-launch | seat launch shim; hidden | D5 T5 S8 |
| 84 | `provider-probe` | move-to-tools | tools provider-probe | credential/route diagnostics | D13 T3 S3 |
| 85 | `credential-renewal` | move-to-tools | tools credential-renewal | scheduled credential job | C1 D6 T2 S3 |
| 86 | `account-switch` | merge-into | seat move-account (begin/resume/abandon/retire-preserved); tools account (verify-account/audit-stores/refresh-mirror) | the workflow absorbs the four routine verbs; admin verbs go to tools | C1 D19 T12 S11 |
| 87 | `seat-store` | move-to-tools | tools seat-store reseed | seat-private credential layout admin | C1 D9 T5 S7 |
| 88 | `claude-shell-init` | keep | hook: claude-shell-init | shell init sourced by seats; hidden | C1 D5 T1 S3 |
| 89 | `intake-poll` | keep | hook: intake-poll | hook-side poll; hidden | P1 D15 T6 S5 |
| 90 | `lead-instruct` | merge-into | seat brief | one instruction verb for a seat | P2 D7 T4 S5 |
| 91 | `tell` | merge-into | seat brief --seat | same as lead-instruct with alias resolution | P2 D28 T29 S51 (~) |
| 92 | `seat-state` | merge-into | explain seat | read-only | P2 D3 T3 S3 |
| 93 | `intake-signal` | keep | hook: intake-signal | hook-side; hidden | D5 T2 S5 |
| 94 | `intake-fetch` | merge-into | packet fetch | agent protocol verb | P2 D5 T4 S1 |
| 95 | `intake-ack` | merge-into | packet ack | agent protocol verb | P2 D16 T6 S9 |
| 96 | `packet-fetch` | merge-into | packet fetch | Merger spelling of the same fetch | P2 D12 T14 S10 |
| 97 | `review-context` | merge-into | explain seat --session | read-only seat context | P2 D14 T3 S3 |
| 98 | `reviewer-seat register` | merge-into | seat start --role reviewer | one start verb per role | D23 T25 S18 |
| 99 | `reviewer-seat bind` | merge-into | seat start --role reviewer --bind | binding is part of start | D23 T25 S18 |
| 100 | `reviewer-seat rotate` | merge-into | seat rotate --role reviewer | one rotate verb | D23 T25 S18 |
| 101 | `command-permit run` | keep | hook: command-permit run | host-wide serialization wrapper; hidden | D7 T2 S3 |
| 102 | `command-permit holder` | merge-into | system status --permits | read-only | D7 T2 S3 |
| 103 | `command-permit report` | merge-into | system status --permits | read-only | D7 T2 S3 |
| 104 | `work-context` | merge-into | explain seat --session | read-only seat context | P4 D27 T15 S13 |
| 105 | `orientation` | merge-into | explain seat --session --orientation | read-only | P2 D22 T4 S7 |
| 106 | `explain` | keep | explain | gains subjects seat, review, pr | P6 D17 T18 S23 (~) |
| 107 | `board` | keep | board | gains --queue/--seats/--detail | P3 D10 T13 S14 (~) |
| 108 | `jobs migrate-launchd` | move-to-tools | tools jobs migrate-launchd | one-time migration tool | C1 D22 T13 S18 J1 (~) |
| 109 | `token-cost` | move-to-tools | tools token-cost | jobs.yaml job; alias kept until jobs.yaml is rewritten | C1 D9 T2 S3 J1 |
| 110 | `token-census` | move-to-tools | tools token-census | jobs.yaml job | C1 D4 T1 S2 J1 |
| 111 | `stray-report` | merge-into | system status --strays | read-only | D2 T2 S2 |
| 112 | `stuck` | keep | stuck | the diagnosis feed `repair` consumes | P6 D34 T41 S33 (~) |
| 113 | `work-graph show` | merge-into | graph show | noun rename only (14 verbs unchanged) | P2 D41 T28 S25 |
| 114 | `work-graph inspect` | merge-into | graph inspect | noun rename | P2 D41 T28 S25 |
| 115 | `work-graph import` | merge-into | graph import | noun rename | P2 D41 T28 S25 |
| 116 | `work-graph upsert-node` | merge-into | graph upsert-node | noun rename | P2 D41 T28 S25 |
| 117 | `work-graph upsert-edge` | merge-into | graph upsert-edge | noun rename | P2 D41 T28 S25 |
| 118 | `work-graph remove-edge` | merge-into | graph remove-edge | noun rename | P2 D41 T28 S25 |
| 119 | `work-graph linear-sync` | merge-into | graph linear-sync | noun rename | P2 D41 T28 S25 |
| 120 | `work-graph bind` | merge-into | graph bind | noun rename | P2 D41 T28 S25 |
| 121 | `work-graph drift` | merge-into | graph drift | noun rename | P2 D41 T28 S25 |
| 122 | `work-graph reconcile` | merge-into | graph reconcile | noun rename | P2 D41 T28 S25 |
| 123 | `work-graph linear-reconcile` | merge-into | graph linear-reconcile | noun rename | P2 D41 T28 S25 |
| 124 | `work-graph set-state` | merge-into | graph set-state | noun rename | P2 D41 T28 S25 |
| 125 | `work-graph repair-worktree-identities` | move-under-repair | repair worktree --identities | one-time INFRA-371 repair | P2 D41 T28 S25 |
| 126 | `work-graph return-scope` | merge-into | graph return-scope | noun rename | P2 D41 T28 S25 |
| 127 | `outcome-consume` | keep | hook: outcome-consume | hook-side; hidden | D2 T1 |
| 128 | `roles validate` | merge-into | topology apply --plan | plan = validate + diff, zero writes | P2 C4 D52 T54 S53 (~) |
| 129 | `roles status` | merge-into | system status --roles | read-only | P2 C4 D52 T54 S53 (~) |
| 130 | `host-pressure` | merge-into | system status --host [--wait] | read-only | D5 T3 S3 |
| 131 | `aggregate-pr open` | merge-into | merge aggregate open | one aggregate group (11 verbs unchanged) | P2 D20 T13 S15 |
| 132 | `aggregate-pr designate` | merge-into | merge aggregate designate |  | P2 D20 T13 S15 |
| 133 | `aggregate-pr redesignate` | merge-into | merge aggregate redesignate |  | P2 D20 T13 S15 |
| 134 | `aggregate-pr release` | merge-into | merge aggregate release |  | P2 D20 T13 S15 |
| 135 | `aggregate-pr stack` | merge-into | merge aggregate stack |  | P2 D20 T13 S15 |
| 136 | `aggregate-pr prepare` | merge-into | merge aggregate prepare |  | P2 D20 T13 S15 |
| 137 | `aggregate-pr finalize` | merge-into | merge aggregate finalize |  | P2 D20 T13 S15 |
| 138 | `aggregate-pr land` | merge-into | merge aggregate land |  | P2 D20 T13 S15 |
| 139 | `aggregate-pr integrate` | merge-into | merge aggregate integrate |  | P2 D20 T13 S15 |
| 140 | `aggregate-pr exclude` | merge-into | merge aggregate exclude |  | P2 D20 T13 S15 |
| 141 | `aggregate-pr reconcile` | merge-into | merge aggregate reconcile | (a reconcile, but on the aggregate lifecycle, so stays with the group) | P2 D20 T13 S15 |
| 142 | `wake-pending-reconcile` | move-under-repair | repair wake | single-incident (INFRA-316) | D4 T1 |
| 143 | `wake-stall-completed-turn` | move-under-repair | repair wake | single-incident (INFRA-317) | D4 T1 S1 |
| 144 | `wake-reconcile-terminal-turn` | move-under-repair | repair wake | single-incident (INFRA-320); 0 tests | D3 |
| 145 | `wake-legacy-requeue` | delete | — | one-time INFRA-314 legacy migration; delete once `stuck` shows no legacy wakes | D5 T1 |
| 146 | `wake-deliver-administrative` | move-under-repair | repair wake --administrative | administrative delivery is a recovery (docs/operations/administrative-wake-delivery.md) | D11 T4 S4 |
| 147 | `assignment-hold` | merge-into | issue claim --hold | operator hold on an assignment | D2 T3 |
| 148 | `assignment-supersede` | merge-into | issue claim --supersede | re-claim with a new instruction | D6 T3 S3 |
| 149 | `channel-trust-capture` | move-under-repair | repair channel | 0 tests; trust capture is part of seat start / repair | D4 |
| 150 | `channel-trust-confirm` | merge-into | seat start (internal step) / repair channel | confirm is a step of start; standalone use is a repair | D6 T2 S2 |
| 151 | `channel-trust-recover` | move-under-repair | repair channel | single-incident | D3 T1 |
| 152 | `rotate-lead` | merge-into | seat rotate | the resumable rotation step; 4 refusal clears re-rendered | D35 T12 S15 |
| 153 | `request-rotation` | merge-into | seat relaunch-fresh (step 1) | absorbed by the workflow | D5 T2 S2 |
| 154 | `failed-launch-reseat` | move-under-repair | repair seat | single-incident (INFRA-302) | D5 T2 S1 |
| 155 | `failed-launch-residue-reconcile` | move-under-repair | repair seat --residue | residue sweep | D2 T1 |
| 156 | `lane-intent` | merge-into | seat start --intent | intent is an input to start | D5 T4 S3 |
| 157 | `start-lane` | merge-into | seat start; --release -> seat retire --lane review | the seating verb | P1 D35 T21 S24 |
| 158 | `restart-stalled-lead` | move-under-repair | repair seat | docs/operations/restart-stalled-lead.md; the archetypal repair | D14 T10 S12 |
| 159 | `adopt-hooks` | move-under-repair | repair seat --hooks | single-incident | D13 T9 S10 |
| 160 | `rehome-lead` | move-under-repair | repair seat --rehome | single-incident | D7 T4 S5 |
| 161 | `restore-channel` | move-under-repair | repair channel | single-incident (INFRA-303) | D15 T11 S13 |
| 162 | `builder-seats` | merge-into | board --seats | read-only | D3 S1 |
| 163 | `builder-seat-retire` | merge-into | seat retire | noun-verb rename | D3 S2 |
| 164 | `sol-task-reconcile` | move-under-repair | repair task | single-incident | D5 T1 S1 |
| 165 | `sol-task-retire` | move-under-repair | repair task --retire | single-incident | D4 T1 S1 |
| 166 | `project-decommission` | move-to-tools | tools project-decommission | rare, guarded, multi-flag | D3 T3 S2 |
| 167 | `project-decommission-recover` | move-under-repair | repair project | recovery half of decommission | D1 T1 S1 |
| 168 | `submit-handoff` | merge-into | seat relaunch-fresh --submit-handoff | the incumbent's half of relaunch-fresh | P1 D10 T3 S5 |
| 169 | `decision-import` | delete | — | 0 tests, 0 src callers, 1 doc; receipt import superseded by hermes-command apply_operator_decision | D1 T1 |
| 170 | `deploy-render` | move-to-tools | tools deploy render | deployment tooling | D12 T1 S2 |
| 171 | `deploy-install` | move-to-tools | tools deploy install | deployment tooling | D16 T4 S4 |
| 172 | `deploy-uninstall` | move-to-tools | tools deploy uninstall | deployment tooling | D7 T1 S1 |
| 173 | `deploy-status` | move-to-tools | tools deploy status | deployment tooling | D8 T1 S1 |
| 174 | `deploy-serve-enable` | move-to-tools | tools deploy serve-enable | deployment tooling | D6 T1 S1 |
| 175 | `serve-console` | move-to-tools | tools serve-console | jobs.yaml console child; alias kept until jobs.yaml is rewritten | C1 D10 T8 S4 J1 |
| 176 | `photon-gateway` | move-to-tools | tools photon-gateway | long-running gateway process | D4 T7 S3 |
| 177 | `migration-env` | move-to-tools | tools migration-env | Docker-backed migration rehearsal | D3 T2 S1 |
| 178 | `verify` | move-to-tools | tools verify | verification receipt runner (Builder-typed; alias kept) | P4 D41 T40 S43 (~) |
| 179 | `verify-check` | move-to-tools | tools verify --check | receipt check | D4 T1 S2 |
| 180 | `verification baseline` | move-to-tools | tools verify --baseline | baseline evidence lookup | P3 C1 D72 T105 S49 (~) |

## 2. Target surface

Sixteen nouns. R = read-only (zero writes, per the matrix's `read-only`
class); W = writes durable state and/or external effects. Every command
takes the implicit config resolution of section 4 and a `--json` flag;
none takes `--repo-root`/`--state-dir` as a requirement (both remain
accepted as optional overrides). Workflow commands (marked WF) are
section 3.

### issue (7)

| Command | Arguments | R/W | From |
|---|---|---|---|
| `issue add` | `<issue_id>` or `--title` ; `--project` `--priority` `[--operator-instruction] [--after] [--parent] [--roadmap-node] [--completion]` | W | queue-add, work add |
| `issue claim` | `<issue_id> --project --seat <alias\|cell> [--instruction] [--lane development\|harness] [--branch] [--assignment-kind] [--hold\|--supersede --reason]` | W | target-issue, assignment-hold, assignment-supersede |
| `issue park` | `<issue_id> --reason` | W | work park |
| `issue unpark` | `<issue_id>` | W | work unpark |
| `issue complete` | `<issue_id> --evidence [--decided-by] [--superseded-by] [--disposition same_scope\|new_scope\|obsolete ...follow-up flags] [--dry-run]` | W | settle, completion-dispose, queue-complete |
| `issue requeue` | `<issue_id> --project` | W | issue-requeue |
| `issue submit` | `<issue_id> [--correction <id>] [--verified CMD=RESULT ...]` | W | candidate submit, candidate-ready |

### seat (6)

| Command | Arguments | R/W | From |
|---|---|---|---|
| `seat start` (WF: seat a project) | `--project [--role lead\|reviewer\|coordinator\|harness] [--lane development\|review\|harness] [--issues A,B,...] [--branch-for ISSUE=BRANCH ...] [--brief FILE] [--intent] [--bind] [--wait-seconds]` | W | start-lane, lane-intent, reviewer-seat register/bind, orchestrator-workspace ensure/smoke, channel-trust-confirm, lead-instruct (as the brief step) |
| `seat relaunch-fresh` (WF) | `--seat <alias\|cell> [--kind session\|account] [--reason] [--submit-handoff FILE] [--resume] [--abandon --by --reason] [--wait-seconds]` | W | request-rotation, submit-handoff, rotate-lead |
| `seat rotate` | `--seat <alias\|cell> [--role lead\|reviewer] [--expected-generation]` | W | rotate-lead, reviewer-seat rotate |
| `seat move-account` (WF) | `--seat <alias\|cell> --to <alias> [--kind seat\|canonical] [--resume] [--abandon --by --reason] [--by]` | W | account-switch begin/resume/abandon/retire-preserved |
| `seat retire` | `--seat <alias\|cell\|--workspace --session> [--lane review] [--reason]` | W | builder-seat-retire, start-lane --release |
| `seat brief` | `--seat <alias\|cell> (--text\|--file) [--key] [--wait-ack SECONDS] [--focus] [--list-pending]` | W | lead-instruct, tell |

### review (5) and merge (3)

| Command | Arguments | R/W | From |
|---|---|---|---|
| `review submit` | `--project --issue --event --candidate-sha --thread --generation --verdict [--failed-check] [--advance]` | W | submit-review, advance-review |
| `review hold` | `--project --event --candidate-sha --thread --generation --before-event --verdict --reason` | W | review-hold |
| `review resume` | `--project --event --candidate-sha --thread --generation [--reassess --successor-event --expected-revision --reason]` | W | review-resume, review-reassess |
| `review fix` | `--project --issue --submitted --message --verify CMD` | W | reviewer-fix |
| `review withdraw` | `--project --issue --sha --lease --reason [--event] [--writer-ref] [--writer-generation] [--restored-head] [--correction] [--before-registration]` | W | candidate-withdraw |
| `merge settle` | `--project [--review] [--wait-seconds] [--ci] [--turn] [--ab-retry --merge-sha]` | W | merge-settle, ci-settle, merger-turn, post-merge-ab-retry |
| `merge aggregate <verb>` | verbs open, designate, redesignate, release, stack, prepare, finalize, land, integrate, exclude, reconcile with their current flags | W | aggregate-pr * (11) |
| `merge ci-repair <verb>` | verbs begin, abandon, escalate, merged, regroup with their current flags | W | ci-repair-*, ci-failure-regroup |

### system (5) and topology (1)

| Command | Arguments | R/W | From |
|---|---|---|---|
| `system status` | `[--watch SECONDS] [--roles] [--permits [--class]] [--host [--wait]] [--strays]` | R | status, system-status, observe, roles status, command-permit holder/report, host-pressure, stray-report |
| `system off` | `--reason [--actor] [--force]` | W | system-wind-down |
| `system clean` (WF) | `--reason [--project] [--force] [--dry-run] [--by]` | W | new (composes section 3.3) |
| `system on` | `--reason [--actor] [--init]` | W | system-resume, init |
| `system daemon` | `[--once] [--interval] [--exec]` | W | daemon, runtime-exec, reconcile (plain tick) |
| `topology apply` | `[--plan] [--runtime [--merge-sha]] [--config --runtime-sha --generation [--path]] [--recover] [--file] [--projects-file]` | W (`--plan`: R) | runtime-activate, config-adopt, roles validate |

### repair (1)

| Command | Arguments | R/W | From |
|---|---|---|---|
| `repair [<thing>] [<identity>]` | things: `wake`, `verdict`, `merge`, `channel`, `seat`, `task`, `assignment`, `worktree`, `project`, `lane`; `[--project] [--issue] [--seat] [--apply] [--administrative] [--residue] [--hooks] [--rehome] [--retire] [--identities] [--reason]` | R without `--apply`; W with `--apply` | the 27 move-under-repair rows |

`repair` with no `<thing>` reads `explain.stuck_items` (explain.py:2111)
for the scope and lists every item whose `StuckItem.clear`
(explain.py:2044-2070) is a supported recovery, grouped by thing. With
`--apply` it runs each clear in-process through `main`, in stuck order,
stopping at the first refusal (typed code returned unchanged). Without
`--apply` it is a plan: zero writes, exit 0, `"applied": []`. An item
whose `operator_only` is set (explain.py:2067) is never applied; it is
reported with `operator_clear`. A thing named explicitly runs only that
branch's recovery for the given identity, still requiring `--apply` to
write.

### explain / board / progress / stuck / env (5)

| Command | Arguments | R/W | From |
|---|---|---|---|
| `explain <subject> <id>` | subjects `issue` (with `--artifact-dir`), `job`, `seat` (`--session`, `--orientation`, `--since-cursor`, `--budget-tokens`), `review` (`--event`, `--candidate-sha`), `pr` | R | explain, artifact-dir, seat-state, work-context, orientation, review-context, review-hold-revision, advance-review-status |
| `board` | `[--project] [--queue] [--seats] [--detail]` | R | board, dashboard, queue-list, builder-seats |
| `progress` (WF: check PR progress) | `--project (--pr N \| --branch B \| --issue ID) [--since SHA]` | R | new (composes section 3.5) |
| `stuck` | `[--project]` | R | stuck |
| `env` | `[--json]` | R | env |

### packet (2)

| Command | Arguments | R/W | From |
|---|---|---|---|
| `packet fetch` | `--session --packet [--offer]` | R | intake-fetch, packet-fetch |
| `packet ack` | `--session --packet --offer` | W | intake-ack |

### Hidden groups (not counted)

- `graph <verb>`: the 14 `work-graph` verbs, unchanged except the noun
  (`repair-worktree-identities` moves to `repair worktree --identities`).
- `tools <name>`: the 29 move-to-tools rows, names unchanged under the
  group (`tools baseline ...`, `tools deploy ...`, `tools verify`,
  `tools token-cost`, ...).
- `hook <name>`: the installed hook and protocol entry points, names
  unchanged (`hook subagent-gate` is accepted, and the bare old name
  keeps working permanently, since installed settings spell it).

## 3. Workflow commands

Each workflow is one command, one JSON report, resumable and
idempotent. The report shape is shared:

```json
{"workflow": "seat move-account", "key": "<idempotency key>", "replay": false,
 "steps": [{"step": "begin", "state": "done|skipped|refused", "receipt": {...}}],
 "refusal": null | {"code": "...", "clear": "..."}, "next": "<command or null>"}
```

Per `docs/review-contract.md` section 1, each workflow states its entry
point, state change, identity checks, retry/recovery and refusal
behaviour; per section 2 the e2e scenarios cover normal success,
replay, stale input, interrupted external action, competing mutation and
the follow-on transition.

### 3.1 `seat move-account`

Entry point: a new `workflows/seat_move_account.py` calling
`account_switch.main` (account_switch.py:11755) sub-verbs in-process, not
via shell. Composition:

1. Resolve `--seat` to `(cell_id, session_id, worker_generation,
   source_alias)` with the alias resolver `tell`/`seat-state` use
   (refusals `seat_alias_unknown`, `seat_alias_ambiguous`).
2. `open_switch_for_cell(database, cell_id)` (account_switch.py:1155). If
   an open switch exists and targets `--to`, go to step 5 (resume). If it
   targets another alias, refuse `switch_in_progress` unless
   `--abandon`, in which case `abandon --switch-id --by --reason`, then
   continue. This is the "stale switch left by the refused attempt" from
   26 Sep.
3. `begin --cell-id --session-id --worker-generation --source-alias
   --destination-alias --destination-kind`.
4. On `preserved_credential_conflict` (account_switch.py, 8 raise sites):
   `retire-preserved --alias <--to> --by --reason`, then `begin` once
   more. Any other begin refusal is returned as-is.
5. `resume --switch-id` until the outcome `phase` is adopted (the
   receipt fields, account_switch.py:11740-11753). On
   `credential_write_pending` wait and retry within `--wait-seconds`.
6. Proof: today the operator types a prompt into the pane. The workflow
   runs `seat brief --seat --text "account switched" --wait-ack` and
   records the ack as the proof step; if no ack arrives the report's
   `next` is the brief command (open question 7.1).

Refusal codes: pass-through of `AccountSwitchRefused` codes
(`identity_mismatch`, `source_credential_unavailable`,
`seat_store_changed`, `preserved_credential_conflict` (only if
retire-preserved itself refuses), `destination_unknown_alias`,
`destination_store_unavailable`, `grant_revoked`, `stale_phase`,
`rollback_pending`, `not_adopted`, `rotation_in_progress`,
`renewal_in_progress`, `same_account`, `token_expiring_soon`, ...) plus
`seat_alias_unknown`, `seat_alias_ambiguous`, `switch_in_progress`.
Zero writes on every refusal except the journaled abandon in step 2
(named, so permitted by contract section 1).

Replay: the idempotency key is the open switch row for the cell
(`_open_switches_on`, account_switch.py:1088). A second run finds it,
skips `begin`, resumes, and reports `replay: true` with the same
`switch_id`; `AccountSwitchOutcome.replay` (account_switch.py:628) is
surfaced per step. Interrupted between begin and resume: the next run
resumes from durable phase (`stale_phase` guards a phase the ledger has
already moved past). Competing mutation: `begin` fences on
`worker_generation`; a rotation in flight refuses `rotation_in_progress`.

### 3.2 `seat relaunch-fresh`

Entry point: `workflows/seat_relaunch_fresh.py` composing
`_request_rotation` (cli.py:26004), `HandoffService`
(handoffs.py:153: `request` :183, `submit` :210, `acknowledge` :294),
`recover_retired_handoff` (handoff_recovery.py:38) and
`LeadRotation.rotate` (lead_rotation.py:496) / `resume_on_submission`
(:1201), then channel-trust confirmation.

1. Resolve `--seat` to `cell_id`/`session_id`; read `rotation_kind`
   (lead_rotation.py:485).
2. `request-rotation --cell --kind --session --reason` (rotation_queue
   admission; `--kind` is `session` or `account`, cli.py:3892).
3. Handoff: if `--submit-handoff FILE` is given, submit it as the
   incumbent does today (`_submit_handoff`, cli.py:26089, validated by
   `validate_handoff_identity`/`require_current_head`, handoffs.py:486,
   519). Otherwise derive one from durable facts with
   `derived_handoff_document` (handoffs.py:600) and mark the report
   `handoff: derived`. A `HandoffStale` (handoffs.py:109) refreshes via
   `refresh_handoff_head` (:555) once, then refuses.
4. `rotate-lead --cell` (cli.py:28395), which today already recovers a
   retired handoff first (`recover_retired_handoff`).
5. Replace the manual channel dialog: run the `channel-trust-confirm
   --cell --wait-seconds` step in-process and, when the replacement's
   first-turn permit is granted, mark `first_turn: granted`.
6. `--abandon`: `remove_cell_from_queue_in` (lead_rotation.py:103) plus
   retiring the pending handoff, journaled with `--by --reason`. This is
   the missing "no abandon path when stuck".

Refusals: `seat_alias_*`, `rotation_in_progress` (a different rotation
kind is queued), `switch_in_progress` (an account switch fences the
cell; the codes above are already emitted by the underlying services),
`handoff_stale`, `handoff_rejected`, `SeatBindingRetired`
(lead_rotation.py:269) as `seat_binding_retired`, and the rotation
refusals rendered today by `seat_remedies.rotate_command`
(seat_remedies.py:83). Zero writes on refusal except the queued rotation
request, which is the workflow's own durable intent.

Replay: the rotation_queue row is the key; a re-run resumes at the
recorded phase (`resume_on_submission`) and reports `replay: true`.
Interrupted after `rotate` but before trust confirmation: the re-run
skips to step 5. Competing mutation: two concurrent runs contend on the
rotation_queue CAS; the loser refuses `rotation_in_progress`.

### 3.3 `system clean`

Entry point: `workflows/system_clean.py`. The 26 Sep sequence, mapped to
service methods; steps marked **new** have no service method today (the
operator ran SQL) and are the real work of this slice.

| Step | Service call | Idempotent when |
|---|---|---|
| 1 wind down | `request_wind_down` / `advance_wind_down` / `force_stop` (system_winddown.py:588, 655, 778); refuses `force_requires_process_registry` (cli.py:32460) | `current_system_state` (:253) already stopped |
| 2 revoke permits | **new** `CommandPermits.revoke_all(reason)` on command_permits.py:387 (today: SQL) | no live permit rows |
| 3 daemon sweep | `processes.expire_dead()` and `find_orphans()` (system_winddown.py:307-309 protocol) | nothing dead |
| 4 rotation queue / continuations | `remove_cell_from_queue_in` per cell (lead_rotation.py:103); **new** continuation retire method (today: SQL) | queue empty |
| 5 close claims | **new** `close_claims(project, reason)` in the claims store; replaces the `work park` x7 + SQL + `work unpark` x7 dance (park refused `work_park_live_work`, which is why SQL was used) | no open claims |
| 6 retire packets | `hermes-command retire_packet` intent per reserved packet (hermes_tools) | none reserved |
| 7 ack wakes | `hermes-command ack_wake` per pending wake | none pending |
| 8 release review lane | `start-lane --release` path (`_start_review_lane`, cli.py:11959) | lane already released |
| 9 retire bindings | **new** binding-retire method on the seat binding store (today: SQL; `builder_seat_retire` does a per-seat version, builder_seats.py:722) | no live bindings |
| 10 resume | `request_resume` (system_winddown.py:961) unless `--no-resume` | already running |

Refusals: `force_requires_process_registry`; **new**
`clean_requires_wind_down` (state not stopped and `--force` absent);
**new** `live_claim_active` (a claim whose process lease is alive: names
the pid, zero writes); `project_paused`/`project_archived`
(project_pauses.py:35) for `--project`. `--dry-run` prints the same
report with counts and `applied: []`, zero writes. Every write step is
skipped when its precondition already holds, so the report on a clean
system is all `skipped`.

Replay: keyed on the wind-down journal entry (`_journal`,
system_winddown.py:568); a second run finds the state stopped and every
step's precondition satisfied, so it is a no-op with `replay: true`.
Interrupted mid-sequence: the next run resumes at the first step whose
precondition fails. Competing mutation: the daemon tick is fenced by the
wind-down state (`execution_allowed`, :287).

### 3.4 `seat start` (seat a project)

Entry point: `_start_lane` (cli.py:11894) per lane, then
`compose_issue_target` (issue_targeting.py:1241) per issue, then the
brief.

1. `start-lane --project --lane development` and `--lane review` (refuses a
   duplicate `(project_key, lane_role)` live row, cli.py:11904).
2. For each `--issues` entry: `target-issue <id> --project --cell
   --session --instruction [--branch]` with the branch from
   `--branch-for`. A composed target that is already active is reported
   `skipped` (`composed_target_issue_is_stale`, issue_targeting.py:874),
   not refused.
3. Folders: the "workspace-group add" step is a cmux verb, not this
   CLI's; the workflow calls the cmux adapter (`cmux_surfaces`) to add
   the project folders to the seat's workspace group (open question 7.3).
4. Brief: `seat brief --file` (lead-instruct) for the lead; for the
   Reviewer the typed first prompt becomes `seat brief --text` with
   `--wait-ack`.

Refusals: start-lane's own (`release_requires_review_lane`, lane
duplicates, `harness_run_not_permitted`), `IssueTargetingRefused`
(issue_targeting.py:175) codes per issue, `seat_alias_*`. Partial
success is reported per issue; the command exits 1 if any step
refused, with `next` naming the first refused step's clear.

Replay: every step is state-conditioned (live lane, active target,
delivered brief keyed by `--key`), so the re-run is a no-op report.

### 3.5 `progress`

Read-only. Composes: `git log --first-parent <base>..<head>` through
`git.py` on the project checkout; `CircleCiClient.pipelines_for_sha`
(circleci.py:332) then `workflows_for_pipeline`/`jobs_for_workflow` for
the branch head; the board entry for the issue (`explain.board`); and
the seat pane titles from `cmux_surfaces` for the project's live seats.
Sources that fail (no CircleCI token, cmux absent) degrade to
`"source": "unavailable"` rather than refusing; the only refusals are
`unknown_pr`/`unknown_branch`. No idempotency concerns.

## 4. Config resolution

### Today

- `_parser` declares `--repo-root` with `default=Path.cwd()` and an
  optional `--state-dir` (cli.py:583-584). `load_settings(repo_root,
  state_dir)` (config.py:1648) reads `config/*.yaml` under that root
  and defaults `state_dir` to `~/.local/share/hermes-orchestrator`
  (config.py:1927-1931). A second copy of that default lives in
  `_intake_state_dir` (cli.py:16461).
- `load_settings` refuses a project whose `repo_path` is a linked
  worktree (`.git` is a file), config.py:1793-1802. That is why running
  the launcher from an issue worktree needs `--repo-root` pointing at the
  primary config checkout (memory note: `launcher-needs-repo-root-from-
  worktree`).
- `env` (cli.py:16558) is the one command that already resolves without
  `load_settings`: it takes the state dir, reads the installed launcher
  `<state_dir>/bin/hermes-orchestrator` (`stable_launcher_for`,
  db.py:1929; `stable_launcher_path`, hook_install.py:1221) and extracts
  its `PROJECT="..."` line (`_launcher_config_root`, cli.py:16486;
  rendered by `deploy/launchd.py:276-278`). `jobs migrate-launchd`
  already refuses unless `--repo-root` equals that root
  (`jobs_config_root_unproven`, jobs_migration.py:132).
- The reported failure: `account-switch resume` without `--repo-root`
  forwards `settings.repo_root` (cli.py:27718-27727), which defaulted to
  the cwd; `config/accounts.yaml` is loaded under that root
  (profiles.py:310) and the alias lookup fails with `unknown canonical
  account alias` (profiles.py:349). The same defect applies to every
  command: `Path.cwd()` is the wrong anchor whenever the cwd is not the
  config checkout.
- `_reexec_before_activation_window` (cli.py:27260) runs before argparse
  and needs the state dir too; it parses the flags itself.

### Proposed rule (one function, `paths.resolve(argv) -> ResolvedPaths`)

1. Explicit `--state-dir` / `--repo-root` if given (accepted before or
   after the subcommand; both become optional overrides).
2. `HARNESS_STATE_DIR` / `HARNESS_CONFIG_ROOT`, falling back to the
   `HERMES_` spellings (`command_names.ENV_PREFIX`/`LEGACY_ENV_PREFIX`).
3. State dir default `~/.local/share/hermes-orchestrator` (the one
   existing default, defined once).
4. Config root = the installed launcher's `PROJECT=` line for that state
   dir (`_launcher_config_root`), which is by construction the root the
   daemon and every launchd job run with.
5. Only if the launcher is absent (a fresh host, a disposable
   `--state-dir` in tests): the cwd, provided it holds
   `config/projects.yaml` and is not a linked worktree; else refuse
   `config_root_unresolved` with clear `env` (one line, exit
   `SETTINGS_LOAD_REFUSED_EXIT`).

`load_settings` keeps its linked-worktree refusal for the configured
`repo_path` (that check is about projects, not the CLI anchor). The
launchd plist and `jobs.yaml` entries continue to pass explicit flags
and are unaffected; `deploy/launchd.py:403-405, 476-478` may stop
rendering them in a later release. `env` keeps its own path (it must
answer when settings are unloadable). `_reexec_before_activation_window`
and the lazy hook gates (`subagent-gate`, cli.py:27381) call the same
resolver.

### The test

`tests/e2e/test_config_resolution.py` (INFRA-580 harness: `E2EHarness`
on `feature/infra-580`, `tests/e2e/harness.py:248`; note its `run_cli`
(:496) prepends `--repo-root`/`--state-dir`, so this test needs a
`run_cli(..., resolve=True)` variant that prepends nothing and instead
sets `HOME` to a temp dir holding an installed launcher whose
`PROJECT=` is the harness repo root, with cwd an unrelated empty
directory):

- Parametrised over every leaf of `cli._parser()` (the same walk
  `tests/test_capability_cards.py` performs), each invoked with `--json`
  and synthesised values for its required options. Assertion: stderr
  never contains `settings_load_refused` or `config_root_unresolved`,
  and any refusal is a code from `refusals.REFUSALS`. Commands slated
  for deletion are excluded (issue: no e2e for deletions).
- `env --json` reports `config_root` equal to the harness repo root.
- Regression for the reported defect: `seat move-account --resume` (and
  the alias `account-switch resume`) from an unrelated cwd does not
  fail with `unknown canonical account alias`.
- Each scenario writes its `*.e2e.json` artifact.

## 5. Aliases and migration

### 5.1 Alias layer

A new `command_aliases.py` holds `ALIASES: dict[str, Translator]`
mapping every old top-level name (all 148) to an argv rewrite (new
prefix plus any renamed options). `_main` rewrites argv before
`_parser().parse_args`, prints one stderr line
`deprecated: 'rotate-lead' is now 'seat rotate' (alias removed in the
next release)` and continues. Deleted names print `removed:
'queue-complete'; use 'issue complete'` and exit 2.
Hook entry points are exempt from the notice (their callers are
installed settings, not people). A test asserts that every one of the
148 names still parses to a handler. The aliases are removed in the
release after the redesign ships (section 6, slice 8).

### 5.2 What else spells the old names

- **Refusal clears.** All 125 `refusals.REFUSALS` entries render a clear
  through `_cmd` (refusals.py:77); 33 distinct command spellings appear
  (`explain issue` 16, `hermes-command --json` 12, `account-switch
  resume` 6, `jobs migrate-launchd` 6, `completion-dispose` 5,
  `candidate submit` 5, `account-switch verify-account` 5, `rotate-lead`
  4, `board` 4, ...). They are rewritten in the same slice as the noun
  they name, and `tests/test_refusals*` assert each clear parses.
- **Command cards.** Generated from `CAPABILITIES` in
  `capabilities.py` into `prompts/claude-lead.md`, `claude-merger.md`,
  `codex-merger.md`, `claude-coordinator.md`, `hermes-orchestrator.md`,
  `claude-harness.md` (`CARD_TARGETS`). The table's `command` fields
  change to the new spellings and `python -m
  hermes_orchestrator.capabilities --write` regenerates;
  `tests/test_capability_cards.py` fails CI on drift.
- **Role contracts.** The prompt bodies cite, by verified intersection:
  coordinator 28 commands (`target-issue`, `tell`, `lead-instruct`,
  `settle`, `system-wind-down/resume`, `work-graph`, ...); lead 13
  (`candidate`, `intake-fetch/ack`, `submit-handoff`, `target-issue`,
  ...); merger/codex-merger 19 each (`aggregate-pr`, `ci-repair-*`,
  `review-*`, `reviewer-fix`, `candidate-withdraw`, ...); harness 11.
  `docs/infra-304-contract-delivery.md` describes the delivery; the
  bodies are edited by hand in slice 7.
- **Runbooks.** `docs/reference/cli.md` is regenerated;
  `docs/operations/*.md` (19 files, notably `restart-stalled-lead.md`,
  `verdict-skew-recover.md`, `administrative-wake-delivery.md`,
  `channel-trust.md`, `config-adoption.md`, `role-runtime-switch.md`,
  `candidate-queue.md`) gain a "now: `repair seat`" line at the top and
  their command blocks are rewritten; `docs/README.md` index updated.
- **launchd and jobs.** `com.<operator>.hermes-orchestrator.plist` invokes
  `runtime-exec`; `config/jobs.yaml` invokes `token-cost`,
  `token-census`, `serve-console`. All four keep working through the
  alias layer for one release; `jobs migrate-launchd` (tools) learns to
  rewrite the entries to `tools token-cost` etc., and `deploy render`
  emits `system daemon --exec` in the next deploy. The `PROJECT=`
  bootstrap line is unchanged.
- **Memory notes** in the operator's memory index that name old
  commands (`candidate-ready`, `start-lane --release`, `rotate-lead`,
  `target-issue`) are updated by the operator, not by this change.

## 6. Implementation slices

E2E-first per `AGENTS.md` on `feature/infra-580` ("Highly prefer E2E
tests as the sole testing mechanism"; harness in `tests/e2e/`, each
scenario writes a deterministic `*.e2e.json`). INFRA-580's scenarios
target the new spellings once slice 2 lands.

| # | Slice | Files | Tests (e2e) | Risks |
|---|---|---|---|---|
| 1 | Config resolution | new `paths.py`; `cli.py:578-585` (flags optional), `:16461` (`_intake_state_dir` -> resolver), `:27260` (re-exec), `:27381` (gate DB), `:27718` (account-switch forwarding); `config.py:1927` (single default) | `test_config_resolution.py` (section 4); `env` parity | The daemon and jobs pass explicit flags, so no behaviour change there; risk is a command that silently picked the cwd before and now resolves to the launcher root (a cwd that was itself a config checkout: covered by rule 5 only when no launcher exists, so document it) |
| 2 | Alias layer + noun skeleton | new `command_aliases.py`; `cli.py` parser: register nouns, move existing `add_parser` blocks under them, hide `hook`/`tools`/`graph`; `refusals.py` clears; `capabilities.py` table + `--write` | `test_aliases.py` (148 names parse; deprecation line; deleted names exit 2); regenerated cards checked by `test_capability_cards.py`; INFRA-580 `test_issue_lifecycle.py` re-spelled | Largest diff by line count but zero behaviour change; the review-gate matcher (`hook_install.py:271-304`) must recognise `review fix` as well as `reviewer-fix` |
| 3 | `repair` | new `repair.py` over `explain.stuck_items` + in-process `main`; branches for wake/verdict/merge/channel/seat/task/assignment/worktree/project/lane wired to the 27 existing handlers | scenarios: plan-only zero writes (db diff empty); `--apply` on a stalled lead runs `restart-stalled-lead`'s path; operator-only item never applied; first refusal stops | The existing recovery handlers own their identity checks; `repair` must not add write paths of its own, only sequence |
| 4 | `seat move-account`, `seat relaunch-fresh` | new `workflows/seat_move_account.py`, `workflows/seat_relaunch_fresh.py`; `account_switch.py` main reused; `lead_rotation`, `handoffs`, `handoff_recovery`, `channel_trust` composed | per contract section 2: success, replay, stale generation, interrupted between begin and resume, competing rotation, follow-on (seat brief after switch) | The proof step (7.1) and derived handoff (7.2) are operator decisions; account-switch fakes exist in `tests/test_account_switch*.py` and are reused at the boundary |
| 5 | `system clean` | new `workflows/system_clean.py`; **new** service methods: `CommandPermits.revoke_all`, continuation retire, claims `close_claims`, binding retire (four SQL steps from 26 Sep) | dry-run zero writes; full clean on a seeded messy state converges to the 26 Sep end state; replay no-op; `live_claim_active` refusal | The four new service methods each need their own contract rows (identity: lease/claim ids; competing daemon tick fenced by wind-down state) |
| 6 | `seat start`, `progress` | new `workflows/seat_start.py`, `progress.py`; `circleci.py` client reused; cmux workspace-group adapter (7.3) | seat-a-project on a fresh state: two lanes, N targets (one already active -> skipped), brief acked; `progress` with CircleCI faked and with it unavailable | `--branch` targeting had "lease-branch fixes" on 26 Sep (7.4): the workflow must not paper over a targeting refusal |
| 7 | Docs, cards, runbooks, jobs | `prompts/*.md` bodies, `docs/reference/cli.md`, `docs/operations/*.md`, `docs/README.md`, `config/jobs.example.yaml`, `jobs_migration.py` rewrite, `deploy/launchd.py` render | `test_capability_cards.py`; jobs migrate dry-run scenario emits new names | None technical; review load |
| 8 | Remove aliases (next release) | `command_aliases.py` shrinks to hook names; delete the four deleted handlers | alias test flips to "old names exit 2" | Any external script still using old names; the deprecation line in slice 2 is the warning |

Ordering rationale: slice 1 is independent and fixes the reported
defect on its own; slice 2 must land before INFRA-580 writes scenarios
against new names; slices 3-6 are independent of each other and can be
built in parallel worktrees once 2 is merged; 7 trails them; 8 is a
separate release.

## 7. Open questions for the operator

1. **Proof step for move-account.** Today the proof is a prompt typed
   into the pane. Is `seat brief --wait-ack` (a delivered-and-acked
   instruction) an acceptable proof, or must the workflow capture a
   pane screenshot/transcript as evidence?
2. **Derived handoffs.** When the incumbent cannot write a handoff,
   may `seat relaunch-fresh` derive one from durable facts
   (`derived_handoff_document`) and mark it `derived`, or must the
   workflow refuse and wait for the incumbent?
3. **Folder seating.** `workspace-group add` is a cmux verb, not in
   this CLI's parser. Should `seat start` drive cmux for folders, or
   is folder setup left to the operator?
4. **`--branch` and lease-branch fixes.** What exactly was fixed by
   hand on 26 Sep when `target-issue --branch` was used? The workflow
   should refuse with that typed reason rather than repeat the fix.
5. **Count target.** The visible surface is 16 nouns / 35 noun-verb
   commands with `graph` (14 verbs), `tools` (29) and `hook` (22)
   hidden. Is "top-level command count" to be judged on the 16 nouns,
   the 35 verbs, or the 16 + 3 hidden groups?
6. **`repair` default.** Plan-only without `--apply` (zero writes) is
   proposed. Should `repair` ever auto-apply for items that `stuck`
   marks as safe, or is `--apply` always explicit?
7. **Deletions.** Confirm the four: `cmux-focus`, `queue-complete`,
   `wake-legacy-requeue` (after `stuck` shows no legacy wakes),
   `decision-import` (0 callers).
8. **Alias lifetime.** One release is proposed for every alias except
   hook names. The launchd plist and `jobs.yaml` also need a deploy
   re-render; is that acceptable in the same release or should
   `runtime-exec`, `token-cost`, `token-census`, `serve-console` keep
   their names permanently under `tools`?
9. **Reviewer seats.** `reviewer-seat register/bind/rotate` fold into
   `seat start --role reviewer` and `seat rotate --role reviewer`. Is a
   single `seat` noun for lead, reviewer and coordinator seats right,
   given they have different generations and stores?

### 7.1 Operator decisions (2026-09-27)

Approved as recommended:

- **Q6.** `repair` is plan-only. `--apply` is always explicit; nothing auto-applies.
- **Q7.** Delete all four: `cmux-focus`, `queue-complete`, `wake-legacy-requeue` and `decision-import`.
- **Q8.** Aliases last one release. Tool entry points keep their names under `tools`.
- **Q1.** `seat brief --wait-ack` is the proof step for `seat move-account`.
- **Q2.** `seat relaunch-fresh` may derive a handoff from durable facts. It must label the handoff `derived`.
- **Q9.** One `seat` noun covers lead, reviewer and coordinator seats.

Still open: Q3 (cmux folder seating), Q4 (26 Sep `--branch` fixes) and Q5 (count target). None of them blocks slices 1-3.
