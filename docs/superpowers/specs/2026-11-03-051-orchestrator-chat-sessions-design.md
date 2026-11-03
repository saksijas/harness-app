# 051 Orchestrator chat sessions: a clean chat, past sessions on the side

**Date:** 2026-11-03. **Status:** design written under the operator's standing approval to work autonomously ("lets get the specs for all and create PRs and then we can work on them one by one"). The direction came from the operator in chat; every open question has a default, listed in §10. No code yet.
**Roadmap item:** [051](../followups/README.md#051--orchestrator-chat-sessions-a-clean-chat-and-past-sessions-on-the-side). **Builds on:** [047 Jam](2026-11-03-jam-design.md), for its sidebar and its resume-or-seed fallback. **Related:** 048's terminal look and its `agent_sessions` registry.

## 1. Intent

In the operator's words, first about Jam: *"after jamming i wanna be able to have it on the side, so chat can be always clean (like a new session) and when i click on the jam session again it pulls out the session that we stored"*. Then, asked whether the orchestrator chat should work the same way: *"yes pls orchestrator has same treatment"*.

**Success looks like:**
- The operator clicks **New session** in Chat and sees an empty thread.
- Yesterday's thread is in the sidebar. Clicking it shows all of its messages and attachments, and sending there continues that conversation.
- The orchestrator still knows the live state of tasks in any session.
- Telegram keeps working with no change for the operator.

**Assumptions:** a session is about the conversation, not the work. Tasks, decisions and notices are global and are never split by session.

## 2. What exists today

| Piece | Where | Note |
|---|---|---|
| Messages | `messages` table, `Core.conversation(before, limit)` in `core/service.py` | one thread: rows `user_to_orch` / `orch_to_user`, no session column |
| The brain's session | kv `orchestrator.session_id` (`SESSION_KEY`) and `orchestrator.session_account` in `orchestrator/agent.py` | one resumed Claude session for user wakes; set from `reply.session_id` after each turn |
| Fresh start | `_fresh = True` plus `_note` ("you start fresh from the status snapshot below") | used when the session cannot move accounts or after a failed resume |
| Session move between accounts | `_carry_session` with `accounts.move(sid, holder, alias)` | copies the transcript into the new account's config dir |
| Non-user wakes | `_attempt_fresh`, `_attempt_fresh_user` | always fresh sessions, never stored in `SESSION_KEY` |
| Chat UI | `pages/Chat` and `components/chat/*` (look B), the `/conversation` and `/chat` routes in `web/api.py` | no sessions |

## 3. Data (one migration)

```sql
CREATE TABLE chat_sessions(
  id TEXT PRIMARY KEY,               -- "cs_<12 hex>"
  title TEXT NOT NULL,               -- the first user message's first 60 chars; editable
  title_set INTEGER NOT NULL DEFAULT 0, -- 1 once the operator renamed it
  runtime_session_id TEXT,           -- the brain's Claude session id for this thread
  account TEXT,                      -- the account that holds that session's files
  started_at TEXT NOT NULL, last_at TEXT NOT NULL,
  archived_at TEXT);
ALTER TABLE messages ADD COLUMN chat_session_id TEXT;   -- null only for non-chat directions
CREATE INDEX messages_chat_session ON messages(chat_session_id, rowid);
```

Migration step:
- one row `cs_legacy`, titled "Before sessions", with `runtime_session_id` and `account` taken from the current kv values;
- every existing chat message gets `chat_session_id = 'cs_legacy'`;
- kv `chat.current_session = 'cs_legacy'`.

After that, `SESSION_KEY` and `orchestrator.session_account` are read and written only through `core/chat_sessions.py`:
- `current() -> ChatSession`, `new() -> ChatSession` (sets `current`);
- `switch(id)`, `set_runtime(id, session_id, account)`;
- `rename(id, title)`, `archive(id)`, `list(archived=False)`.

The two kv keys stay as a mirror of the current session's runtime values, so code that reads them keeps working. One function writes both the kv mirror and the table.

## 4. The current session

- Exactly one session is **current** (kv `chat.current_session`). Every inbound message from the web composer, Telegram or another channel lands in the current session. The orchestrator's replies and its notices in the chat stream (compose wakes, PR-watch notes, outage lines) also land there.
- The web composer always sends to the session on screen. If that session is not the current one, sending first makes it current (`switch`), then sends. So the session you type in is the one the brain resumes.
- **Telegram** always talks to the current session. Switching on the web moves Telegram with it. A dim line in that session's thread says "Telegram now talks to this session".

## 5. New session

`POST /chat/sessions` (also the **New session** button, and `/new` on Telegram):
1. if the brain is open on the old session, close it (`_close_brain`);
2. `chat_sessions.new()` makes the new session current, with no `runtime_session_id`;
3. the next user wake starts a fresh session (`_fresh = True`) whose first prompt carries the status snapshot. That path already exists, with the note "This is a new chat session. The status snapshot below is the current state." in place of the move-failure note;
4. the new session's `runtime_session_id` is set from `reply.session_id` after its first turn.

No message is moved or deleted. The old session keeps its `runtime_session_id` and can be continued later (§6).

## 6. Continue an old session

Sending in a past session (§4 makes it current first):
- **Resume** its stored `runtime_session_id`. If its `account` is not the one the scheduler picks, the existing `_carry_session` copies it over first.
- **Fallback**: if the resume fails (files gone, the move failed, the runtime refused), Core starts a fresh session. Its first prompt carries the status snapshot and Core's summary of that thread: the last 40 messages fenced as data, each cut to 1 KB, oldest first. The thread shows one dim line, "continued in a new session". The new id replaces the stored one. This is the same fallback as 047 §4.
- The status snapshot is added to the first prompt of **any** resumed session older than 1 hour, so the brain never acts on stale task state.

## 7. API

| Method and path | Does |
|---|---|
| `GET /chat/sessions?archived=` | list, newest `last_at` first: id, title, started_at, last_at, message count, current |
| `POST /chat/sessions` | §5 new session; returns it |
| `PATCH /chat/sessions/{id}` `{title?, archived?}` | rename, archive or unarchive (the current session cannot be archived; it answers 409 "start a new session first") |
| `POST /chat/sessions/{id}/current` | §4 switch |
| `GET /conversation?session=&before=&limit=` | as today, filtered by session; `session` defaults to the current one |
| `POST /chat` | as today; the body gains `session` (optional, default current) and switches first when it differs |

All writes check same-origin. Events: `chat.session_started`, `chat.session_switched`, `chat.session_renamed` (subject `chat_session`). The UI refetches the list on them.

## 8. UI

- Chat becomes two panes, the same component as the Jam sidebar (`SessionSidebar`, built in 047 and made generic here if 047 did not already):
  - **left:** **New session** at the top; sessions grouped Today / Yesterday / This week / Older, each with title, last time and a dot when it is current (the one Telegram talks to); search over titles; Archived collapsed at the bottom. On a phone it is a drawer.
  - **right:** the thread, look B or 048's terminal look. A header carries the title (click to rename), "current" or a **Make current** link, and the message count.
- URL `/chat` opens the current session, and `/chat/<id>` opens a past one.
- Decision cards, the attention bar and notices are global. They show in whichever session is on screen and are never filed under a session (decision D3).

## 9. Errors

| Case | Behaviour |
|---|---|
| New session while a user wake is running | the button waits for the turn to end (spinner "finishing the current reply"), then switches |
| Switch while a wake is running | the same |
| Resume fails | §6 fallback, one dim line |
| No account ready | the existing outage message, in the current session |
| Migration on a database with no chat messages | `cs_legacy` is still created, empty and current |

## 10. Decisions made by the agent (operator may override)

| # | Decision | Why |
|---|---|---|
| D1 | No automatic new session after a quiet gap; only on click or `/new` | the operator asked for a clean chat on demand; surprise splits would hide context |
| D2 | One current session; Telegram always follows it | channels have no session picker; one rule is easy to predict |
| D3 | Decisions, notices and the attention bar stay global | a pending question must never hide in an old thread |
| D4 | Old messages migrate into one "Before sessions" session that keeps the current runtime session | nothing is lost, and the next message continues today's conversation |
| D5 | A resumed session older than 1 hour gets the status snapshot in its first prompt | the brain must not act on stale state |
| D6 | The fallback summary is the last 40 messages fenced, not a model summary | Core data, no extra model call |
| D7 | Non-user wakes stay fresh sessions, and their chat lines land in the current session | today's behaviour; only the filing is new |

## 11. Tests

- **E2E worlds** (fake brain):
  1. migration: old messages are in `cs_legacy`, current, with the runtime id kept;
  2. New session: the next user wake opens a fresh session with the snapshot note, and the old session keeps its id;
  3. send in a past session: it becomes current and the brain resumes its stored id;
  4. resume refused: one fresh session with the 40-message seed and the dim line;
  5. a Telegram message after a web switch lands in the switched-to session;
  6. a compose wake during a session writes its chat line into the current session only;
  7. archiving the current session is 409.
- **Vitest:** the date grouping, the title from the first message, and the current-dot rule.
- **Playwright Look** at phone and desktop width: sidebar with three sessions, a past session open, the drawer on a phone, axe.

## 12. Slices (one PR each)

1. **Data and brain:** migration, `core/chat_sessions.py`, the kv mirror, new and switch in the orchestrator, `/new` on Telegram, the API; E2E worlds 1–7.
2. **UI:** the sidebar in Chat, routes, rename, archive and the Make current link; vitest and Look.
