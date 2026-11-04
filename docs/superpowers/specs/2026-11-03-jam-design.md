# 047 Jam: an open chat about one repo that ends in a spec or a note

**Date:** 2026-11-03. **Status:** design approved by the operator in brainstorming (2026-11-03). No code yet.
**Roadmap item:** [047](../followups/README.md#047--jam-an-open-chat-about-one-repo-that-ends-in-a-spec-or-a-note), top priority.
**Related:** 048 (Agents tab and terminal look), 049 (install an MCP server from chat), the [Workspace UI spec](2026-10-28-workspace-ui.md) (transcript, stream, session states).

## 1. Intent

In the operator's words: *"I wanna have an open chat where I chat with agent or orchestrator if I wanna jam on something based on one repo and then get results in specs, md file or output from the chat. (this is separate chat from orchestrator)"*.

**Decisions made in brainstorming:**

| Question | Decision |
|---|---|
| Who the operator talks to | **A fresh jam agent** per jam: its own session, knows only its repo, no tools that act. Not the orchestrator. |
| How output comes out | **Distil on click**: free chat; a button asks the agent to write a spec, note or roadmap item from the whole thread; the draft is revised by chatting and published by Core. |
| Draft or PR | A draft in the app until the operator clicks **Publish**; Publish opens a PR. |
| Spec format | The format of `docs/superpowers/specs/` (the Planner's input), so a spec can go straight to a composed delivery. |
| Jams on the side (operator, 2026-11-03) | *"After jamming I wanna be able to have it on the side, so chat can be always clean (like a new session) and when I click on the jam session again it pulls out the session that we stored."* Jam is two panes: a sidebar of stored jams and, on the right, a clean new-jam screen whenever Jam is opened. Reopening a jam loads its stored transcript and outputs and resumes its stored agent session (§4, §8). |

**Success looks like:** the operator opens a jam on a repo, talks for 10 to 30 minutes, clicks **Spec**, revises it twice in chat, clicks **Publish** and gets a PR with one markdown file. Nothing appeared in the orchestrator chat, and no other agent was started or steered.

**Assumptions (operator may correct):** a jam is for thinking, never for changing code; outputs are made only on request, not every turn.

## 2. Approach

A jam is a **task with `workflow: "jam"`** and **one long-lived agent run** in a read-only checkout. It reuses what already exists:

| Need | Reused from |
|---|---|
| Starting, resuming, stopping the agent; account moves on a limit | `RunManager` (`core/runs.py`), the capacity scheduler |
| Full transcript, live stream, send, stop | `web/transcript_api.py`, `POST /runs/{id}/send`, `/stop` |
| Session state word (running, quiet, waiting, idle, failed, ended) | `web/workspace_api.py` `session_state` |
| A detached checkout of the default branch | `core/worktrees.py` (the detached checkout used for plan, check and review workspaces) |
| Untrusted text in prompts | `workflow/prompting.py` `fence` |
| Secrets scan before anything leaves the machine | `workflow/exfil_scan.py` `secrets_in` |
| Opening a PR | `workflow/github_pr.py` `create_pr`, `orchestrator/push_branch.py` `open_pr` |

Rejected: a separate light chat service calling the model directly (duplicates transcript, streaming and accounts, and cannot read the repo with tools); a thread inside the orchestrator chat (the operator chose a fresh agent).

## 3. Data (one migration)

**`jams`**

| column | type | notes |
|---|---|---|
| `jam_id` | text pk | `j_<hex>` |
| `task_id` | text | the jam's task (`workflow = "jam"`) |
| `repo` | text | repo alias |
| `title` | text | operator-given, else the first message's first 60 characters |
| `base_sha` | text | the checkout's commit; changes on Refresh |
| `created_at`, `archived_at` | text | archive hides the jam; nothing is deleted |

**`jam_outputs`**

| column | type | notes |
|---|---|---|
| `output_id` | text pk | `o_<hex>` |
| `jam_id` | text | |
| `kind` | text | `spec`, `note`, `roadmap` |
| `version` | int | 1, 2, ...; a revision is a new row, never an update |
| `title`, `slug` | text | slug is `[a-z0-9-]{3,60}`, Core-checked |
| `markdown` | text | at most 200 KB |
| `status` | text | `draft`, `published`, `sent` |
| `pr_url`, `branch`, `path` | text | set on publish |
| `created_at` | text | |

A jam's runs are the runs of its task, as for any task, so 048's Agents list and the Workspace tree see them without new queries.

## 4. The session

- **Checkout:** a detached checkout of the repo's default branch at the current remote head, under the worktree root, registered like other workspaces. **Refresh to latest main** fetches, makes a new checkout at the new head, points the next turn at it and releases the old one. The agent is told the new `base_sha` in its next prompt.
- **Tools:** the read-only profile (`runtimes/tool_profiles.py` `READ_ONLY_TOOLS`). No Write or Edit, no web tools, no `Task` subagents, no gh, no credentials, no MCP (049 adds MCP later). Egress: none beyond the model API.
- **Persona:** a new seed persona `jam` in `personas_seed.yaml`: a thinking partner for one repo. It reads the code to ground its answers, says when it has not checked something, proposes alternatives, and never claims to have changed anything.
- **Account:** chosen by the capacity scheduler like any run; a limit moves the run to another account (existing behaviour).
- **Lifecycle:** after each turn the run is `idle`, and the operator's next message goes to the same session. A run that ended (Stop, Archive, the idle stop, a restart, an account limit) is followed by a new run that **resumes the stored runtime session** (the previous run's session id) on the account that holds it; the scheduler prefers that account. **Archive** stops the run and releases the checkout; the jam is read-only in the Archived group until **Unarchive** (the task stays open, nothing is deleted). A jam with no message for 7 days is stopped (not archived) and its checkout released; a new message re-creates the checkout at the same `base_sha` and resumes.
- **Resume fallback (operator, 2026-11-03):** when the stored session cannot be resumed (the account that holds it is out, the runtime refuses the session id, its files are gone), Core starts a fresh session of the jam persona, seeded with Core's recap of the stored transcript (the last 40 turns, at most 60 KB, fenced `jam_recap`) and the latest version of the newest 3 drafts (fenced `jam_draft`), then the waiting messages. The transcript of that run starts with one system line, "continued in a new session". Nothing stored is lost.
- **Prompts:** the operator's messages go in as the operator's (the existing `[operator]` source). Nothing from the orchestrator reaches a jam.

## 5. Distil and revise

The Outputs panel has three buttons: **Spec**, **Note**, **Roadmap item**. A click sends the jam's run a Core-written turn:

- the kind's template (spec: the section layout of this file; note: title, summary, body; roadmap item: the item layout of `followups/README.md` with problem in the operator's words, idea, done looks like, open questions);
- "write it from the whole conversation; mark anything the operator did not decide as an assumption";
- the reply format `switchboard.jam_output/1`: `{schema, kind, title, slug, markdown}`.

