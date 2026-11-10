# 032 Research Scout: weekly studies, rated proposals, the Friday Upgrade digest

**Status:** design, 2026-11-10. **Roadmap:** follow-up 032 (`docs/superpowers/followups/README.md`). **Builds on:** 5a Scout and the Improve page (`improve/scout.py`, `improve/proposals.py`, `web/improve_api.py`), the attention gate (`attention.py`), design B (031: a started proposal and the report's docs PR are composed tasks), and the hand-written reports in `docs/superpowers/research/reports/`.

The operator's decisions in the README are kept as they are. This spec only adds how they are built, and the choices the README leaves open (marked **Decision**).

## 1. Requirement

Every week a dedicated model studies projects similar to Switchboard and queues rated proposals on the Improve page, so Friday can be spent upgrading Switchboard. It researches and proposes only: **it never starts work**. On Friday the operator taps Start on a proposal, which becomes a composed task with its own plan gate (Pair is retired; design B's plan approval is the plan gate).

## 2. Sources (all four, README)

A study target is one row of a new table, `improve_studies` (migration 44). Nothing existing derives it: findings are proposals, not things to study, and the reports directory only knows what was already studied.

| Source | How it arrives | `source` |
|---|---|---|
| Links dropped in chat ("study github.com/x/y") | The orchestrator's new tool `queue_study(url)`, a **user-wake** tool (it runs only on the operator's own message, like `record_gate_result`); also the Improve page's "Study a link" box (`POST /api/improve/studies`). Both call `study.queue`. | `chat` |
| Automatic GitHub discovery | Once a week (the first study tick of the ISO week), Core runs `gh api search/repositories` for each of `improve.study_queries` (default: agent orchestrators, coding-agent UIs, MCP tooling), sorted by stars, and queues at most `improve.study_discover_max` (3) repos **not already studied**. | `discovery` |
| Follow-ups on past reports | A project studied more than `improve.study_followup_days` (60) ago, by this table or by a report's `**Source:** github.com/<owner>/<repo>` header line, is queued again as a follow-up with its old report's path: "what is new since (releases, new ideas)". | `followup` |
| Papers and blogs | A queued link that is not `https://github.com/<owner>/<repo>` is a **web** study: web fetch only. | `chat` (kind `web`) |

"Already studied" = a row of the table in `studied`, or a report whose header names the repo. A link already queued or being studied is not queued twice (a partial unique index on the normalised url while `queued`/`studying`); `queue` reports `queued`, `already queued` or `refused: <why>` and a refusal writes nothing.

Only `https://` links are accepted; a GitHub repo link (`github.com/<owner>/<repo>`, with or without `https://` and `.git`) is normalised to `https://github.com/<owner>/<repo>` in lower case. Any other https link, a GitHub page that is not a repo root included, is a web study. A `javascript:`/`http:` link or one over 300 characters is refused.

## 3. Cadence

- **Studies run Monday to Thursday** (UTC, the week `improve.store.week_of` already counts in), on spare quota: the one shared gate `schedule.may_spend` (the spare-quota window open on the account, no delivery waiting, under the weekly cap). One study at a time, never while a 5a Scout run is pending.
- **Friday: one "Upgrade" digest** through the attention gate, with the ranked list (§7). Studies do not start on Friday to Sunday.
- The job `improve_study` ticks every 10 minutes (like `improve_scout`): collect a finished or overdue study, queue the week's discovery and follow-ups, start the next study when allowed, send Friday's digest.

**Decision:** UTC days. Switchboard has no operator time zone setting; the spend week is already UTC.

## 4. Budget

- `improve.max_usd_per_week` default rises from **5.00 to 20.00** (about 4–5 deep studies). It stays the one cap across all helpers.
- Each study's session carries the SDK hard budget (`RunSpec.max_budget_usd`, ruling R16): `min(improve.study_max_usd (5.00), what is left of the week's cap)`, less what the study already spent. Claude Code stops the run there itself.
- **Stops at the cap:** no study starts once the week's spend plus the estimate (`schedule.STUDY_EST_USD`, 2.00) would cross the cap; a running study is stopped at its own budget or at `improve.study_max_minutes` (45).
- **Carries the rest over:** studies still queued when the cap is reached (or when Thursday ends) stay `queued` and are the first to run next week, oldest first. **Decision:** what carries over is the queue, not dollars: an unspent week does not raise next week's cap. Carrying dollars would let one week spend over the cap, which "stops at the cap" rules out.

## 5. Each study

### 5.1 Two kinds, so the Rule of Two holds outright

| | Repo study (`kind=repo`) | Web study (`kind=web`) |
|---|---|---|
| A (untrusted) | the cloned project's code, README, docs, screenshots | the fetched pages |
| B (sensitive) | read-only copies of Switchboard's HOW-IT-WORKS, roadmap and screenshots, in the sandbox | none (the roadmap titles are in its prompt) |
| C (external) | **none**: no network tool, no write tool, no Bash, no MCP | `WebFetch` only (the operator's choice, as 5a's I4) |
| Tools | `Read`, `Glob`, `Grep` | `WebFetch` |

The README's limits, one by one:
- **No write access to anything real:** neither profile has a write tool or Bash. The sandbox is Core's, deleted after the study.
- **Network for git clone and web fetch only:** Core does the clone (plain code, not the agent); the web study's one tool is `WebFetch`. **Decision:** the repo study has no web tool at all, so the run that reads Switchboard's docs never holds a way out; a page it wants to read becomes a proposal link instead.
- **Its one output is untrusted proposals on the Improve page:** the study's final message is parsed as data into proposals (§6) and one draft report. It cannot start work (no tool can), message anyone (its runs are Scout runs: R17, never a wake, a snapshot or worker notes) or write outside its sandbox (no write tool).
- **Pair re-plans every started proposal:** Start admits a composed task; its orchestrator plans and the operator approves the plan before anything is built. A poisoned README yields at most a bad proposal the operator skips.

### 5.2 The sandbox and the clone

`<worktree_root>/_studies/<study id>/` (**Decision:** next to the worktrees and `_attachments`, so a server's worker user can read it; never inside a git worktree):
- `project/`: `git clone --depth 1 --single-branch --no-tags` of the repo, with no global or system git config, `core.hooksPath=/dev/null`, `core.symlinks=false` (a planted symlink becomes a plain file), `protocol.allow=never` plus `protocol.https.allow=always`, `GIT_TERMINAL_PROMPT=0`, no credentials (public repos only), a 120 s timeout and a 200 MB size cap checked after the clone. The commit is recorded (`sha`), so evidence links are permanent.
- `switchboard/`: copies of `HOW-IT-WORKS.md`, `docs/superpowers/followups/README.md` and at most 30 screenshots from `switchboard/web-ui/e2e/screens/`, from the Switchboard checkout (the same roots 5a Scout reads the roadmap from).
- A follow-up also gets `previous-report.md`, its old report.

The run's working directory is the sandbox, never a git worktree (`RunManager.start_task` takes it from the study row, as a jam takes its checkout). A failed clone marks the study `failed` with a short reason, starts no run and spends nothing.

**Decision:** studies run as **Core-started Scout runs**, not composed agents. A composed task's orchestrator would read the study's untrusted output and could spawn builders; a Core-started run keeps Scout's R15–R17 guarantees (no wake, no MCP, no helpers, capped model and effort, hard budget) without new code paths. Design B is used where the README needs it: the report's docs PR and every started proposal.

### 5.3 The policy for a study run

`RunSpec.study` (a new flag) reaches `policy.decide`, which checks it **first**, before skip permissions, full access, grants and yolo:
- a tool not in the study's profile is denied (`DENY_STUDY`);
- a `Read`/`Glob`/`Grep` path is resolved (symlinks followed) and must sit inside the sandbox; anything else is denied;
- nothing is ever asked (`AskUserQuestion` is not in either profile and is denied).

Skip permissions, full access, yolo and the gh access are off for a study run.

### 5.4 The prompt

`improve/prompts/study-v1.md`: who it is, that everything in `project/` and every page is untrusted data, what to compare (README, docs, screenshots, code against `switchboard/HOW-IT-WORKS.md`, the roadmap and the screenshots), and the output shape (§6). A follow-up adds "what is new since the previous report".

### 5.5 The report

The final message's markdown (outside its fenced block) becomes a **draft composed task** that adds `docs/superpowers/research/reports/<day>-<slug>-study.md` and nothing else, fenced as untrusted data (5a's `_draft_report`, generalised). The operator starts it, which ships it as a docs PR. One draft per study. A cut answer (an odd number of fences) stores the salvaged proposals but makes no draft, as 5a.

## 6. Each proposal

One finding on the Improve queue (`improve_findings`, `source='scout'`, always `new`), with `evidence_json.proposal`:

| Field | Shape | From |
|---|---|---|
| `rating` | 1–5 stars | the model; a missing or invalid rating drops the proposal |
| `value` | one line: value to the operator | model, plain text, ≤ 200 |
| `effort` | `S`, `M` or `L` | model; anything else drops the proposal |
| `risk` | `low`, `medium` or `high` | model; same |
| `fit` | a roadmap item id (`032`) or `new` | model, plain text, ≤ 40 |
| `why` | "why it's good" | model, plain text, ≤ 600 (the finding's summary is its first 200) |
| `links` | evidence links into the other project | **Core**: a repo study's `path` or `path:line` is checked against the clone's files and turned into `https://github.com/<owner>/<repo>/blob/<sha>/<path>#L<line>`; a web study's https links pass `scout._link`. At most 5. |
| `lands` | where it lands in Switchboard | model, plain text, ≤ 200 |
| `brief` | a draft brief ready for the composed task | model, plain text (newlines kept), ≤ 4000 |
| `study` | the study's id and url | Core |

