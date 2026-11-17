# Crew protocol contract for a native Switchboard implementation

Source: `~/Repos/jo-solutions/platform-088`, `origin/staging` at `380c435562` (2026-11-17 12:25 -0600). Every line
number below is `scripts/crew/crew.py` at that commit (16,780 lines). Protocol docs are `docs/protocol/*.md` (protocol 9).
Nothing was checked out or modified.

Constants worth pinning first:

| Constant | Line | Value |
| --- | --- | --- |
| `STATE` | 166 | `$CREW_STATE_DIR` else `~/.claude/crew` (absolute) |
| `LINEAR` | 168 | `https://api.linear.app/graphql`, header `Authorization: <LINEAR_API_KEY>` (no `Bearer`) |
| `REPO` | 1392 | `Jo-Solutions-Engineering/platform` |
| `TEAM` | 5823 | `NEW` |
| `SLOP` | 1682 | `C0CCDJXMPN1` (#slop) |
| `THREADS` | 1689 | `roster 1793123206.742409`, `trains`/`merge-train 1793123205.771929`, `rulings 1793123203.995669`, `controls 1793385875.851649`, `protocol 1793287928.581059`, `lanes …`; `alarms` has no ts: `<state>/config.json` `{"threads": {"alarms": "<ts>"}}` |
| `SLACK_TOKEN` | 1680 | env `SLACK_USER_TOKEN`, must match `xoxp-[A-Za-z0-9-]+` (user token only, `user_token` 1961) |
| `HANDLES` | 7987 | Slack id → person (14 people; Mustafa `U08B3KPPN4F`) |
| `PERSON_OF_LOGIN` | 6814 | GitHub login → person (`saksijas` → Mustafa; `taylorwilco` → `Cameron`, not `Cam`) |
| `BACKUPS` | 8425 | `Michael: (Dhaval, Oscar)`, `Dhaval: (Michael, Oscar)`, `Mustafa: (Dhaval, Michael, Oscar)`, `Yas: ()`, `Willy: ()`, `Oscar: (Michael, Dhaval)` |
| `SITTINGS` | 8421 | ET hours by weekday, Monday first: `(10, 17)` ×5, `(10,)` ×2 |
| `QUIET` | 8422 | `(23, 6)`: 23:00–06:00 ET nothing is owed |
| `READDRESS_HOST` | 8428 | env `CREW_READDRESS_HOST`: the one host that runs readdress, apply-default and `needs --post` |
| `NEEDS_SEAT` | 9187 | `Michael`: owner of any ask or alarm that names no person |

---

## 1. Reading a person's asks (`crew needs`)

### 1.1 Where asks live

**On Linear issue comments, team `NEW`, open issues only.** Slack's `rulings` thread holds only projections (`?`,
`ruled`, `needs` lines) and is never read for state (grammar.md "How loops talk"; rulings.md §3). The planned
`ruling` ask object (NEW-1032) and the Asks page in Jo Admin (NEW-1883) are not built; the comment is the record.

The scan query, `READDRESS_QUERY` (8430), run by `readdress_issues(key, opener, dry_run, sig)` (8603):

```graphql
query($sig: String!, $after: String) {
  issues(first: 50, after: $after, filter: {team: {key: {eq: "NEW"}}, state: {type: {nin: ["completed", "canceled"]}},
                           comments: {some: {body: {containsIgnoreCase: $sig}}}}) {
    pageInfo { hasNextPage endCursor }
    nodes { id identifier attachments(first: 50) { pageInfo { hasNextPage } nodes { url } }
            comments(first: 50) { pageInfo { hasNextPage } nodes { id createdAt body user { name } } } } }
}
```

- `crew needs` runs it twice, `sig='T2'` then `sig='T1'` (`NEEDS_SIGS` 9186), de-duplicating issues by identifier.
  `readdress` uses `T2`; `apply-default` uses `T1`.
- Up to 20 pages (`READDRESS_PAGES` 8429). An issue whose comments are cut short is re-read whole with
  `READDRESS_COMMENTS` (8437, `comments(first: 100, after: $after)` on `issue(id: $id)`), via `issue_comments` (8588).
- Comment shape fed to the parser (`_comments`): `{id, createdAt, body, author: user.name}`.
- **Ambiguity:** an ask on an issue with no comment containing the substring `T1` or `T2` (case-insensitive) is never
  scanned. An untiered ask is therefore visible only if some comment on its issue happens to contain `t1`/`t2`.

### 1.2 Line grammar (parse, 7146–7316)