Core validates the reply (pydantic in `workflow/schemas.py`, same pattern as `plan/1`). A reply that fails validation gets **one** retry with the error quoted; a second failure stores the raw text as a `note` draft with a visible "could not format" mark, so nothing the agent wrote is lost.

**Revising:** while a draft is open, the composer shows "revising: <title> v<n>". A message then goes in with the current draft fenced as data and asks for a full new `jam_output/1`. The result is version n+1. The panel shows the latest version, with a version picker and a diff against the previous one. The operator can switch the composer back to plain chat at any time.

## 6. Publish, send, download

**Publish** (spec, note, roadmap), done by Core:
1. Run `secrets_in` on the markdown; any hit blocks with the masked lines shown.
2. Fetch, then create branch `sb/jam-<jam_id>-<slug>` from the remote default branch head.
3. Write the file:
   - spec: `docs/superpowers/specs/<date>-<slug>-design.md`;
   - note: `docs/notes/<date>-<slug>.md`;
   - roadmap: Core takes the next free item ID from `docs/superpowers/followups/README.md` (highest `### NNN` plus one), rewrites the heading with it, and inserts the section before the `## Done` heading. A repo without that file refuses roadmap publish with a plain reason.
   - An existing path gets a `-2`, `-3` suffix; nothing is overwritten.
4. Commit as the daemon's git identity, push, open the PR (title: the output's title; body: the first paragraph and "From jam <title>"), store `pr_url`, set `published`.
5. Publishing a later version of the same output pushes a new commit to the same branch and PR while that PR is open; after it is merged or closed, a new branch and PR.

**Send as task:** posts a message into the orchestrator chat **as the operator** (the operator clicked), with the draft fenced as data: "Brief from jam <title>:" plus the fenced markdown. The orchestrator handles it like any operator message. Status becomes `sent`. Any output kind can be sent; a spec is the usual one.

**Download .md:** always available for any version; no state change.

## 7. API

| Method and path | Does |
|---|---|
| `POST /jams` `{repo, title?}` | create the jam, its task and checkout; does not start a run until the first message |
| `GET /jams?repo=&archived=` | list, newest activity first, with state word and last line |
| `GET /jams/{id}` | the jam, its current run id, `run_ids` (every run, oldest first: the stored conversation is their transcripts in order, through `/runs/{id}/transcript`), and its outputs (latest version of each) |
| `POST /jams/{id}/messages` `{text, revising?: output_id}` | start or resume the run with the operator's turn |
| `POST /jams/{id}/distil` `{kind}` | the distil turn of §5 |
| `GET /jams/{id}/outputs/{output_id}/versions` | all versions |
| `POST /jams/{id}/outputs/{output_id}/publish` `{version}` | §6 publish |
| `POST /jams/{id}/outputs/{output_id}/send` `{version}` | §6 send as task |
| `POST /jams/{id}/refresh` | §4 refresh to latest main |
| `POST /jams/{id}/archive` | stop the run, release the checkout, move the jam to Archived (read-only) |
| `POST /jams/{id}/unarchive` | back to the active list; the next message resumes the stored session |