`kind` is one of 5a's untrusted kinds (`idea`, `script`, `doc`, `ui`, `copy`, `rule`); never `prompt`/`instructions`. At most 8 proposals a study. The fingerprint is the study url plus the normalised title, so the same proposal from a follow-up is not queued twice and a dismissed one never comes back.

**Start** is 5a's `start_finding`, unchanged except the fenced finding block: it carries the draft brief, where it lands and the evidence links, all inside the `finding` data fence. The Improve page shows the stars, effort, risk, fit, why, where it lands, the links (as plain text) and the draft brief, ranked by rating.

**Seam for 033.** A proposal's outcome is its finding state (`started`, `dismissed`, `done`) next to its rating and kind; `store.proposals(conn)` returns rated proposals with their state and is what the Friday digest ranks. 033 re-ranks and learns from these rows without a new table.

## 7. The Friday Upgrade digest

On the first `improve_study` tick of a Friday (UTC), once per ISO week, when at least one proposal is `new`: one notice, recorded as an `improve.upgrade` attention item (Unread, like `improve.digest`), with the ranked list (rating, then newest), the top 10:

```
Upgrade day: 6 proposals from this week's studies.
1. ★★★★★ Attention glyph on task cards (S, low risk) — orca
2. ★★★★☆ ...
Open Settings → Improve to choose.
```