`parse_issue_rulings(comments)` (7292): comments sorted by `createdAt`; each body split into lines; each line stripped
of leading `[\s>*_`-]+` and trailing `[\s*_`]+`; then the first matching form wins:

| Form | Regex (line) | Owners |
| --- | --- | --- |
| Slack-mention ask | `_R_ASK = ^\?\s+((?:<@[^>|\s]+(?:\|[^>]*)?>\s*)+)(.*)$` (7149) | the `<@ID>` ids (`_R_MENTION` 7148) |
| Named ask (Linear's usual form) | `_R_ASK_NAMED = ^\?\s+(?![A-Z][A-Z0-9]*-\d)([A-Z][\w-]*(?:\s*(?:,\|and)\s*[A-Z][\w-]*)*)(?:\s*·\s*\|\s+\|(?=:))(.*)$` (7150) | names split on `,` / `and` |
| Keyed, ownerless ask | `_R_ASK_KEYED = ^\?\s+([A-Z][A-Z0-9]*-\d.*)$` (7151) | `None` (→ seat, Michael) |
| Ruling | `_R_RULED = ^ruled\b\s*(.*)$` (re.I) (7152) | — |
| Decision (T0) | `_R_DECIDED = ^decided\s*:\s*(.*)$` (re.I) (7153) | — |

Entry shape (`_empty_entry`): `{kind: ask|ruled|decided, subject, question, owner, default, byDate, answer,
defaultApplied, actor, [provenance]}` plus `commentId, tier, at (comment createdAt), author, line`.

**Ask body (`_parse_ask` 7224)**, applied to the text after the owners:

1. Leading `:` → whole rest is the question. Otherwise `_subject`: `_R_SUBJECT = ^([^:()·\s][^:()·]{0,39}?):\s+(.*)$`
   and the subject must contain a digit (`NEW-123 Q2`, `#7 at abc1234 money-path`).
2. Closing actor: `_closing` strips trailing tier parens `_R_TIER_PAREN_TAIL = \s*[(\[]\s*(?:[Tt]ier:?\s+)?T[0-2]\s*[)\]]$`
   and one trailing `_R_PAREN_TAIL = \s\(([^()]{1,160})\)$` whose inside matches
   `_R_ACTOR = ^([A-Za-z][\w.@ -]{1,63}?)\s*(?:,\s*([^()]+?))?\s*$` → `actor`, `provenance`. Kept as actor only if a
   default or by-date was also found; otherwise the paren belongs to the question.
3. Loop: strip `_R_TIER_TAIL = (?:(?:^|\s*[·,;]\s*)(?:[Tt]ier:?\s+)?T[0-2]|\s*[(\[]T[0-2][)\]])$`; strip by-date
   `_R_BY_TAIL = (?:^|[\s·,;]+)by (DATE)$` with `DATE = (?:(?:\d{4}-)?\d{2}-\d{2}(?: \d{1,2}:\d{2})?|\d{1,2}:\d{2})(?: (?:ET|CT|UTC|Z))?`,
   else `_R_BY_WORDS = \s*[·,;]\s*by\s+(?!DATE)([^·,;?()\s][^·,;?()]*?)\s*$` (kept as written → unreadable).
4. Default: `_R_DEFAULT_TAIL = (?:^|\s·\s|,\s|;\s)(?:no default|defaults?:?\s+(.+))$` (re.I). `no default` → `None`.
5. Question = remainder with trailing `[\s·,;]+` removed.

**Tier (`_tier` 7287):** all matches of `_R_TIER = (?:^|[·,;:(\[]\s*|[Tt]ier\s+)T([0-2])\s*(?=$|[·,;:()\[\]])` on the
whole line; exactly one distinct value → `T0|T1|T2`, else `None` (a question that itself says "T2" makes the ask
untiered).

**Ruling body (`_parse_ruled` 7258):** `_closing(after, True)` → actor/provenance; subject by `_R_SUBJECT`, else if the
text starts `_R_RULING_HEAD = ^(?:\(|[A-Z][A-Z0-9]*-[0-9]+(?![\w-]))` the answer is after the first top-level `: `.
`defaultApplied` when the answer matches `_R_DEFAULT_APPLIED = ^(?:(.*?)[\s,;·:]+)?default applied$` or provenance
contains a `default` segment (`_R_DEFAULT_SEGMENT`).

**Decision (`_parse_decided`):** `decided: <question> → <answer> (default)`; `→` or `->` exactly once.

**Example forms crew itself writes** (match these byte-for-byte to stay readable by crew):

- Scout T1 ask comment (`scout_plan` 8255):
  `? Dhaval · NEW-1 Q3: <question> · default <answer>, by 11-17 17:00 ET · T1 (Michael scout)` + newline + `ask:NEW-1:<sha256>`
- Scout T2 ask: `? Dhaval · NEW-1 Q3: <question> · T2 · no default, by 11-17 17:00 ET (Michael scout)` + key line.
- Verdict ask (`verdict_ask_body` 6885): prose paragraph, blank line, then per class
  `? Dhaval, Michael · #7 at abc1234 money-path: the money-path verdict, an approval at the head from one of `unclerom`, `mz3` · no default · by 11-18 10:00 ET · T2`
- Readdress copy (`readdress_lines` 8545): `? Dhaval, Oscar · NEW-1 Q3: <q> · no default · T2 (crew readdress, cc Michael)`
  + `Re-addressed once (rulings.md §4): Michael had not answered an hour after the 11-17 10:00 ET sitting. Key ask:NEW-1:<sha>`
- Ask key: `ask_key(issue, q)` (8465) = `ask:<issue>:` + sha256 of `' '.join(q.split())` (UTF-8, case kept).
- By-date text: `by_date_text` = `%m-%d %H:%M ET` (e.g. `11-17 17:00 ET`). The scout's by-date is the owner's next
  sitting at least one hour away (`scout_by_date` 8139).

### 1.3 Which asks are open

`open_asks(issue, entries, doubtful=None)` (7406): walk entries oldest first; each `ruled`/`decided` entry closes every
currently open ask it `_answers` (7372):

- **T2 ask:** closed only by a ruling where `_person_ruled(ruling)` (7347) is true.
- `decided` line: its normalised question equals the ask's question, subject, or `subject question`.
- `ruled` with a subject: subject equals the ask's subject (casefold), or the issue key when the ask has no subject.
- Prose ruling (no subject): the line names the ask's subject as a whole phrase, or contains its question (≥ 8
  normalised chars), or says `answering <actor>'s ask` (`_R_ANSWERING`) and that actor has exactly one open ask
  (returns `'actor'`, a "doubtful" close).
- `_norm` = casefold, runs of `[\s?.!,;:·]` → one space.
- Then `_pair_readdressed` (8470): a `(crew readdress, …)` copy and the original asks with the same `ask_key` close
  together.

`_person_ruled` (a person decided): not `defaultApplied`; the line (emphasis `[*`]+|_+` removed) has no
`_R_LOOP_HOW = \((?:engine|[a-z][a-z0-9]*(?:-[a-z0-9]+)+),\s*(?:standing authority|default)\)`; and some paren matches
`_R_ACTOR_PAREN = \([A-Z][a-z][A-Za-z]*\b(?P<handle>[^(),]*)(?:,(?P<how>[^()]*))?\)` (7336) with no `default` or
`standing authority` in it, and either (a) it has a `how` and either stands in the actor position (right after
`ruled [date] `, at line end, or before a `:`) or the how matches `_R_SET_HOW = \b(?:in session|in writing|on [^,]+ rec(?:ommendation)?)\b`,
or (b) it stands in the actor position and is bare (`(Dhaval)`, `(Michael Zandstra)`).

### 1.4 `need_asks` and the kinds (`NEEDS_KINDS` 9185)

`NEEDS_KINDS = ('T2', 'T1-past', 'T1-unreadable', 'alarm', 'decided')` — a person's slice in this order, oldest first
within a kind (`needs_order` 9477).

`need_asks(issue, entries, now)` (9226), for each open ask with a question:

- `tier == 'T2'` → **T2** (listed at once, whatever its by-date; default not shown).
- otherwise (T1, T0 or untiered): no by-date text → not listed; `by_date_at(byDate, filed)` (8814) is `None` →
  **T1-unreadable**; due `> now` → not listed yet; else **T1-past**.
- `by_date_at`: `_R_BY_DATE = ^(?:(\d{4})-)?(\d{2})-(\d{2})(?: (\d{1,2}):(\d{2}))?(?: (ET|UTC|Z))?$`. `MM-DD HH:MM ET|UTC|Z`
  is that instant; bare `MM-DD` is that day's last sitting (17:00 ET weekday, 10:00 ET weekend); a time with no zone,
  a bare time, or `CT` → unreadable. No year → the filing's year, or next year if before the filing day.
- One item per owner person: `_people(owners)` maps a Slack id through `HANDLES`, keeps a name verbatim, empty → `Michael`.
  De-dup key `(person, (ask_key, normalised subject))`.
- Item: `{person, issue, kind, question, default (None for T2), byDate, ageHours (from comment createdAt), pr, subject}`.

Other kinds (`needs_items` 9535):

- **Verdict asks** (`_verdict_ask` 9343): a T2 item whose subject matches
  `NEEDS_VERDICT_SUBJECT = ^(?:[A-Z]+-\d+ )?#(?P<pr>\d+) at (?P<sha>[0-9a-f]{4,40}) (?P<cls>money-path|security|production-delete|migration|binding-widening)$`
  is kept only while the verdict is owed (`need_verdicts` 9470: PR open and its head's `verdict` status context not
  `success`), read in GraphQL batches of 50 (`NEEDS_VERDICT_PR`). An unreadable PR makes the run "unread".
- **alarm** (`need_alarms` 9272): **host-local**: this host's `crew post` claims under `<state>/posted/*.json` that have
  a Slack `ts`, `claimedAt` in `[since, now]`, and text matching `NEEDS_ALARM = ^alarm · (?:credential|[a-z-]*restart[a-z-]*)\b|^host: credential `.
  Person: the loop prefix of `host: credential X · LOOP`, else mentions/names after `→`, else Michael.
- **decided** (`need_decided` 9314): `gh pr list --repo Jo-Solutions-Engineering/platform --state all --limit 200
  --search updated:>=<since> --json number,author,body,updatedAt`; each `decided:` line of the body; person = PR
  author's (`_person_of_login`), else Michael with `(<login>)` prefixed.
- `since = last_sitting(last_sitting(now) - 1s)` (9194): the sitting before the current one.

### 1.5 Output and exit codes

`crew needs [--print] [--person NAME]` → `needs_print` (9498):

```
needs · 11-17 14:05 ET · since the 11-16 17:00 ET sitting · 3 item(s)
Mustafa (2):
  T2 · NEW-1 Q3 · 5 h · no default · <question>
  T1-past · NEW-9 Q1 · 26 h · by 11-16 17:00 ET · default snake_case · <question>
  alarm · 2 h · <alarm text>
  decided · #123 · decided: <q> → <a> (default)
unread: <what was not read>
```

`_hours`: `n/a`, `N h` (≥ 1 h, rounded), else `N min`. `_about` (7887): the subject alone when it starts with the issue
key, else `<issue> · <subject>`, else the issue. `--person` filters case-insensitively. Exit 0, 1 if anything unread
or a Linear error, 2 no `LINEAR_API_KEY`.

`crew needs --post [--dry-run]` (`needs` 9577): only on `CREW_READDRESS_HOST`'s host (exit 2 otherwise), nothing in
quiet hours (exit 0), refuses to post a partial list (exit 1), one line per person per sitting keyed
`needs:<person>:<last_sitting stamp>` into `rulings`: `needs · <@U…>: 2 T2, 1 T1-past · NEW-1 (T2, 5 h), NEW-9 (T1-past, 26 h) +1 more · crew needs --person Mustafa`
(`needs_line` 9512, ≤ 300 chars).

### 1.6 Owners, backups, sittings, quiet hours

- Owners are whatever the ask line names. The domain owner table (people.md, generated from
  `packages/tool-gateway/src/providers/crew-owners.ts`) is what a scout uses to pick the primary; crew.py reads it via
  `owner_rows` (8038).
- Backups for re-addressing are `BACKUPS` (8425) only, keyed by the addressed owner. `backups_of(owners)` (8515) →
  `(names, backups less the owners, uncovered)`. An owner missing from `BACKUPS` (Ryan, Gleb, Cam, Jesse…) or with `()`
  is uncovered → alarm instead of a move.
- Sittings (rulings.md §4): 10:00 and 17:00 ET Mon–Fri, 10:00 ET Sat/Sun. `next_sitting(t)` (8448), `last_sitting(t)` (9194).
- Re-address rule (`due_asks` 8491): open T2 ask, not itself a readdress copy, `now >= next_sitting(filed) + 1h`, not in
  quiet hours; once per ask key.
- Quiet hours (`quiet_hours` 8460): ET hour ≥ 23 or < 6. `readdress`, `apply-default`, `needs --post` and the tick's
  apply-default do nothing then; `needs --print` still prints.

---

## 2. Writing a person's ruling

### 2.1 The record and its form

A ruling is **a comment on the Linear issue** (rulings.md §3), in the ask's form; the Slack `ruled` line in the
`rulings` thread is a projection posted once through `crew post`. There is **no `crew rule` command**: the planner
skill (`.claude/skills/crew-planner/SKILL.md` step 2) says "record it on the issue the same hour as a comment ending
`(NAME, in session)`, `(NAME, in writing)` or `(NAME, on LOOP's rec)`; a reversal is a new ruling that supersedes,
never an edit", then posts the projection through `crew post`.

Comment line that crew will read as closing the ask:

```
ruled NEW-1 Q3: <answer> (Mustafa, in writing)
```

- The subject must equal the ask's subject (`NEW-1 Q3`, or `#7 at abc1234 money-path` for a verdict ask) so `_answers`
  pairs it; without one, the line must name the subject or contain the question text.
- For a T2 ask the actor paren must pass `_person_ruled` (1.3).

### 2.2 Allowed actor forms (`RULED_HOW` 290, enforced by `lint_line` 307 on the Slack line)

```
RULED_HOW = \((?:[A-Z][A-Za-z]+, (?:in session|in writing|on [a-z]+(?:-[a-z0-9]+)+'s rec)
             |(?:engine|[a-z]+(?:-[a-z0-9]+)+), (?:standing authority|default))\)
```

| Form | Meaning | Closes T2? |
| --- | --- | --- |
| `(NAME, in session)` | person said it to a loop | yes |
| `(NAME, in writing)` | person typed it on Linear/GitHub/Slack | yes |
| `(NAME, on LOOP's rec)` | person read a loop's recommendation and took it | **yes** (Michael, 11-11; rulings.md §1) |
| `(LOOP, standing authority)` | loop applied its own rec under a written delegation; T1 only | no |
| `(engine, default)` | `crew apply-default` | no |
| `(LOOP, default)` | planner applied default, 11-11 to 11-13; still linted | no |

NAME is one capitalised word; LOOP is a fleet-wide hyphenated lowercase name (`michael-planner`). A bare `(Michael)`
and protocol 8's `(Michael, on supervisor's rec)` are refused by `crew lint`/`crew post` (yet a bare `(Dhaval)` in the
actor position is still read as a person by `_person_ruled`, for old Linear lines).

**Recommendation concept today:** there is no structured recommendation field. A T1 ask's `default` is the asker's
proposed answer; any other recommendation is prose in the ask comment or in a session. `(NAME, on LOOP's rec)` is
the only place a rec appears, as provenance on the ruling. Standing authority exists for Michael only (rulings.md §3:
his planner applies its rec at once to a non-T2 ask addressed to him and signs `(michael-planner, standing
authority)`); the controls document carries `authority` entries (`CONTROLS_KEYS` 2715) but the tick does not read them.

**Identity:** until per-loop identities exist (NEW-1610), a ruling under a person's Linear key reads as that person's;
`(NAME, in writing)` is a format check, not an actor check (rulings.md §3). A T2 answer "comes from a human identity:
a person's Slack user or GitHub login, never the bot token" (rulings.md §1). A human-only PR verdict is a GitHub
approval at the head, enforced by the `verdict` check (merge.md §3), not by a Linear comment.

### 2.3 Slack projection: `crew post` and `crew lint`

`crew lint '<line>'` (main, ~16716): prints `ok` (stdout, exit 0) or the refusal (stderr, exit 1). Writes nothing.

`crew post <thread> '<line>' [--channel C] [--extra OCCURRENCE]` (`register_post` 6983, `run_post` 6992, `_post` 2017,
`_send` 2036). Checks, in order:

1. `lint_line` (307): one known head from `LINE_HEADS` (184); retired heads refused with their replacement; `?` lines
   may not contain `REVIEW_ASK = \b(?:(?:re-?)?review|re-pass|recheck)` after the mention; `ruled` must match
   `RULED_HOW`; `reviewed`/`rechecked` need ` · <model> <effort>`; one physical line; ≤ 300 display chars (600 `burn`).
   Relevant heads: `('?', ^\? <@U[A-Z0-9]+(?:\|[^>]+)?>:? .+)`, `('ruled', ^ruled \S.+)`,
   `('needs', ^needs · (?:MENTION|[A-Z][A-Za-z-]+): \S.*$)`, `('alarm', ^alarm · [^\s:]+: \S.*$)`.
   **The Slack `?` line needs a `<@U…>` mention; a Linear ask uses plain names.**
2. `sent_problem` (1917): no `<!…>`, no markup but `<@U…>` and links, one line, raw length ≤ 300.
3. A `stopped` line for a live loop on this host records the stop (`stop_by_line` 1862).
4. Thread resolution (`thread_ts` 1945); channel must be #slop or listed in `<state>/config.json` `channels`.
5. `SLACK_USER_TOKEN` must be `xoxp-…` (exit 2 otherwise, printing `host: credential SLACK_USER_TOKEN`).
6. **Idempotency** (`post_key` 1756): `sha256(json.dumps([f"{channel}:{ts}", head, *fields or [flat text], extra or hour]))`.
   Fields from `KEY_FIELDS` (1703) for event heads; `?`, `ruled`, `alarm`, `learned` key by their whole text. `extra`
   names the occurrence; with none, `PERIOD_KEYED` heads (1734: `stopped`, `heartbeat`, `restarted`, `loops`, controls…)
   add the UTC hour `%Y-%m-%dT%HZ`. Claimed as `O_EXCL` file `<state>/posted/<key>.json`
   `{parts, channel, thread_ts, claimedAt, ts}` **before** sending; only a definite Slack refusal (`SLACK_REFUSALS`)
   releases it; ambiguous failures keep it.
7. `chat.postMessage {channel, thread_ts, text, unfurl_links:false, unfurl_media:false}`.

Exit: 0 `posted <ts> in <thread>` (stdout); 1 refused/failed/duplicate (stderr; duplicate says `refused: an equal line
was posted at <ts> (<claim path>)`); 2 configuration. A `ready` line also files the PR's verdict ask on Linear
(`ready_ask` 6906).

### 2.4 `apply-default` (8797–9183)

`crew apply-default [--dry-run]`, also run by every tick on `CREW_READDRESS_HOST` (`tick_apply_default` 15079).
`apply_due` (8956): an open ask with `tier == 'T1'` (an untiered ask is never applied), a question, a default, a
readable by-date, and `now >= by + 3h` (`APPLY_AFTER`). One per key `apply_key` = `apply:<issue>:<sha256 as ask_key>`
(8841); skipped if any comment already carries `Key apply:<…>`. Left to the planner (`_apply_left` 8906) when: an owner
not in crew's people; attachments unread; an attached GitHub PR merged/closed/unreadable; any comment after the ask by
an owner, a backup or an unmappable author that is not crew's own ask comment or a pure ruling; a later `ruled` line
that names the ask's label or answers no ask; or its own ruling would not close exactly this ask.

Written comment (`apply_lines` 8858):

```
ruled NEW-1 Q3: default applied: <default> (engine, default)
Applied at the by-date plus three hours (rulings.md §1); the owner reverses it with a later ruling (§3). Key apply:NEW-1:<sha>
```

Slack line in `rulings`, `--extra <apply key>`: `ruled <@owner…> NEW-1 Q3: default applied: <default[:160]> (engine, default)`.
Ordering: re-read issue (`_apply_reread`), write `<state>/apply-default-owed/<key>.json`, comment, post, settle.
Lock `<state>/apply-default.lock`. Output lines `applied: …`, `left <about> to the planner: <why>`, final
`applied N · left M (<why> n, …)`. Exit 0; 1 a step failed or locked; 2 wrong host or no credential.

### 2.5 `readdress` (8636–8796)

`crew readdress [--dry-run]`, run by the supervisor after each sitting on `CREW_READDRESS_HOST` (not by the tick).
For each `due_asks` entry: with backups, one Linear comment (the readdress copy form in 1.2) and a `rulings` `?` line
`? <@b1> <@b2> <about>: <q[:160]> · T2 (cc <names>)` with `--extra <ask key>`; for uncovered owners an `alarms` line
`alarm · t2-ask: <about>: <q[:100]> unanswered an hour after the <MM-DD HH:MM ET> sitting; <why> → <@…>`. A verdict ask
moves only while its verdict is owed. Lock `<state>/readdress.lock`. Exit 0/1/2 as apply-default.

### 2.6 Commands Switchboard could call unchanged

| Command | Use | Needs | Output / exit |
| --- | --- | --- | --- |
| `crew lint LINE` | validate a projection | nothing | `ok`/refusal; 0/1 |
| `crew post THREAD LINE [--extra K]` | project `?`/`ruled` | `SLACK_USER_TOKEN` (person's xoxp), `<state>` | 0/1/2 (2.3) |
| `crew needs [--person N]` | person's list as text | `LINEAR_API_KEY`, `gh` | block (1.5); 0/1/2 |
| `crew apply-default [--dry-run]` | T1 defaults | `CREW_READDRESS_HOST` = this host, Linear + Slack + `gh` | 0/1/2 |
| `crew readdress [--dry-run]` | move missed T2 asks | same | 0/1/2 |
| `crew note SUBJECT FILE\|- --loop L [--person P]` | one hand-off comment `hand-off · <fleet loop> · <ISO>` per author per subject, edited in place, ≤ 4096 bytes | Linear key or `gh` | `note created\|edited on X: comment <id>`; 0/1 (`refused: …`) |
| `crew job-context SUBJECT [--json]` | open asks + rulings + note for one subject, ≤ 12 KB | Linear, `gh` | exit 1 on anything unread |
| `crew status --mine --loop L [--json]` | one loop's PRs, asks, rulings, controls | Linear, `gh` | report |

All run as `python3 -I scripts/crew/crew.py …` from a platform checkout (they read files under `ROOT`, e.g. skills,
`docs/protocol/defaults-*.md`). `--worktree PATH` before the command changes the root.

---

## 3. Hosting loops (`crew agent --tick`, 12936–16180)

### 3.1 Files

- Policy: `<state>/agent/policy.json` (`load_host_policy` 13041):
  `{"hosts": {"<HOST>": {"person": "Michael", "email": "m@x", "repositories": ["platform"], "permission_mode": "...",
  "harness": "claude", "watch": false, "jobs_cap": n, "loops": {"b2": {"skill": ".claude/skills/crew-builder/SKILL.md",
  "harness": "claude|codex", "permission_mode": …, "mode": "loop|jobs", "ceiling_minutes": n}}}}}`.
  HOST is `socket.gethostname().split('.')[0].upper()` (`host_name` 446), matched case-insensitively; a host missing
  refuses the tick. Every skill file must exist under the checkout root. One person per host entry.
- Records: `<state>/<person>@<HOST>-<loop>.json` = `{person, host, loop (local name), rev, started_at, stopped_at,
  code?, reset_at?, by?, requests_since?}` (`valid_record`, `start` 624, `stop` 714). Written by the loop itself via
  `crew start` / `crew stop --code` / `crew post roster 'stopped · …'`, and by the tick for its own stops.
- `<state>/agent/history.json` `{loop: [launch stamps]}`; `<loop>.resume.md` (resume note, ≤ 4 KB, ends with the
  `learned` line); `tick-applied.json`; `host-check.json`; `controls.cache.json` / `crew-controls.json`; `nudge/<session>.txt`;
  lock `<state>/agent/tick.lock`.

### 3.2 Names, skills, prompt

- Loop key = local name (`b2`, `reviewer-2`, `planner`); fleet-wide name `<person lower>-<local>` (`fleet_loop` 383).
- Role (`loop_role` 15854): from the skill path `crew-<role>/SKILL.md` (`ROLE_SKILL`), else from the name (`b\d+` builder,
  `r\d+` reviewer, …). Skill per role: `.claude/skills/crew-<role>/SKILL.md` for builder, briefer, planner, reviewer,
  qa, scheduler, supervisor (`PROMPT_ROLES` 16178).
- `launch_prompt` (13108): `You are crew loop <fleet name> on <HOST>, started by <Person>. Follow the role skill at <skill>.`
  plus ` Resume from the note at <state>/agent/<loop>.resume.md.` on a resume.
- `launch_argv` (13124): `claude --bg -n <loop key> [--permission-mode M] --disallowedTools=AskUserQuestion "<prompt>"`,
  cwd = checkout root. Loop's `permission_mode` key wins over the host's when present (`null` clears).

### 3.3 Session state

- `claude agents --json` (`agent_sessions` 13132): list of `{name, sessionId, id, kind, status, state}`. Matched by
  `name == loop key`. `stop_handle` uses short `id`. Closable: `kind == background` and `status in (idle, waiting)` →
  `claude stop <id>`; no status and `state == blocked` → `claude rm <id>`.
- Context (`context_tokens` 15563): `<CLAUDE_CONFIG_DIR|~/.claude>/projects/*/<sessionId>.jsonl`, exactly one; last 8 MB;
  last main-thread (`!isSidechain`) `type: assistant` entry's `usage.input_tokens + cache_read_input_tokens +
  cache_creation_input_tokens`.
- Resume note fresh (`resume_note_fresh` 15592): readable file, mtime ≥ the live record's `started_at`.

### 3.4 Per-loop decision (`agent_plan` 13200; `restart_action` 12967)

Unreadable record anywhere → refuse. Only records of this host and the policy's person count.

1. Jobs-mode loops → `job_step` (reviewer/qa only; skipped when `"watch": true`, `crew watch` owns them). Out of scope
   for a first port; flagged.
2. `fleet` wants no loop of this number → `stop (off, by: fleet)` if live; parked → record `off` only.
3. Live → `shift_step` (13184): session ≥ 8 h (`SHIFT`) and fresh resume note → `rotate` code `shift`; ≥ 8 h without
   note → `keep` + warning; else `keep`.
4. Not live → `restart_action(code, history, now, reset_at)`:

| Last stop code | Action |
| --- | --- |
| `shift`, `error: context` | `resume` from note (alarm if note missing) |
| `parked: <c>` | before `reset_at` (stop + 1 h): `wait`; after: `resume`; no reset → alarm |
| `limit` | before reset: `wait`; after: `restart`; no reset → `alarm` |
| none (no record / bare stop), `host`, `error`, `error: <clause>` | `restart` at once; ≥ 3 launches in the last hour → `alarm` |
| `manual`, `duplicate`, `stale`, `off`, `done`, `order 66`, `host: credential X`, `host: permission`, unknown | `hold` (person only) |

   Overrides: `off` with `by: fleet` and no reset, wanted by the fleet line → as `error`. `order 66` after a good read
   with no open order 66 → `restart` (`order66_lifted_action` 12957). Parked on `pullable|requests|linear`
   (`PROBED_CONDITIONS`) before its return time → probe via `crew wait`'s probe once per condition per tick; held →
   `resume` (3/h limit). Launched within 10 min (`LAUNCH_GRACE`) with no `crew start` since → `pending`.
   Before a restart: exactly one closable session of the name → close it first (under the record lock); any other
   live session of the name → `alarm … live session <id> with no record`.
5. Live records whose loop is not in the policy → `stop`.

Then, in order (`agent_tick` 14995 `plan`):

- `rotation_steps` (15615): a `keep` with exactly one session at ≥ ceiling (`ROTATE_AT_BUILDING` 300,000 for
  builder/briefer, `ROTATE_AT_WAITING` 200,000 otherwise) → `rotate` code `error: context` if fresh note, else `keep` +
  warning + nudge file text `crew tick: <loop> at N tokens ≥ C: rotation due, … write it to <note>, the next tick rotates. …`
  (delivered by the `crew nudge-hook` PostToolUse hook).
- `idle_steps` (15655): session `idle` and transcript untouched ≥ 80 min → `keep` + warning (never stop).
- `dead_turn_steps` (15704): transcript's last main entry is an `isApiErrorMessage` assistant turn and untouched ≥ 15 min
  → `continue`: `claude stop <id>` then `claude --bg --resume <sid> -n <loop> --disallowedTools=AskUserQuestion continue`
  (counts as a launch; 3/h limit → warning).
- `codex_steps`: a Codex loop's launch becomes `alarm` printing the prompt.
- `gate_steps` (15512): open `order 66` (issuer Michael/Dhaval/Oscar) → every live loop `stop (order 66)`, launches
  `hold`; an applying `drain` or unreadable controls → launches `hold`, rotations held as `keep`.
- `host_check_steps` (15922): per wanted role, `ROLE_CREDENTIALS` (4915; builder: gh, circle, linear; reviewer: gh,
  circle; qa: gh, e2e, linear; planner/briefer: linear); fail once → hold role launches; twice in a row → stop live
  loops `host: credential <name>`.
- `login_steps` (13553): if any step runs `claude --bg`, check the daemon's login (`claude daemon status` + its log's
  last `[supervisor] auth:` line, else `claude auth status --json`); none → hold all launches + `alarm daemon`.

Apply (`apply_steps` 14941): `stop`/`rotate` → `claude stop <id>` then record the code (`off` default); launches →
history appended before running `claude --bg`, removed if it fails cleanly; first answer checked for
`Not logged in` (`check_login`).

Tick framing: `--apply` skips (`skip: last applied tick …`) inside the controls' `tick` (default 20 min, max 1 h,
30 s early) since `tick-applied.json`; scheduled every 5 min by cron/launchd. After the steps it posts owed roster
lines (`roster_lines_due` 14887: first `heartbeat · <Person>-<loop>: started · protocol N · HOST` within an hour of start;
`stopped · <Person>-<loop> (<code>)` within an hour of a stop; hourly `heartbeat · <Person>-<loop>: running|no session · HOST · from the tick`),
comments `learned` lines from fresh resume notes on NEW-1731 under a deterministic UUID, and runs apply-default.
Exit 0; 1 on any alarm, failed step or unreadable controls; refusals print `refused: …` exit 1.

### 3.5 Stop codes (`STOP_CODES` 649, `STOP_CODE_FAMILIES` 655)

`limit` (`--reset ISO`; line `limit, resets 17:00 ET · <iso>`), `host`, `error`, `error: <clause>`, `error: context`,
`shift`, `host: permission`, `host: credential <name>`, `manual`, `duplicate`, `stale`, `off` (`off, back T`), `done`,
`order 66`, `parked: checks|review|stage-deploy|queue|requests|pullable|linear` (return time stop + 1 h).

### 3.6 Per-person / per-host rules

- Only the policy's person's records on this host; another person's same-named loop is neither kept nor stopped.
- `fleet · <email>: <role> <n>, …` (controls): wants loops numbered 1..N of that role from this host's policy, found by
  the policy `email`; two loops of one role and number refuse the tick.
- Controls source: the route `GET {JO_API_URL}/orgs/{JO_ORG_ID}/crew-controls` (`JO_CREW_API_KEY`) when all three env
  vars are set, else the single Linear document titled `crew controls` (`parse_controls` 15345).
- One `--apply` at a time per state dir (`tick.lock`); the readdress/apply-default/needs-post host is unique fleet-wide.

---

## 4. Fleet and status reads

- `crew status` (no flag, `status` 863): this machine's records:
  `loops on this machine:` then `  <Person>@<HOST> <loop>: live <age> · protocol <rev>` or `stopped <stamp>`;
  with `--slop FILE` also last event per loop from an export.
- `crew status --line` (`roster_lines` 396): one `loops · <Person>@<HOST>: builder ×2, reviewer · protocol 9 · HH:MM UTC`
  per person/host from live records; refuses (exit 1) on unreadable records, mixed revisions or no records.
- `crew status --fleet` (`status_fleet` 2198, `fleet` 2127): reads the `roster` thread with `conversations.replies`
  (`SLACK_USER_TOKEN`, needs `channels:history`), paging by `oldest`. Prints `fleet (roster thread):` then per loop
  from `roster_loops`: `  <Person>@<machine> <loop>: live since <stamp>|stopped <stamp>|parked (<cond>) since <stamp> · <work> · <age> ago: <last event[:120]>`,
  then fleet-wide names only seen in protocol-9 lines: `  <name>: <state|parked (<cond>)> · heartbeat <age> ago · <rest>`.
  Loops stopped > 24 h ago are left out. `--ready-empty [--hours N]` prints `readyEmptyShare: …` instead. On
  `missing_scope` it falls back to `--slop FILE`. Exit 0; 1 Slack refused/unreachable; 2 no token or thread.
- `crew_roster` is an alias of `status --fleet`. `roster-import` publishes the same as `crew-roster-v1` to the Jo org.

---

## 5. Flags and ambiguities

1. `needs` lists untiered past-due asks as `T1-past`, but `apply-default` applies only explicit `T1`: an untiered ask
   never gets its default.
2. The Linear scan finds issues only by a `T1`/`T2` substring in some comment.
3. `need_alarms` reads only this host's `<state>/posted` claims: a native reimplementation sees no alarms unless it
   shares the crew state dir or posts alarms itself.
4. `BACKUPS` covers six people; asks to anyone else alarm instead of moving. people.md's tables are richer than the
   constant.
5. `_person_ruled` accepts `on <anything> rec(ommendation)`, but `RULED_HOW` (lint/post) needs `on <hyphenated-loop>'s rec`.
   A native writer must use the stricter form, with a fleet-wide loop name, so both readers agree.
6. Verdict asks drop from `needs` once the `verdict` status is green, whatever the Linear comments say; a Linear
   `ruled` line on one closes it in `open_asks` even with no GitHub approval.
7. Owner names are kept verbatim: `Cameron` (from `PERSON_OF_LOGIN`) and `Cam` (from `HANDLES`) are different people
   to the list.
8. The tick and a second actuator on one host would both launch: share `tick.lock` or own the host's policy alone.
9. `keep` trusts the record: a loop that died without `crew stop` stays `keep` (heartbeat says `no session`).
10. `alarms` thread ts is not in the code; it must come from `<state>/config.json`.
11. `(NAME, in writing)` cannot tell a person from a loop under the same Linear key (NEW-1610 open).
12. Jobs mode (`"mode": "jobs"`, `crew watch`, 13734–14848) is a second launch path for reviewer/qa; not covered here.