The transcript, its stream and Stop are the existing `/runs/{run_id}/...` endpoints. All writes check same-origin (`web/auth.py`), like every other write.

## 8. UI

- **Nav:** a **Jam** entry beside Chat. Jam is a two-pane place (operator, 2026-11-03).
- **Sidebar (left):** the stored jams, newest activity first, grouped by repo, with a search box (title and last line), each row's state dot and output chips (`spec v3 · PR`). **New jam** sits at its top. Archived jams are in a collapsed **Archived** group at the bottom, still clickable, read-only until **Unarchive**. There is no separate list page.
- **Right pane, new jam:** opening Jam (the nav, or New jam) always shows a clean new-jam screen: a repo picker and an empty `❯` composer. The first message creates the jam (`POST /jams`, then the message) and it appears in the sidebar at once; the URL becomes `/jam/<id>`.
- **Right pane, a stored jam:** clicking a sidebar row loads that jam's stored transcript (every run of its task, oldest first, each message a run was given included, with the dim "continued in a new session" lines) and its Outputs panel; the URL is `/jam/<id>` (bookmarkable). The next message resumes its stored session (§4).
  - the transcript in the terminal style of 048 (`●` agent lines, tool lines folded, monospace tables), with a `❯` composer; until 048 ships it uses the current hybrid style.
  - the **Outputs** panel: the three distil buttons, the latest draft rendered as markdown, version picker, diff, **Publish**, **Send as task**, **Download .md**, and the PR link once published.
  - header: repo, `base_sha` (short) with **Refresh to latest main**, account, state word, **Stop**, **Archive** / **Unarchive**.
- **Phone:** the sidebar is a drawer; the Outputs panel is a second tab; the composer stays at the bottom.
- Every string from the agent is rendered through the existing markdown component (no raw HTML).

## 9. Errors

| Case | Behaviour |
|---|---|
| Account limit mid-turn | the existing move to another account; the turn resumes there |
| No account free | the message is queued; the jam shows "waiting for an account" |
| Bad `jam_output/1` twice | raw text saved as a `note` draft marked "could not format" |
| Secrets found on publish | publish blocked; masked lines shown; the operator edits by chat |
| Push or PR fails | the draft stays `draft`; the error is shown with Retry |
| Checkout gone (cleanup ran) | re-created at the jam's `base_sha` on the next message |
| Repo removed from config | the jam is read-only: transcript and outputs readable, no new turns |

## 10. Tests

- **E2E worlds** (fake runtime, fake gh), with committed artifacts as for the Workspace slices:
  0. the session: the first message starts a detached read-only run; a message while idle goes to the same session; after a stop the next run **resumes the stored session**; with the holding account out, and with a runtime that refuses the session, a fresh session starts seeded with the recap and the drafts and the transcript says "continued in a new session"; archive is read-only until unarchive, which resumes;
  1. create a jam, two chat turns, distil a spec, revise once, publish: one branch, one file at the spec path, one PR, two versions stored;
  2. a bad reply then a good one (one retry), and two bad replies (raw note draft);
  3. secrets in the draft block publish;
  4. roadmap publish takes the next free ID and inserts before `## Done`;
  5. send as task puts one fenced operator message in the orchestrator conversation and starts no run in the jam;
  6. the jam run's tool profile has no Write, web, gh or MCP; a jam turn never reaches the orchestrator.
- **Vitest** (pure pieces, tests first): slug check, next roadmap ID, version diff, output chip text.
- **Playwright Look** at phone and desktop width: jam list, jam view with a draft, publish done; screenshots and axe.

## 11. Not in v1

- reading a second repo in one jam;
- attachments in a jam (waits for 039, retention);
- web search and MCP tools (049);
- a live doc updated every turn (rejected in brainstorming: cost and noise);
- jams on Telegram.

## 12. Slices (one PR each)

1. Data and API: migration, `jams` service, create, list, messages, archive, the `jam` persona and tool profile; E2E world 6.
2. Distil and revise: `jam_output/1`, the retry, versions; E2E world 2.
3. Publish, send, download, refresh; E2E worlds 1, 3, 4, 5.
4. UI: nav, list, jam view, Outputs panel, phone tab; vitest and Look.
