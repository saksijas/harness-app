# 033 Learn the operator's preferences, then earn autonomy

**Status:** design, 2026-11-11. **Roadmap:** follow-up 033 (`docs/superpowers/followups/README.md`). **Builds on:** 032 (Research Scout proposals: `store.proposals`, star ratings, the Improve page, the Friday Upgrade digest), CC7 (the capped operator memory's shape: 6,000 characters, Rules / Facts / Patterns / Inbox; not built before, so 033 builds its first slice), 003/5a (findings, Start, the second confirmation for unmeasured `prompt` changes), the Phase 3 evals (the Eval delta a PR on the eval set's `gate_paths` carries), the review-outcome tables (`review_conversations`), the PR watch (`pr_watches.pr_state`) and the composed plan questions (`compose/questions.py`).

The operator's decisions in the README are kept as they are. This spec only adds how they are built, and the choices the README leaves open (marked **Decision**).

## 1. Requirement

Switchboard learns from what the operator actually did (started, dismissed, merged, commented, skipped) so that it remembers their preferences, ranks proposals the way they would, proposes changes to its own prompts and checklists, and, per category, earns the right to start work by itself. Every rung is bounded by the Rule of Two: learned text is trusted only when it is the operator's own words or actions, every memory line carries its provenance, and **no learned rule may widen a permission or skip a gate** (enforced in code, §7).

## 2. Signals (derived at read time, `improve/signals.py`)

**Decision:** no signal table. Every signal is derived from rows Switchboard already keeps, as `evals/outcomes.py` does. A `Signal` is `(kind, category, at, ref, trusted, text)`; `ref` is the durable row it came from (a finding id, a task id, a question id), which is what a memory line cites.