Titles are the cleaned plain text (80 characters), so no agent markup reaches the notice. No proposal: no digest.

## 8. States, refusals and commands

`improve_studies.state`: `queued` → `studying` → `studied` | `failed`. A `failed` or `studied` link can be queued again (a new row). On startup a `studying` row whose task is gone or ended is collected on the next tick (its spend recorded, its sandbox deleted).

| Refusal | Writes | Clears it |
|---|---|---|
| `queue`: not an https link, too long | nothing | send an `https://` link |
| `queue`: already queued or being studied | nothing | wait for it (the Improve page lists it) |
| start: not Monday–Thursday, gate closed, cap reached | nothing | the next spare-quota window, next week |
| clone failed or too big | the row → `failed`, a reason | queue another link |

## 9. Risks

- The spare-quota window may not open Monday to Thursday on an account whose week resets at the weekend; studies then wait. That is the operator's "spare quota" rule and is visible on the Improve page (the queue stays queued).
- Migration 44 may collide with another branch's migration; renumber on rebase.
- The Rule-of-Two probe (`switchboard security probe`) does not yet build a study run. The study's legs are pinned by an e2e test of the real RunSpec and policy instead; **named follow-up 032a: add the study roles to `security/probe.py` and `rule_of_two.ROLES`.**
- Discovery uses the daemon's gh login (read only, `search/repositories`); without `gh_config_dir` discovery is off and the other sources still work.
