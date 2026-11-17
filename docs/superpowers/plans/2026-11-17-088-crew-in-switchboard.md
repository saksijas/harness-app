# 088 Crew in Switchboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Mustafa rules on his crew protocol 9 asks and verdicts from Switchboard, and Switchboard hosts his crew loops as the host actuator, with every loop visible.

## Revision 2 (2026-11-17, evening): the protocol is not changed

**Ruling (operator).** Nothing new goes to the platform repo without approval. 088 integrates the crew protocol into Switchboard as it is on `origin/staging`; it does not change the protocol. As the protocol changes, Switchboard follows it without a Switchboard change.

**So:**
- **Dropped:** Tasks 1, 2, 3 and 12 (platform PRs P1–P4; their branches stay local, never pushed). The `· rec <loop>:` tail and the **Take recommendation** choice go. **Forward** and **Reverse** go (they wrote forms the protocol does not have). The actor stays one of the protocol's own (`RULED_HOW`): Switchboard writes `(Name, in writing)`.
- **Principle: run crew's code, never copy it.** Switchboard never re-implements a regex, a kind rule or a tick decision. It calls `crew.py` from the platform checkout: its commands where they exist (`post`, `lint`, `agent --tick --apply`, `status`), and its functions, imported by a Switchboard-owned bridge script, where a command prints only text. When crew renames or reshapes something the bridge needs, the bridge fails loudly (doctor names it, the desk shows "not read: protocol changed (…)") and nothing is written.
- **One crew state dir.** Switchboard's `CREW_STATE_DIR` is `<state>/crew`, shared by the bridge, the tick and the loops, so post keys, alarms, records, resume notes and `tick.lock` are crew's own. Crew's own scheduled tick must not run on this host (doctor warns).
- Reference: the extracted contract (crew.py line numbers on `origin/staging` 380c435562) is summarised in the execution record.