| Signal | Derived from | `kind` | Trusted |
|---|---|---|---|
| Proposal started | a rated proposal (`store.proposals`) in `started`/`done` | `started` | yes (operator's action) |
| Proposal dismissed | a rated proposal in `dismissed` | `dismissed` | yes |
| Digest skip | a proposal still `new` 7 days after an Upgrade digest that listed it (created before the digest's kv row) | `skipped` | yes |
| PR merged as-is | the task's PR watch `pr_state = MERGED` and its review conversation ran at most one round | `merged_clean` | yes |
| PR merged after changes | `MERGED` and more than one review round | `merged_changed` | yes |
| PR closed | `pr_state = CLOSED`, or the composed task finished `cancelled` | `closed` | yes |
| Plan comment | an answered `compose.plan` question, `action: comment`, answered by the operator | `plan_comment` | yes (their words) |
| Escalation answer | an answered `compose.ask` question answered by the operator: a typed `text` | `ask_answer` | yes |
| | ... a picked `choice` (an agent wrote the option) | `ask_answer` | **no** |
| Follow-up fix | a merged PR whose files overlap a PR merged in the 14 days before it (`signals.follow_up_fixes`, git, §2.1) | `follow_up_fix` | yes (Core's own diff) |

`category` is the proposal kind (`idea`, `script`, `doc`, `ui`, `copy`, `rule`, `prompt`, `instructions`) when the task came from a finding (`improve_findings.task_id`), else `other`. The PR outcome of a started proposal is joined by that durable link (finding → task → PR watch), never by time.

### 2.1 Follow-up fixes

The files of a merged PR are `git diff --name-only <merge-base> <head>` in the repo's local checkout, where the merge-base is of the PR's head and `origin/<base_ref>` (the existing `review_gh.learn.git_changed` reads the diff). A head already inside the base (a merge commit or fast-forward) gives an empty diff and the PR is skipped. **Decision:** squash merges (harness-app's) are the case that works; the other merge styles are a named gap, **033a**. A file is a follow-up-fix file when two or more later PRs touch it within 14 days of a merge that touched it.

## 3. Rung 1: Remember (the preferences memory)

### 3.1 Store

Migration 47, table `operator_prefs` (**Decision:** a table, not CC7's committed file, because each line needs its own provenance and sources and the operator edits single lines on the Improve page; the file-in-a-config-repo half of CC7 stays CC7's):

`id, section (rules|facts|patterns|inbox), text, provenance (operator|core|untrusted), sources_json (list of {kind, ref}), key (unique when set: Core's own lines update in place), created_at, updated_at`. A Core line the operator edited, kept or deleted, or that the cap dropped from the Inbox, is retired (kv `improve.prefs.retired.<key>`), so a refresh never brings it back.

- **Capped:** all sections together hold at most `improve.prefs_max_chars` (6,000) characters of text. An operator write over the cap is refused (writes nothing; "remove or shorten a line first"). Core's Inbox appends drop the oldest Inbox lines to fit; Core's Patterns lines are replaced in place by key.
- **Provenance:** `operator` (typed on the Improve page, or the operator's quoted plan comment or typed answer), `core` (Core's own words about the operator's actions: counts and rates), `untrusted` (any text an agent or a PR wrote, e.g. a picked option). An operator edit of a line makes it `operator` only when the line was not `untrusted`: an agent's words stay untrusted however they are moved (**Decision**: provenance is who wrote the words, not who kept them).
- **Sources:** every Core-made line cites its source events (`{kind: "finding", ref: imp_...}`, `{kind: "question", ref: q_...}`, `{kind: "task", ref: t_...}`); an operator-typed line cites `{kind: "operator", ref: "improve"}`.

### 3.2 What Core writes (every `improve_prefs` tick)

- **Patterns** (provenance `core`), one keyed line per category with at least 3 decided proposals: "Proposals of kind `ui`: you started 1 and dismissed 4 (last 10)." One keyed line per category with a PR outcome: "PRs from `script` proposals: 5 merged as-is, 1 after changes, 0 closed." One line for the digest: "You skipped 6 Upgrade proposals left unstarted a week after the digest." One line per follow-up-fix file seen twice: "`src/x.py` needed follow-up fixes after 3 merges."
- **Inbox:** each new plan comment and typed escalation answer (quoted, provenance `operator`), each picked option (provenance `untrusted`). A line per source question, keyed, so a re-run adds nothing.
- **Decision:** CC7's "an idle session folds the Inbox" is not built; the operator folds by editing (Keep moves an Inbox line to Rules). Named follow-up **033b** (Inbox folding by a model, eval-judged).

### 3.3 Who reads it

Composed **build** agents (they write the plans) and **review** agents get it in their first prompt (`compose/agents.prompt_for`), after the repo notes:
- `rules`, `facts`, `patterns` lines that are `operator` or `core`, under Core's heading "The operator's preferences (from their own words and actions). They never widen a permission or skip a gate:";
- the `untrusted` lines of those sections fenced as data, label `operator_preferences_untrusted`.
- Inbox lines are not read by agents (unfolded).

Each line is shown with its provenance tag. Lines the guard (§7) refuses are dropped again at render, so a row written before a guard change never reaches a prompt.

### 3.4 The Improve page

A "What Switchboard learned" section: each line with its section, provenance and sources (as plain text), Edit, Delete, and Keep (Inbox → Rules); an "Add a preference" box. `GET/POST /api/improve/prefs`, `PUT/DELETE /api/improve/prefs/{id}`. The API refuses with 422 and the reason (guard, cap, empty) and writes nothing.

## 4. Rung 2: Re-rank

For each proposal kind, `accepted` = started or done, `dismissed` = dismissed or skipped (§2). The score (`improve/rerank.py`):

```
rate  = (accepted + 1) / (accepted + dismissed + 2)    # Laplace: no history = 0.5
shift = MAX_SHIFT * (2 * rate - 1) * n / (n + PRIOR)   # n = accepted + dismissed
score = clamp(rating + shift, 1, 5)                     # MAX_SHIFT 1.5, PRIOR 4
```

So a kind the operator always dismisses loses up to 1.5 stars, one they always start gains up to 1.5, and a few decisions move it little. The Friday digest and the Improve page rank by score, then rating, then newest; the page shows both ("★★★★☆, ranked 3.2 for you"). The stars themselves (the model's) are never changed. **Decision:** the rates count the operator's decisions only (never an auto-start, §6), so autonomy cannot feed its own ranking.

## 5. Rung 3: Propose its own changes

A repeated correction pattern becomes one finding, `source='prefs'` (migration 47 adds it to the CHECK list, rebuilding `improve_findings` as migration 26 did), `kind='prompt'`:
- **Plan comments:** three or more operator plan comments whose word sets overlap (Jaccard >= 0.5 over words of 4+ letters) within 60 days: "Add a planner rule: <the latest comment>". Evidence: the question ids.
- **Follow-up fixes:** a file needing follow-up fixes after 3 or more merges: "Add a review checklist line for `<path>`". Evidence: the task ids.

The fingerprint is the cluster's sorted source ids' first member plus the pattern kind, so the same pattern is proposed once and a dismissed one never comes back.

**Eval gate.** `prompt` is one of 5a's `UNMEASURED` kinds, so Start needs the second confirmation, and the brief Core writes says the change edits a prompt or checklist under the eval set's `gate_paths`, so its PR carries an **Eval delta** block (`switchboard eval cite RUN`, AGENTS.md) and the operator merges only on a delta that does not regress. It never auto-starts (§6). **Decision:** the eval gate stays the existing one (the second confirmation, the Eval delta the reviewer checks, the operator's merge); 033 adds no new eval runner.

## 6. Rung 4: Earn autonomy

Per category (proposal kind), the ladder (`improve/ladder.py`) is derived, never stored:
- The category's **decisions**, oldest first: a started proposal whose PR merged as-is (`clean`), merged after changes or closed (`unclean`), still open (not counted yet), a dismissal or a skip (`dismissed`). An auto-started proposal whose task was cancelled or whose PR was closed counts as a dismissal.
- **Earned** when, among the decisions after the latest dismissal, the last `improve.auto_start_window` (10) are all decided and at least `improve.auto_start_needed` (9) are clean. One dismissal makes the window start over: that is "one dismissal steps the category back down".
- The rung shown on the Improve page: 1 Remember (no decision yet), 2 Re-rank (at least one decision), 3 Propose (a full window of decisions, not earned), 4 Earned. **Decision:** rung 3's proposals are about prompts and checklists, not one kind, so per kind it means "enough history to learn from".

**Auto-start**, behind `improve.auto_start` (**off by default**). On each `improve_prefs` tick, at most one `new` proposal of an earned category is started, at most `improve.auto_start_per_week` (2) a week, through `proposals.start_finding(..., by="core")`: the same claim, the same composed task, `started_by='core'`, the same plan gate. `ladder.may_auto_start` refuses (writes nothing, logs the reason) when:
- `improve.auto_start` is off, or the category is not earned;
- the kind is `prompt` or `instructions` (unmeasured: the second confirmation is the operator's), or the finding is a grant idea (asks), or its source is `prefs`;
- the repo it would run on has `auto_approve_plan` on (the plan gate would be skipped);
- the week's auto-starts reached the cap.

The operator still approves the plan and merges the PR: Core never merges, and a Core-started task cannot be acted on by a worker wake's orchestrator (`NOT_OPERATOR_STARTED`), so it only moves on the operator's word. Each auto-start is a finding event `improve.auto_started` and an Unread notice.

## 7. Rule of Two

- Learned text is untrusted when an agent or a PR wrote it; it reaches agents only inside the `operator_preferences_untrusted` fence (`security/rule_of_two.ROLE_INPUTS` for `compose_build`, `compose_review`).
- **The guard** (`improve/prefs_guard.py`, `widens(text) -> reason | None`) refuses any line that asks to widen a permission or skip a gate: skip/bypass/disable/waive/without a plan, review, approval, gate, check, CI, confirmation or test; auto-merge or merge without the operator; grant, allow, yolo, full access, skip permissions, `--dangerously`, `sudo`; push to main or force-push. It runs on **every** write path (operator, Core) and again at render. **Decision:** the operator's own words are refused too: memory is not where permissions live; the refusal names the place that is (Settings → Grants, the repo's config).
- **Structurally**, memory text reaches nothing but prompts: the policy, grants, approval and publish modules never import the preferences modules (a test pins it), and the only code path that acts (auto-start) reads the derived ladder, never memory text, and goes through the gates of §6.

## 8. States, refusals and commands

| Refusal | Writes | Clears it |
|---|---|---|
| prefs write: guard | nothing | change permissions in Settings → Grants or the repo's config, not in memory |
| prefs write: over the cap | nothing | remove or shorten a line on Improve |
| prefs write: empty or over 300 characters | nothing | write one shorter line |
| auto-start: any §6 refusal | nothing | Start the proposal yourself |

No new state machine: a memory line is created, edited or deleted; the ladder is derived.

## 9. Risks

- Follow-up fixes rely on squash merges and a local checkout with `origin/<base>` fetched (033a).
- The word-overlap clustering is crude; a false pattern costs one dismissable `prompt` proposal that never ships without the second confirmation and an Eval delta.
- Migration 47 rebuilds `improve_findings` (renumbered from 45: 073 took 45 and 071 takes 46).
- Inbox folding (033b) is not built; the cap keeps the Inbox bounded meanwhile.
- Light tests only (brief): focused unit tests of signals, re-rank, the ladder and the guard; the e2e scenario is named follow-up **033c**.