**New tasks:**
- **R1 · The protocol bridge** (`088/crew-inbox`). `switchboard/src/switchboard/crew_bridge/bridge.py`, run as `python3 -I bridge.py --repo R <verb>` (its own process, never imported by the daemon). It puts `scripts/crew` on `sys.path`, imports `crew`, and prints JSON. Verbs: `check` (every crew name it needs exists; else exit 4 with the missing names), `needs [--person P]` (crew's own `needs` pipeline — `parse_issue_rulings`, `open_asks`, `need_asks`, alarms, decided — into the `NeedsDoc` shape; `askId` = the ask comment id), `whoami` (Slack `auth.test` → `HANDLES`), `lint LINE`. `CrewPlatform.needs` switches from `crew needs --json` to `bridge needs`; T7's refresh is otherwise unchanged. Tests: a fake `scripts/crew/crew.py` fixture with the contract's names, plus `tests/live/test_crew_bridge_live.py` running `check` and `needs` against the real checkout.
- **R2 · Rulings written through crew** (`088/crew-inbox`). Bridge verb `rule ASK-ID --answer TEXT [--default]`: re-read the issue with crew's functions, refuse a closed ask or a person who is not owner/backup, write the Linear comment `ruled <subject>: <answer> (<Name>, in writing)` with crew's own Linear writer and a `Key rule:<issue>:<ask>` line (a rerun that finds the key writes nothing), `lint` the line, then post it with `crew post rulings` (its key, so a rerun posts once). The name comes from `whoami`, never config (fixes T9's hardcoded "Mustafa" too). T7/T8/T10 drop `rec`, `forward` and `reverse`.
- **R3 · Crew's tick, hosted** (`088/crew-host`, replaces T12 and the tick half of T15). Switchboard runs crew's real `agent --tick --apply` every `tick_minutes`, with a Switchboard `claude` shim first on its `PATH`. The shim answers the calls the tick makes: `agents --json` (from `crew_loops.list_rows`, as `{name, sessionId, id, kind: background, status, state}`), `--bg -n LOOP … PROMPT` and `--bg --resume SID -n LOOP … continue` (→ `crew-loop launch`, exit as `claude` would; capacity → a failure the tick records), `stop ID` / `rm ID` (→ `crew-loop stop`), `daemon status` / `auth status --json` (logged in when an account is usable). Any other call exits 2 `switchboard claude shim: unsupported: …`, which the tick log shows. `CLAUDE_CONFIG_DIR` for the tick points at `<state>/crew/claude-view`, whose `projects/x/<sessionId>.jsonl` links to each loop run's real transcript, so crew reads context tokens itself. The policy file (`crew-loop policy`) is crew's own shape: no `harness` and no `account` keys; the account per loop stays in Switchboard's config. Out of scope, flagged: jobs-mode loops (`crew watch`).

**Order now:** Phase 1 = T4–T9 (done), R1, R2, T10, T11. Phase 2 = T13, T14 (done), R3, T15 (controls only), T16. Phase 3 = T17, T18 (T17's fleet read uses `crew status --fleet` text through the bridge's `status` verb). Then the wrap-up.

**Architecture:** `crew.py` (platform repo) keeps every protocol rule. Switchboard runs it as a subprocess:
- for reads (`needs --json --open`);
- for writes (`rule`);
- for the host tick (`agent --tick --apply` with a new `switchboard` harness).

The tick calls back into Switchboard through `switchboard crew-loop`. That command writes request rows which a daemon tick consumes, because the CLI cannot reach the running daemon in any other way. Loops are runs started from a `crew_loops` row, in a crew lane: full access, the operator's own credentials, and no `AskUserQuestion`.

**Tech Stack:**
- Python 3.12, FastAPI, SQLite migrations, Claude Agent SDK runtime;
- React, TypeScript, TanStack Query and `openapi-fetch` (`web-ui/`);
- platform side: stdlib Python 3.10+ (`scripts/crew/crew.py`) and `unittest`.

**Spec:** `docs/superpowers/specs/2026-11-17-088-crew-inbox-design.md` (PR #250).

## Global Constraints

- **Fences.** Fence every shared-file edit in harness-app as `# 088 Tn` … `# end 088 Tn`.
- **Platform PRs.** They go to `jo-solutions/platform`, base `staging`, as drafts. `crew.py` stays stdlib-only and is always run as `python3 -I scripts/crew/crew.py`.
- **Platform tests.** Run with `python3 -I -m unittest discover -s scripts/crew -p 'test_*.py' -k <Name>` from the platform root, plus `python3 -I scripts/crew/crew.py --selftest`.
- **Harness tests.** Run `uv run sb-test touched` from `switchboard/`. Regenerate the E2E artifacts a task touches with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
- **Migrations.** Harness migration numbers start at **53**: the latest is 52, `doc_pages`.
- **Actors.**
  - A ruling's actor is exactly `(Mustafa, in writing)` or `(Mustafa, on <loop>'s rec)`, where `<loop>` is a hyphenated fleet name (`michael-planner`). A bare `(Mustafa)` is never written.
  - The person's name comes from the Slack token's `auth.test` user id through `HANDLES`, never from config.
- **Tiers.**
  - A T2 ask is never bulk-answered and never gets "apply default".
  - A verdict is approved only from the web, never in bulk, and never from Telegram.
- **Clock.**
  - Sittings: 10:00 and 17:00 America/New_York Monday–Friday, 10:00 Saturday and Sunday.
  - Quiet hours: 23:00–06:00 ET, during which nothing is sent to Telegram; held items go at 06:00.
- **Reads.** A warm `GET /api/crew-platform/*` read answers in under 500 ms from stored state. `crew.py` never runs inside a request.
- **Keys.**
  - `LINEAR_API_KEY`, `SLACK_USER_TOKEN` and `CIRCLE_TOKEN` come from the daemon environment first, then from `crew_platform.env_file`, read per job.
  - They reach only the `crew.py` subprocess and `crew_loop` runs, never any other run.
  - Doctor prints each key's source, never its value.
- **No steering.** No code path sends a message into a `crew_loop` run: no `message_agent` and no Steer.
- **UI.**
  - The page is **Crew desk** (`pages/CrewDesk.tsx`, route `/crew/*`), with tabs **Asks**, **Loops**, **Fleet** and **Tick log**. "Crew" alone and "Inbox" are already taken.
  - Use the `switchboard-ui` skill and follow `DESIGN.md` and `src/COPY.md`.
  - After each UI task, the `ui-reviewer` subagent reviews the diff.

## Review Focus

1. **A long or multi-line answer.** `crew rule` cuts the Slack line at 160 characters of answer, as `apply_lines` does, and keeps the full text in the Linear comment. The line is never refused for length. Test: Task 2, `test_rule_long_answer_cut_in_line_whole_in_comment`.
2. **A rule job rerun after a crash or a double click.** No second Linear comment is written: a re-read finds the ask closed, and the result is reported as `already ruled`. Test: Task 2, `test_rule_twice_writes_one_comment`. Task 8, `test_double_submit_one_job`.
3. **A sitting across the US DST change** (2026-11-01). `next_sitting` and quiet hours use America/New_York wall time. Test: Task 7, `test_sittings_across_dst_end`.
4. **A partial `crew needs` read.** The inbox shows the items it read plus "not read: …". Telegram sends nothing new from a partial snapshot, and the badge counts only what was read. Test: Task 7, `test_partial_snapshot_sends_nothing`.
5. **A daemon restart while loops run.** `recover()` resumes each `crew_loop` run with its session, and the stall checker and task cap never stop one. A loop sitting 60 minutes in `crew wait` survives. Test: Task 13, `test_crew_loop_exempt_from_tool_hung_and_task_cap`, and Task 16, scenario `restart_keeps_loops`.

---

## Phase 1 · Platform PRs P1 and P2 (repo `jo-solutions/platform`, branch `088/crew-rule` off `origin/staging`)

### Task 1: `crew needs --json --open`, with ask ids, titles, urls and recommendations

**Files:**
- Modify: `scripts/crew/crew.py`:
  - `READDRESS_QUERY` (~8352): add `title url` to the issue fields;
  - `readdress_issues` (8525): carry the issue's `title` and `url`;
  - `need_asks` (9148);
  - `needs` (9499);
  - `register_needs` (9554);
  - the ask grammar `_R_ASK*` (7071–7073) and `_parse_ask` (7146).
- Modify: `scripts/crew/README.md`: command summary (~54) and "## The one list (NEW-1785)" (1519).
- Modify: `docs/protocol/grammar.md`: the `?` row (line 23) gets the optional `· rec <loop>: <answer>` tail.
- Test: `scripts/crew/test_crew.py`: new `NeedsJsonTests` next to `NeedsTests` (16345).

**Interfaces:**
- Produces:
  - `crew needs [--person NAME] --json [--open]` prints one JSON object
    `{asOf, since, nextSitting, items: [...], unread: [...]}`.
  - Each item is `{person, issue, kind, question, default, byDate, ageHours, pr, subject, askId, title, url, rec}`, where `rec` is `{loop, answer} | null`.
  - `kind ∈ ('T2','T1-past','T1-unreadable','T1','alarm','decided')`. `'T1'` appears only with `--open` and sorts after `T1-unreadable` in `NEEDS_KINDS`.
  - Exit codes: 0 ok, 1 partial, 2 credential.
- Ask grammar: an ask line may end with `· rec <loop>: <answer>`. `_parse_ask` returns `rec: {loop, answer} | None`, and lint accepts the tail.

- [ ] **Step 1: Write the failing tests** in `NeedsJsonTests`, using `ReaddressApi` and `NeedsRun` as `NeedsTests` does:
  - `test_json_has_ask_id_title_url`: a T2 ask comment `c1` on NEW-1 titled "Inbox read-state". Expect `items[0]['askId'] == 'c1'`, `items[0]['title'] == 'Inbox read-state'`, and `items[0]['url']` to start with `https://linear.app/`.
  - `test_open_lists_t1_not_yet_due_as_T1`: a T1 ask due tomorrow. Without `--open` there is no item. With `open_=True`, one item has `kind == 'T1'` and comes after a `T1-past` item.
  - `test_rec_tail_parsed`: an ask line ending `· rec michael-planner: keep the column`. Expect `rec == {'loop': 'michael-planner', 'answer': 'keep the column'}`.
  - `test_json_partial_exit_1`: the T1 scan raises `LinearError`. Expect exit 1 and the reason in `unread`.
  - `test_lint_accepts_rec_tail`: `crew.lint_line('? <@U1> NEW-1: q · default a, by 11-18 10:00 ET · rec michael-planner: a')` returns no problem.
- [ ] **Step 2: Run them and see them fail.** `python3 -I -m unittest discover -s scripts/crew -p 'test_crew.py' -k NeedsJsonTests` gives 5 errors (`unexpected keyword 'json_'` and similar).
- [ ] **Step 3: Implement.**
  - `need_asks(issue, entries, now, *, open_=False, meta=None)`: `meta` is `{title, url}`. The item gains `askId=a['commentId']`, `title` and `url` from `meta`, and `rec=a.get('rec')`. With `open_`, a not-yet-due T1 ask is kept with kind `'T1'` instead of `continue` (line 9165).
  - `needs(..., json_=False, open_=False)`: with `json_`, print `json.dumps({...}, ensure_ascii=False)` once instead of `needs_print`.
  - `register_needs`: add `--json` (dest `json_`) and `--open` (dest `open_`). `--json` with `--post` is refused, exit 2.
- [ ] **Step 4: Run the tests and see them pass,** plus `NeedsTests` and `--selftest`.
- [ ] **Step 5: Commit.** `git commit -m "crew needs --json --open: ask id, title, url, rec (088 P1)"`

### Task 2: `crew rule`

**Files:**
- Modify: `scripts/crew/crew.py`:
  - a new section after `register_apply_default` (9094), with `TOOL_NAMES['rule'] = 'crew_rule'` (table ~3938);
  - register it beside line 16607.
- Modify: `scripts/crew/README.md`: summary near line 56, and a section after "Applying an overdue T1 default" (1569).
- Modify: `docs/protocol/rulings.md` §3: one sentence saying `crew rule` writes a person's own ruling.
- Test: `scripts/crew/test_crew.py`: new `RuleTests` next to `ApplyDefaultTests` (~15516).

**Interfaces:**
- Consumes: Task 1's `_parse_ask` rec, and `parse_issue_rulings`, `open_asks`, `issue_comments`, `linear_comment`, `post`, `_posted`, `user_token`, `slack(opener,'auth.test',…)`, `HANDLES`, `backups_of`, `lint_line`.
- Produces: `rule(at, ask_id, answer, how, *, rec_loop=None, supersedes=None, forward=None, dry_run=False, key=None, key_reader=linear_key, environ=None, state=STATE, opener=None, out=print) -> int`.
  - CLI: `crew rule ASK-ID --answer TEXT --how in-writing|on-rec [--rec-loop LOOP] [--supersedes RULING-ID] [--forward NAME] [--dry-run] [--json]`.
  - `--json` prints `{linear: 'ok'|'error'|'skipped', slack: 'posted'|'duplicate'|'error'|'skipped', ruling, line, reason}`.
  - Exit codes: 0 ok, 1 refused or failed, 2 credential.
  - Ruling comment body: `ruled {subject or issue}: {answer} ({Name}, in writing)` or `… ({Name}, on {loop}'s rec)`, followed by `\nAsk {ask_id} · Key {rule_key}`. `--supersedes R` adds `\nSupersedes {R}`.
  - Slack line: `ruled {_about(ask)}: {answer[:160]} ({actor})`, posted with `post('rulings', line, extra=rule_key)`, where `rule_key = f'rule:{issue}:{ask_id}'`.
  - `--forward NAME` writes `re-addressed {subject}: to {NAME} ({Name}, in writing)` in the re-address form `crew readdress` already parses, and posts nothing.

- [ ] **Step 1: Write the failing tests** in `RuleTests`, with a `ReaddressApi` fixture and `READDRESS_ENV` where `auth.test` returns Mustafa's id from `HANDLES`:
  - `test_t1_in_writing`: the mutation body starts `ruled NEW-1: keep (Mustafa, in writing)`. `posted[0]['text']` ends `(Mustafa, in writing)`. Exit 0.
  - `test_t2_on_rec`: `how='on-rec', rec_loop='michael-planner'` gives a body ending `(Mustafa, on michael-planner's rec)`.
  - `test_refuses_closed_ask`: a later `ruled` line exists. Exit 1, output `already ruled: …`, no mutation.
  - `test_refuses_not_owner_or_backup`: the ask is owned by Dhaval with no backup Mustafa. Exit 1.
  - `test_refuses_bot_token`: `SLACK_USER_TOKEN=xoxb-…`. Exit 2, no mutation.
  - `test_rule_long_answer_cut_in_line_whole_in_comment`: a 400-character answer. The comment holds all 400 characters, and the line holds 160 plus the actor.
  - `test_rule_twice_writes_one_comment`: run twice. One mutation; the second run prints `already ruled`.
  - `test_slack_fails_after_linear_ok`: Slack `chat.postMessage` errors. The JSON is `{linear:'ok', slack:'error'}`, exit 1. A rerun posts only the line, with no second mutation.
  - `test_supersedes_line`: the body contains `Supersedes c9`.
  - `test_forward_writes_readdress_no_post`.
- [ ] **Step 2: Run them and see them fail.** `-k RuleTests` gives 10 errors.
- [ ] **Step 3: Implement `rule(...)` and `register_rule(sub)`.**
  - Read the issue with `issue_comments`, find the ask whose `commentId == ask_id`, and check `open_asks`.
  - Resolve the person from `auth.test` and `HANDLES`, then check they are an owner or in `backups_of(owner)`.
  - Build the comment and line, then `lint_line` the line.
  - Write the comment with `linear_comment`. Before writing, check `_posted('rulings', line, rule_key, state)` for a rerun after Linear succeeded: if the issue already has a comment carrying `Key {rule_key}`, skip the write and post only.
- [ ] **Step 4: Run them and see them pass,** plus `ApplyDefaultTests` and `--selftest`.
- [ ] **Step 5: Commit, push, and open a draft PR.** Base `staging`, title "crew rule and needs --json (088 P1, P2)", reviewer the Protocol row owner from `people.md`.

## Phase 2 · Platform PR P3 (branch `088/crew-skills` off `origin/staging`)

### Task 3: `.agents/skills/crew-*` as symlinks, and a selftest that they match

**Files:**
- Modify: `.agents/skills/crew-{briefer,builder,planner,qa,reviewer,scheduler,supervisor}`. Each becomes a symlink `../../.claude/skills/crew-<role>`, like `platform-implement`.
- Delete: `.agents/skills/crew-merge-captain/`.
- Modify: `scripts/crew/crew.py` `selftest()` (before line 12849): add `skills_match(root=ROOT) -> list[str]`, which returns each `crew-*` dir in `.agents/skills` that is not a symlink to its `.claude` twin, plus any `.agents` crew dir with no twin. Assert the result is empty.
- Test: `scripts/crew/test_crew.py`: `SkillsMatchTests`.

- [ ] **Step 1: Write the failing tests:**
  - `test_copy_not_symlink_reported`: a temp root with a copied dir gives `['crew-builder']`.
  - `test_orphan_reported`: `.agents/skills/crew-merge-captain` with no twin gives `['crew-merge-captain']`.
  - `test_symlinks_clean`: returns `[]`.
- [ ] **Step 2: Run them and see them fail** (`-k SkillsMatchTests`).
- [ ] **Step 3: Implement `skills_match`, swap the dirs for symlinks (`ln -s`), and `git rm -r` merge-captain.**
- [ ] **Step 4: Run** the tests and `--selftest`; expect `selftest ok`.
- [ ] **Step 5: Commit and open a draft PR,** "crew skills: one protocol 9 copy for every harness (088 P3)".

---

## Phase 1 · Switchboard (harness-app, branch `088/crew-inbox` off `main`)

### Task 4: Config, keys, doctor and env scrub

**Files:**
- Modify: `switchboard/src/switchboard/config.py`: `CrewPlatformSettings` beside `CrewSettings` (1768), mounted at 1863 as `crew_platform`.
- Modify: `switchboard/src/switchboard/runtimes/env.py` after line 62: `SLACK_ENVS = ("SLACK_USER_TOKEN", "SLACK_BOT_TOKEN")`, then `SCRUB_ENVS = (*SCRUB_ENVS, *SLACK_ENVS)`.
- Modify: `switchboard/src/switchboard/doctor.py`: `crew_platform_checks(config) -> list[Check]`, registered in `run_checks` (3761).
- Create: `switchboard/src/switchboard/core/crew_platform_keys.py`.
- Test: `switchboard/tests/test_crew_platform_config.py`.

**Interfaces:**
- Produces:
  - `CrewPlatformSettings` (`extra="forbid"`) with fields:
    - `enabled: bool = False`
    - `repo: str | None = None`
    - `person: str | None = None`
    - `python: Path = Path("/usr/bin/python3")`
    - `env_file: Path | None = None`
    - `refresh_minutes: int = Field(10, ge=2, le=120)`
    - `timeout_s: float = Field(60, ge=5, le=600)`
    - `gh_config_dir: Path | None = None`
    - `loops: dict[str, CrewLoopSpec] = {}`
    - `tick_minutes: int = Field(5, ge=1, le=60)`
  - `CrewLoopSpec(count: int = Field(0, ge=0, le=8), account: str | None = None)`. The `loops` keys must be in `{"builder","reviewer","briefer","planner","qa","scheduler"}`.
  - Validator: `enabled` needs `repo` and `person`, and the paths must be absolute.
  - `crew_platform_keys.resolve(settings, environ=os.environ) -> Keys`. `Keys` has `values: dict[str,str]` and `sources: dict[str, Literal["env","env_file","missing"]]`, for `KEYS = ("LINEAR_API_KEY","SLACK_USER_TOKEN","CIRCLE_TOKEN","E2E_EMAIL","E2E_PASSWORD")`. It reads `env_file` lines `NAME=value` and ignores comments and `export `.

- [ ] **Step 1: Write the failing tests:**
  - `test_enabled_needs_repo_and_person` (a ValidationError matching `crew_platform.repo`);
  - `test_unknown_loop_role_refused`;
  - `test_env_wins_over_file`;
  - `test_file_fills_missing` (source `env_file`);
  - `test_missing_reported`;
  - `test_slack_token_scrubbed`: `env.scrubbed("SLACK_USER_TOKEN")` is true;
  - `test_doctor_reports_sources_not_values`: the detail contains `env_file` and not the token text.
- [ ] **Step 2: Run them and see them fail.** `uv run pytest tests/test_crew_platform_config.py -q`
- [ ] **Step 3: Implement** the settings, `resolve`, the scrub block and `crew_platform_checks`. The checks are:
  - `crew_platform` off;
  - the repo is in `repos.yaml` and `scripts/crew/crew.py` exists;
  - Python 3.10+;
  - each key's source;
  - `WARN crew lane: loops run as you` when `loops` has any count above 0.
- [ ] **Step 4: Run them and see them pass,** then `uv run sb-test touched`.
- [ ] **Step 5: Commit.** `088 T4: crew_platform config, keys, doctor, Slack scrub`

### Task 5: The `crew.py` adapter

**Files:**
- Create: `switchboard/src/switchboard/core/crew_platform.py`
- Test: `switchboard/tests/test_crew_platform_adapter.py` (with a fake script under `tests/fixtures/fake_platform_crew.py`)

**Interfaces:**
- Consumes: Task 4's `resolve`.
- Produces:
  - `class CrewPlatformError(Exception)`, with `reason: str` and `code: int`.
  - `class CrewPlatform(settings, repo_path: Path)`, with methods:
    - `async run(*args: str) -> tuple[int, str]`: runs `[python, "-I", "scripts/crew/crew.py", *args]` with `cwd=repo_path`. The env is `PATH`, `HOME`, `CREW_STATE_DIR=<state>/crew` and the resolved keys. It times out at `timeout_s`, kills the process and raises. Output is capped at 2 MB.
    - `async needs(person: str | None, open_: bool = True) -> NeedsDoc`: runs `needs [--person P] --json --open`. Exit 0 or 1 parses the JSON; exit 2 raises with `reason` taken from the first stdout line.
    - `async rule(ask_id, answer, how, rec_loop=None, supersedes=None, forward=None) -> RuleResult`: parses the `--json` result, and returns it on exit 1 too, since a refusal is a result.
  - `NeedsDoc` (pydantic): `as_of`, `since`, `next_sitting`, `items: list[NeedItem]`, `unread: list[str]`. `NeedItem` mirrors Task 1's item, with `ask_id` aliased from `askId`.
  - `RuleResult`: `linear`, `slack`, `ruling`, `line`, `reason`.

- [ ] **Step 1: Write the failing tests** against the fake script, which reads `FAKE_CREW_MODE` from the env:
  - `test_needs_parses_items`;
  - `test_needs_partial_keeps_unread`;
  - `test_credential_exit_2_raises_reason` (`host: credential SLACK_USER_TOKEN`);
  - `test_timeout_kills_and_raises`;
  - `test_rule_refusal_is_result_not_error`;
  - `test_child_env_has_keys_only_from_resolve`: the fake echoes its environment; it contains no `GH_TOKEN` and does contain `LINEAR_API_KEY`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.** Use `asyncio.create_subprocess_exec`, the same pattern as `core/crew.py:219`.
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit.** `088 T5: crew.py adapter`

### Task 6: Storage (migration 53)

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py`: entry 53, fenced.
- Create: `switchboard/src/switchboard/core/crew_platform_store.py`
- Test: `switchboard/tests/test_crew_platform_store.py`

**Interfaces:**
- Migration 53 creates:
  - `crew_needs_snapshots(id INTEGER PRIMARY KEY, at TEXT NOT NULL, ok INTEGER NOT NULL, doc TEXT NOT NULL, reason TEXT)`;
  - `crew_platform_marks(ask_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('skipped','sent')), marker TEXT NOT NULL, at TEXT NOT NULL, PRIMARY KEY (ask_id, kind, marker))`. `marker` is the snapshot item's comment count for `skipped`, and the item kind for `sent`.
- Produces:
  - `save_snapshot(core, at, doc: NeedsDoc | None, reason: str | None) -> None`, which keeps the last 50.
  - `latest(core) -> tuple[NeedsDoc | None, str | None, str | None]`, returning `(doc, as_of, stale_since)`. The doc comes from the newest `ok` row. `stale_since` is the oldest failed row after it, if any.
  - `skip(core, ask_id, marker)`.
  - `skipped(core) -> set[tuple[str,str]]`.
  - `mark_sent(core, ask_id, kind) -> bool`, which returns False when the mark already exists.

- [ ] **Step 1: Write the failing tests:**
  - `test_keeps_last_50`;
  - `test_failed_after_ok_sets_stale_since`;
  - `test_mark_sent_once`;
  - `test_skip_until_marker_changes`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass,** including the migration tests (`tests/test_migrations.py`).
- [ ] **Step 5: Commit.** `088 T6: crew_platform storage (migration 53)`

### Task 7: Refresh job, sittings and Telegram sends

**Files:**
- Create: `switchboard/src/switchboard/jobs/crew_platform_jobs.py`
- Create: `switchboard/src/switchboard/core/sittings.py`
- Modify: `switchboard/src/switchboard/app.py`: register the job beside `crew_jobs.register` (905–910).
- Modify: `switchboard/src/switchboard/attention.py`: a fenced block adding `"crew.ask"` and `"crew.alarm"` to `INTERRUPT_KINDS`, and `"crew.ask_open"` and `"crew.decided"` to `UNREAD_KINDS`.
- Create: `switchboard/src/switchboard/core/crew_platform_actions.py`, with `start_rule(manager, body: RuleIn) -> Job`:
  - `RuleIn` is `{ask_id, answer, how, rec_loop?, supersedes?, forward?}`;
  - it runs `core.start_job("crew_platform.rule", ask_id, run)`, and the job records `crew_platform.ruled`, then calls `refresh_now`;
  - it raises `RuleBusy` while a rule job for the same `ask_id` is running;
  - it raises `NoDefault` for `how="default"` on a T2 ask.

  Telegram (this task) and the API (Task 8) both call it.
- Create: `switchboard/src/switchboard/channels/crew_cards.py`: the Telegram text and buttons. Callback prefix `cw`, verbs `def` (apply default), `rec`, `ans`, `skp`.
- Modify: `switchboard/src/switchboard/channels/telegram.py`: the `_callback_note` branch (1410) for `cw:`.
- Test: `switchboard/tests/test_crew_platform_jobs.py`, `switchboard/tests/test_sittings.py`

**Interfaces:**
- Consumes: Task 5's `CrewPlatform.needs`, and Task 6's `save_snapshot`, `latest` and `mark_sent`.
- Produces:
  - `sittings.next_sitting(now: datetime) -> datetime` and `sittings.last_sitting(now) -> datetime`, both in UTC and using `ZoneInfo("America/New_York")`.
  - `sittings.quiet(now) -> bool`, true for 23:00–06:00 ET.
  - `crew_platform_jobs.register(runner, config) -> None`: a `Job("crew_platform.refresh", timedelta(minutes=refresh_minutes), refresh)`. `refresh(core, now)` also runs when `last_sitting(now)` is newer than the last snapshot.
  - `async refresh_now(core, config) -> None`, which the API's Refresh uses.
  - After a full snapshot (empty `unread`), `send_new(core, doc, now)`. For each item of Mustafa's slice, in the kinds T2, T1-past, T1-unreadable and alarm, with `mark_sent` True and not quiet, it records an attention event (`crew.ask` or `crew.alarm`) and posts a card through `notices.post`. During quiet hours the items stay unsent until the first refresh at or after 06:00.
  - At each sitting it sends one summary: `"Mustafa: {t2} T2 · {t1} T1 · {decided} decided · open Crew desk"`.

- [ ] **Step 1: Write the failing tests:**
  - `test_next_sitting_weekday_and_weekend`: Friday 18:00 ET gives Saturday 10:00 ET.
  - `test_sittings_across_dst_end`: Saturday 2026-10-31 18:00 ET gives Sunday 2026-11-01 10:00 EST, which is 15:00Z.
  - `test_quiet_hours`.
  - `test_refresh_saves_and_sends_once`: two refreshes send one card.
  - `test_partial_snapshot_sends_nothing`.
  - `test_quiet_holds_until_0600`.
  - `test_failed_refresh_keeps_last_snapshot`.
  - `test_sitting_summary_once_per_sitting`.
  - `test_callback_def_on_t2_refused`: a `cw:def:<t2 ask>` callback returns "A T2 ask has no default" and starts no job.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.** Telegram callbacks call `crew_platform_actions.start_rule`. The `ans` verb asks for a reply with `reply_to`, and the reply text becomes `answer`.
- [ ] **Step 4: Run them and see them pass,** then `uv run sb-test touched`.
- [ ] **Step 5: Commit.** `088 T7: refresh job, sittings, Telegram crew cards`

### Task 8: The Crew desk API: inbox, rule, bulk, skip, refresh

**Files:**
- Create: `switchboard/src/switchboard/web/crew_platform_api.py`
- Modify: `switchboard/src/switchboard/web/api.py`: include the router beside `crew_router` (1051–1053).
- Modify: `switchboard/web-ui/openapi.json` (regenerated).
- Test: `switchboard/tests/test_crew_platform_api.py`

**Interfaces:**
- Consumes: Tasks 5–7.
- Produces `crew_platform_router(manager) -> APIRouter` with:
  - `GET /crew-platform/inbox?person=` → `InboxOut{as_of, refreshing, stale_since, next_sitting, unread: list[str], people: list[str], person, mine: bool, groups: {t2, past_due, open, alarms, decided: list[AskOut]}}`.
    - `AskOut` = `NeedItem` plus `actions: list[Literal["default","rec","answer","forward","skip","reverse","verdict"]]`.
    - With `mine == False`, `actions` is always `[]`.
    - Locally skipped asks are left out.
  - `POST /crew-platform/rule {ask_id, answer, how, rec_loop?, supersedes?, forward?}` → 202 `{job_id}`, through Task 7's `start_rule`.
    - `RuleBusy` becomes 409, and `NoDefault` becomes 422.
    - Retry Slack is the same POST again: `crew rule`'s rerun posts only the line.
  - `POST /crew-platform/rule/bulk {ask_ids}` → 422 with detail `"A T2 ask is answered one at a time."` if any id is T2 in the latest snapshot. Otherwise 202, running `default` for each, in sequence.
  - `POST /crew-platform/skip {ask_id}` → 204.
  - `POST /crew-platform/refresh` → 202.

- [ ] **Step 1: Write the failing tests:**
  - `test_inbox_groups_order_and_badge_count`;
  - `test_other_person_has_no_actions`;
  - `test_rule_returns_202_and_records_event`;
  - `test_double_submit_one_job` (409);
  - `test_bulk_with_t2_422_nothing_run`;
  - `test_skip_hides_until_changed`;
  - `test_warm_read_under_500ms`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement,** then regenerate the schema: `uv run switchboard openapi --out web-ui/openapi.json`.
- [ ] **Step 4: Run them and see them pass,** then `uv run sb-test touched`.
- [ ] **Step 5: Commit.** `088 T8: Crew desk API`

### Task 9: Verdict approval

**Files:**
- Create: `switchboard/src/switchboard/core/crew_verdicts.py`
- Modify: `switchboard/src/switchboard/web/crew_platform_api.py`: add the `POST /crew-platform/verdict` route.
- Test: `switchboard/tests/test_crew_verdicts.py` (fake `gh` via the existing `gh_runner` injection)

**Interfaces:**
- Produces:
  - `verdict_classes(repo_path) -> dict[str, list[str]]`: reads `.github/verdict-classes.json` from `git show origin/staging:.github/verdict-classes.json`.
  - `can_approve(classes, cls, login) -> bool`.
  - `async approve(repo, pr: int, cls: str, seen_sha: str, *, gh_env) -> ApproveResult`:
    - re-read with `gh pr view N --json headRefOid,title`;
    - if the sha differs, `ApproveResult(ok=False, reason="The PR changed since you looked.")`;
    - otherwise `gh pr review N --approve --body "verdict: {cls} (Mustafa, in writing)"`.
    - `gh_env` is `GH_CONFIG_DIR=settings.gh_config_dir`, or the daemon user's own login when it is None, never the agents' `gh_config_dir`.
  - `POST /crew-platform/verdict {pr, cls, seen_sha}` → 202. It is refused with 403 when `can_approve` is false.
  - `AskOut.actions` includes `"verdict"` only when `can_approve`.

- [ ] **Step 1: Write the failing tests:**
  - `test_not_listed_403`;
  - `test_sha_moved_refused_no_review`;
  - `test_approve_body_and_login_env`;
  - `test_no_bulk_route`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit.** `088 T9: verdict approval`

### Task 10: Crew desk page, Asks tab

**Files:**
- Create: `switchboard/web-ui/src/pages/CrewDesk.tsx` (tabs through `SectionTabs`).
- Create: `switchboard/web-ui/src/components/crew/CrewAsks.tsx`, `CrewAskCard.tsx`, `CrewPersonPicker.tsx`, `CrewVerdictDialog.tsx`.
- Create: `switchboard/web-ui/src/api/crewDesk.ts`.
- Modify: `switchboard/web-ui/src/App.tsx`: the `/crew/*` route.
- Modify: `switchboard/web-ui/src/components/AppShell.tsx`: a `TABS` entry "Crew desk", the badge branch, and the `g w` shortcut.
- Modify: `switchboard/web-ui/src/components/DecisionCard.tsx`: add `"crew_ask"` to `DecisionKind` and `NAMES`.
- Test: `switchboard/web-ui/e2e/look-crew-desk.spec.ts`, and `tests/e2e/look_server.py` gains `/_test/crew_desk_world`.

**Interfaces:**
- Consumes: Task 8's `InboxOut` and the routes, and Task 9's verdict route, all through `components["schemas"]`.
- Produces:
  - `useCrewInbox(person?)` (refetch every 30 s, plus `useLiveEvents` on `crew_platform.*` and `job.finished`);
  - `useRule()`, `useBulkDefaults()`, `useSkip()`, `useApproveVerdict()`, each settling jobs with `settleJob` as `api/crew.ts` does.
- Card choices (`DecisionCard`, at most 3 visible): **Apply default** (T1), **Take recommendation** (when `rec`), **Answer** (opens a textarea in `body`). **Forward**, **Skip** and **Reverse** go in `more`.
- Copy:
  - toasts "Ruled on Linear and posted to #slop." and "Ruled on Linear. Slack not posted.", the latter with a **Retry Slack** action;
  - errors "Could not load crew asks." with Retry;
  - the bulk bar "Apply defaults (n)" in `StickyActionBar`, with no checkbox on T2 rows.

- [ ] **Step 1: Write the failing Playwright spec.** List the ways it can fail first, as `look-crew.spec.ts` does. Then, in dark and light:
  - the groups appear in order;
  - a T2 card has no checkbox and no Apply default;
  - Apply default shows the toast;
  - another person's slice shows no buttons;
  - the verdict dialog shows the class, sha and diff stat;
  - `checkPage` passes (axe, no sideways scroll);
  - `shoot`.
- [ ] **Step 2: Run it and see it fail.** `pnpm e2e -- look-crew-desk`
- [ ] **Step 3: Implement,** then `pnpm gen:api`.
- [ ] **Step 4: Run it and see it pass.** Run `pnpm check` and `pnpm exec stylelint <changed css>`; expect 0 findings.
- [ ] **Step 5: Run the `ui-reviewer` subagent on the diff and fix its findings. Commit.** `088 T10: Crew desk Asks tab`

### Task 11: The `CrewInboxWorld` E2E

**Files:**
- Create: `switchboard/tests/e2e/crew_inbox_harness.py` (`CrewInboxWorld(World)`, with a docstring listing the ways it could lie).
- Create: `switchboard/tests/e2e/test_088_crew_inbox.py`.
- Create: `switchboard/tests/e2e/artifacts/crew_inbox.e2e.json`.
- Create: `switchboard/tests/fixtures/fake_platform_crew.py` (shared with Task 5): it serves recorded `needs --json` documents, logs `rule` calls, and has modes `slack_fail`, `partial` and `cred_missing`.

- [ ] **Step 1: Write the scenarios:**
  1. the snapshot gives the inbox groups and badge;
  2. T1 apply-default;
  3. a typed T2 answer;
  4. take recommendation;
  5. bulk refused with a T2;
  6. Slack fails, then Retry Slack;
  7. a stale snapshot after a failed read;
  8. skip until changed;
  9. Telegram buttons go through the same job, and quiet hours hold until 06:00;
  10. verdict sha guard;
  11. no other run's environment carries `LINEAR_API_KEY` or `SLACK_USER_TOKEN` (start a manual run and read its spec env).
- [ ] **Step 2: Run it and see it fail.**
- [ ] **Step 3: Fix what fails. Write the artifact** with `SWITCHBOARD_UPDATE_ARTIFACTS=1`.
- [ ] **Step 4: Run** `uv run sb-test touched`.
- [ ] **Step 5: Commit and open the PR** "088 phase 1: crew inbox". List the suites not run (`sb-test full`, live).

---

## Phase 3 · Platform PR P4 and the Switchboard host

### Task 12: The `switchboard` harness in `crew agent --tick` (platform, branch `088/switchboard-harness`)

**Files:**
- Modify: `scripts/crew/crew.py`:
  - `HARNESSES` (15215) gains `'switchboard'`;
  - `load_host_policy` (12963) accepts it, plus a per-loop `account` key;
  - `agent_sessions` (13054);
  - `launch_argv` (13046);
  - `apply_launch` (13329), `apply_stop` (13266) and the close calls (13320, 13591, 14702, 14732, 15679);
  - `rotation_steps` (15537/15555).
- Modify: `scripts/crew/README.md` "#### Controls, rotation and Codex" (362): a paragraph on the `switchboard` harness.
- Test: `scripts/crew/test_crew.py`: `SwitchboardHarnessTests`, using `AgentFixture` and an `AgentRun` that answers `switchboard crew-loop …`.

**Interfaces:**
- Produces, for a policy whose entry or loop names `harness: "switchboard"`:
  - **List:** `agent_sessions(run, harness='switchboard')` runs `['switchboard','crew-loop','list','--json']` and maps each row `{id, name, status, transcript, context_tokens, started_at}` to the session shape the tick reads (`name`, `id`, `status`; `state='blocked'` when `status=='exited'`).
  - **Launch:** `['switchboard','crew-loop','launch', loop, '--prompt-file', F, *(['--account', a] if a else []), *(['--resume-note', note] if note else [])]`. F is the prompt `launch_prompt` builds, written to `<state>/agent/<loop>.prompt`.
  - **Stop:** `['switchboard','crew-loop','stop', id, '--code', code]`. The close verbs `stop` and `rm` both map to `stop`.
  - **Rotation:** reads `context_tokens` from the list row, not from transcripts.
  - A launch that exits 3 (capacity) becomes `hold <loop>: switchboard capacity`.
  - The `claude --bg` daemon-login check (13391) is skipped for this harness.

- [ ] **Step 1: Write the failing tests:**
  - `test_lists_through_switchboard`;
  - `test_launch_argv_with_account_and_note`;
  - `test_stop_argv_with_code`;
  - `test_rotation_reads_context_tokens_from_list`;
  - `test_exited_row_handled_like_blocked`;
  - `test_capacity_exit_3_is_hold`;
  - `test_codex_and_claude_unchanged` (rerun one existing tick test of each).
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.** Branch on `loop_harness(entry, loop)` at each call site through one helper, `host_cli(harness) -> HostCli`, with methods `list`, `launch_argv` and `stop_argv`.
- [ ] **Step 4: Run them and see them pass,** plus `AgentTickTests` and `--selftest`.
- [ ] **Step 5: Commit and open a draft PR** "crew agent: a switchboard harness (088 P4)", with reviewers Protocol owner and Michael.

### Task 13: The `crew_loop` run in Switchboard

**Files:**
- Modify: `switchboard/src/switchboard/core/migrations.py`: migration **54**, fenced. It creates:
  - `crew_loops(id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, task_id TEXT, run_id TEXT, account TEXT, status TEXT NOT NULL CHECK (status IN ('requested','starting','busy','idle','waiting','exited','stopped')), code TEXT, context_tokens INTEGER, started_at TEXT, stopped_at TEXT, prompt TEXT NOT NULL, resume_note TEXT)`;
  - `crew_loop_requests(id INTEGER PRIMARY KEY, verb TEXT NOT NULL CHECK (verb IN ('launch','stop')), loop_id TEXT NOT NULL, code TEXT, at TEXT NOT NULL, done_at TEXT, result TEXT)`.
- Create: `switchboard/src/switchboard/core/crew_loops.py`
- Modify: `switchboard/src/switchboard/core/runs.py` (all fenced):
  - `_start`: a `_crew_loop(task_id)` branch before the manual default;
  - `_spec_of` (1362–1512): for a crew loop, `full_access=True`, `skip_permissions=True`, `gh=None`, and `env |= crew keys` plus `CREW_STATE_DIR`;
  - `check_stalls` (5857): skip crew loops;
  - `context_use` (3524): store `used_tokens` in `crew_loops.context_tokens`;
  - `recover` (2053): leave as is, since it resumes runs with sessions.
- Modify: `switchboard/src/switchboard/core/worktrees.py` (996): `ensure_worktree(..., base: str | None = None)`. When `base` is set, `git fetch origin` first, then `worktree add --no-track -b sb/<id> <path> <base>`.
- Modify: `switchboard/src/switchboard/runtimes/claude.py` (~815–841): when `spec.no_ask`, add `extra["disallowed_tools"] = ["AskUserQuestion"]`. Modify `runtimes/base.py`: `RunSpec.no_ask: bool = False`.
- Modify: `switchboard/src/switchboard/core/usage.py` (431): no task-minutes cap for a crew loop's task.
- Test: `switchboard/tests/test_crew_loops.py`

**Interfaces:**
- Produces:
  - `crew_loops.request_launch(core, name, prompt, account, resume_note) -> str`, returning the loop id.
  - `crew_loops.request_stop(core, loop_id, code)`.
  - `crew_loops.list_rows(core) -> list[LoopRow]`, where `LoopRow` is `{id, name, status, transcript, context_tokens, started_at}`. `status` maps from run state: `running` with a tool open is `busy`; `waiting` is `waiting`; `idle` is `idle`; failed, done or session gone is `exited`; stopped by request is `stopped`.
  - `async crew_loops.pump(manager) -> None`, run every second from the app tick. It consumes `crew_loop_requests`:
    - **launch:** if `global_slot_free()` is false or the account is busy, it records `result="capacity"` and status `exited`. It never queues. Otherwise it calls `create_task(title=name, repo=settings.repo, workflow="manual", origin="crew")` and `start_task(tid, prompt=prompt, account=account)`, with the worktree base `origin/staging`.
    - **stop:** `RunManager.stop(run_id, reason=f"crew stop {code}", by="operator")`.
  - `role_of(name) -> str` parses `mustafa-b1` to builder, `-reviewer1` to reviewer, and so on, using crew's `<prefix>-<role><n>` naming. `b` is builder.

- [ ] **Step 1: Write the failing tests:**
  - `test_launch_request_starts_run_in_worktree_off_origin_staging`;
  - `test_launch_refused_when_full_not_queued`;
  - `test_spec_full_access_skip_permissions_no_ask_and_keys`;
  - `test_non_crew_run_has_no_crew_keys`;
  - `test_crew_loop_exempt_from_tool_hung_and_task_cap` (a 60-minute idle Bash call, then `check_stalls` takes no action);
  - `test_context_tokens_stored`;
  - `test_stop_request_stops_run`;
  - `test_status_mapping`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass,** then `uv run sb-test touched`. Expect exit 3 (escalated, because of `core/runs.py`); record it in the report.
- [ ] **Step 5: Commit.** `088 T13: crew_loop runs`

### Task 14: `switchboard crew-loop` CLI

**Files:**
- Create: `switchboard/src/switchboard/crew_loop_cli.py`, with `add_parsers(sub)` and `run(args, config)`, following `grants_cli`.
- Modify: `switchboard/src/switchboard/cli.py`: register it beside `grants_cli` (234).
- Test: `switchboard/tests/test_crew_loop_cli.py`

**Interfaces:**
- Consumes: Task 13's store functions, through `grants_cli._core(config)`.
- Produces:
  - `crew-loop list --json` prints the `LoopRow` list.
  - `crew-loop launch LOOP --prompt-file F [--account A] [--resume-note N]` writes a request, then waits up to 60 s for `done_at`.
    - It prints the loop id and exits 0 when the run started.
    - It exits 3 on `capacity`.
    - It exits 1 on any other failure, with the reason.
    - If a live loop of that name exists, it exits 1 with "live loop exists".
  - `crew-loop stop ID --code C` returns 0 when stopped. It waits up to 60 s.
  - `crew-loop policy` writes `<state>/crew/agent/policy.json` from `crew_platform.loops`:

    ```
    {"hosts": {HOST: {"person": person, "harness": "switchboard", "loops": {"mustafa-b1": {"skill": ".claude/skills/crew-builder/SKILL.md", "account": "claude-a"}, ...}}}}
    ```

    `HOST` is crew's `host_name()` equivalent, `socket.gethostname().split('.')[0]`. The names are `{person.lower()}-b{n}` for builder and `{person.lower()}-{role}{n}` otherwise.

- [ ] **Step 1: Write the failing tests** (using `run_cli`):
  - `test_policy_file_shape`;
  - `test_launch_waits_and_prints_id`;
  - `test_launch_capacity_exit_3`;
  - `test_duplicate_live_name_exit_1`;
  - `test_list_json`;
  - `test_stop`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit.** `088 T14: switchboard crew-loop CLI`

### Task 15: The tick job and your controls

**Files:**
- Modify: `switchboard/src/switchboard/jobs/crew_platform_jobs.py`: `Job("crew_platform.tick", timedelta(minutes=tick_minutes), tick)`.
- Create: `switchboard/src/switchboard/core/crew_host.py`
- Modify: `switchboard/src/switchboard/web/crew_platform_api.py`: `POST /crew-platform/host/{pause|stop|resume}`.
- Modify: `switchboard/src/switchboard/channels/telegram.py`: `/crew pause|stop|resume`.
- Modify: `switchboard/src/switchboard/orchestrator/tools.py` and `policy.py`: `crew_host_pause`, `crew_host_stop` and `crew_host_resume`, user-wake only, like `crew_drain` (3666, policy 205–211).
- Test: `switchboard/tests/test_crew_host.py`

**Interfaces:**
- Produces:
  - `tick(core, now)`:
    - skip when `crew_host.state(core) != "running"`;
    - write the policy (Task 14's writer);
    - run `CrewPlatform.run("agent", "--tick", "--apply")`, with `PATH` prepended by the directory of the `switchboard` executable, so `crew.py` finds the CLI;
    - record each stdout line as `crew.tick {line, step}`, where `step` is the first word.
  - `crew_host.state(core) -> Literal["running","paused","stopped"]` (kv).
  - `pause(core)`: the state becomes `paused`, and the tick does nothing more.
  - `stop_now(core, manager)`: `request_stop(loop, "off")` for every live loop, then the state becomes `stopped`.
  - `resume(core)`: the state becomes `running`.
  - The orchestrator tools return `_ok({"state": ...})`.

- [ ] **Step 1: Write the failing tests:**
  - `test_tick_records_steps_as_events`;
  - `test_paused_tick_runs_nothing`;
  - `test_stop_now_stops_each_live_loop_off`;
  - `test_orchestrator_tool_refused_outside_user_wake`;
  - `test_telegram_crew_pause`.
- [ ] **Step 2: Run them and see them fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit.** `088 T15: crew host tick and controls`

### Task 16: The `CrewHostWorld` E2E

**Files:**
- Create: `switchboard/tests/e2e/crew_host_harness.py`. It uses a fake `crew.py` that prints recorded tick steps and calls the real `switchboard crew-loop` through `run_cli`, plus a fake Agent SDK runtime (`world.fake("claude")`).
- Create: `switchboard/tests/e2e/test_088_crew_host.py`, `switchboard/tests/e2e/artifacts/crew_host.e2e.json`.

- [ ] **Step 1: Write the scenarios:**
  - the tick launches two loops;
  - a `limit` stop comes back at its reset;
  - a rotation at the ceiling launches with `--resume-note`;
  - Pause, then the loop stops `off`;
  - Stop now;
  - the crew lane's env has the keys while a manual run's env does not;
  - `AskUserQuestion` is in `disallowed_tools`;
  - `restart_keeps_loops`: restart the daemon in the world, and the loops resume with their sessions;
  - a capacity refusal becomes a `hold` in the tick log.
- [ ] **Step 2: Run it and see it fail. Step 3: Fix. Write the artifact.**
- [ ] **Step 4: Run** `uv run sb-test touched`. Expect exit 3; note it in the report.
- [ ] **Step 5: Commit and open the PR** "088 phase 3: Switchboard hosts your crew loops".

---

## Phase 4 · The crew view

### Task 17: Loops, fleet and tick-log reads, Agents rows, orchestrator reads and wakes

**Files:**
- Modify: `switchboard/src/switchboard/web/crew_platform_api.py`: add the read routes.
- Modify: `switchboard/src/switchboard/web/agents_api.py`: `run_role` (103) and its SQL (90–100) join `crew_loops`, so the role is `crew · builder` and the label is the loop name. `can_steer` is false for crew loops.
- Modify: `switchboard/src/switchboard/jobs/crew_platform_jobs.py`: a fleet snapshot every `refresh_minutes`, from `crew status --fleet --json`. If the platform has no `--json` for `status --fleet`, parse its roster lines with the same shape `status --line` prints. That is noted as a follow-up for the platform's own `--json`.
- Modify: `switchboard/src/switchboard/orchestrator/tools.py` and `policy.py`: read tools `crew_loops`, `crew_fleet` and `crew_needs`, in `TOOL_NAMES` only.
- Modify: `switchboard/src/switchboard/attention.py`: `"crew.loop.stopped"` is an Interrupt when `code` starts with `error` or `host:`, and silent otherwise. The orchestrator wakes on it.
- Test: `switchboard/tests/test_crew_view_api.py`

**Interfaces:**
- Produces:
  - `GET /crew-platform/loops` → `[LoopOut{id, name, role, status, park_condition, code, account, account_usage_pct, context_tokens, ceiling, job, last_line, next_step, run_id}]`.
    - `ceiling` is 300000 for builder and briefer, and 200000 otherwise.
    - `job` and `last_line` come from the newest `crew.loop.wrote` event, or from the `pull` and `ready` lines in the run's transcript tail.
    - `next_step` comes from the newest `crew.tick` step naming the loop.
  - `GET /crew-platform/fleet` → `{as_of, refreshing, people: [{person, loops: [{name, role, state, host, last}]}]}`.
  - `GET /crew-platform/ticks?limit=50` → the latest `crew.tick` events.
  - `crew.loop.stopped` events are recorded by `pump` when a run ends, with its code.

- [ ] **Step 1: Write the failing tests:**
  - `test_loops_rows`;
  - `test_agents_row_role_and_no_steer`;
  - `test_fleet_snapshot_read_fast`;
  - `test_ticks_latest_50`;
  - `test_error_stop_interrupts_and_wakes_orchestrator`;
  - `test_park_and_rotation_silent`;
  - `test_orchestrator_has_no_message_path_to_crew_loop`: `message_agent` on a crew loop's run is refused.
- [ ] **Step 2: Run them and see them fail. Step 3: Implement. Step 4: Run them and see them pass.**
- [ ] **Step 5: Commit.** `088 T17: crew view reads and orchestrator watching`

### Task 18: Loops, Fleet and Tick log tabs, and the loop detail

**Files:**
- Create: `switchboard/web-ui/src/components/crew/CrewLoops.tsx`, `CrewFleet.tsx`, `CrewTickLog.tsx`, `CrewLoopDetail.tsx`.
  - `CrewLoopDetail` composes `Transcript` (`components/workspace/Transcript.tsx`) with `useAgent`. It renders no `AgentComposer`.
- Modify: `switchboard/web-ui/src/pages/CrewDesk.tsx` (the tabs), and `src/api/crewDesk.ts` (`useCrewLoops`, `useCrewFleet`, `useCrewTicks`, `useCrewHost`).
- Test: `switchboard/web-ui/e2e/look-crew-desk.spec.ts`, extended.

**Interfaces:**
- Consumes: Task 17's routes and Task 15's host routes.
- The rows use `Row` (a table at 5 or more loops, like `pages/Worktrees.tsx`). State is an icon and a word from `lib/status.ts`: running, parked, stopped.
- The host controls are **Pause my crew** (secondary), **Stop my crew now** (danger, through `ConfirmDialog` with the consequence "Each of your loops stops now and stays off until you resume.") and **Resume**.

- [ ] **Step 1: Write the failing Playwright cases:**
  - the loop rows show the role, state, context bar and next step;
  - the detail shows the transcript and has no message box;
  - the fleet is read-only, grouped by person;
  - Stop now asks to confirm;
  - dark and light, `checkPage`, `shoot`.
- [ ] **Step 2: Run them and see them fail. Step 3: Implement. Step 4: Run them and see them pass,** with `pnpm check` and stylelint clean.
- [ ] **Step 5: Run the `ui-reviewer` subagent and fix its findings. Extend `CrewHostWorld` with one scenario,** where the crew view rows match the world's loops. **Commit and open the PR** "088 phase 4: crew view".

---

## After all phases

- [ ] Update `switchboard/README.md`: a "Crew desk (088)" section covering the config, keys, the crew lane's risk and the controls. Update `HOW-IT-WORKS.md` with a short §, and remove 052/054's overlap notes where 088 supersedes them.
- [ ] Write the execution record: `docs/superpowers/plans/2026-11-17-088-crew-in-switchboard-execution.md`.
- [ ] The controller runs `uv run sb-test full`, then the operator's live smoke: a one-loop policy (`reviewer: {count: 1}`) on the real platform repo, launched by the real tick.
