# Switchboard M2b: laptop and phone dashboard — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** I watch and steer agents from a laptop or phone browser: what every agent is doing right now, its questions, the orchestrator chat and the queue, behind Tailscale **and** Google sign-in.

**Architecture:** The daemon gains Google sign-in (OIDC code flow with PKCE, server-side sessions through Core), a typed read API, a server-sent-events stream of `events` rows, tool-call activity records (`run.tool`, `orchestrator.tool`), an optional Web Push channel next to Telegram, and serves a React + Vite + TypeScript PWA built into `switchboard/web-ui/dist` under `/app/` on its own origin. The UI talks to the API through an `openapi-fetch` client whose types `openapi-typescript` generates from the committed `web-ui/openapi.json`, which a pytest keeps equal to the code. TanStack Query holds server data; one EventSource per tab invalidates (batched) the queries an event changes and appends run events straight into the open activity feed.

**Tech Stack:** Python 3.13, FastAPI 0.133.1 / Starlette 1.7.0, uvicorn 0.41.0, httpx 0.28.1, PyJWT[crypto] 2.15.1 (cryptography 50.0.2), py-vapid 1.9.4, http-ece 1.2.1; Node ≥ 22.12 (v26 locally), React 19.3.0, react-router 8.4.0, @tanstack/react-query 5.104.0, openapi-fetch 0.17.0, openapi-typescript 7.13.0, TypeScript 5.9.3, Vite 8.3.2, @vitejs/plugin-react 6.1.1, vite-plugin-pwa 1.3.0, Vitest 5.0.3, jsdom 30.1.1, Testing Library (react 16.3.3, dom 10.4.2, user-event 14.6.7, jest-dom 7.0.1), @playwright/test 1.63.0 (Chromium only).

**Spec:** `docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md` ("M2 and M2b decisions", "As built (M1)", "As built (M2)"), with the controller's brief `.superpowers/m2b/m2b-design-brief.md` and the user decisions `.superpowers/m2b/m2b-decisions.md`. Read the [M1](2026-09-30-switchboard-m1-core-execution.md) and [M2](2026-09-30-switchboard-m2-telegram-orchestrator-execution.md) execution records: this plan targets the code as built (`switchboard-m2b` at `ce9a154`).

**How this plan was checked:** every code block below was applied, in task order, to a scratch clone of `switchboard-m2b` and run there: `uv run pytest -q` and `uv run ruff check .` after each backend task, `npx tsc --noEmit` and `npx vitest run` after each frontend task (each frontend stage replayed on its own), `npm run build`, and the Playwright flow 13 times in a row green after the one flake it found was fixed (Review Focus 5). Library calls were checked against the installed packages (see "Library APIs used").

## Global Constraints

- All code lives under `switchboard/`; the UI under `switchboard/web-ui/`. Nothing imports `hermes_orchestrator`.
- Python `>=3.13,<3.14`; ruff `target-version = "py313"`, `line-length = 88`, lint `["E", "F", "I", "UP", "B", "SIM", "RUF"]`. Run from `switchboard/`: `uv run pytest -q`, `uv run ruff check .`. Baseline before Task 1: `472 passed, 2 skipped, 1 deselected`.
- Only `Core` (`core/service.py`, plus `core/capacity.py`) writes SQLite; channels, web and the orchestrator call Core/RunManager. Session rows and push subscriptions are written only through Core. Every state transition writes an `events` row in the same transaction.
- Every FastAPI route **and every dependency that reads the database** is `async def` (FastAPI runs sync ones in a thread pool; `test_every_route_is_async` covers routes under `/api`). The one blocking call, `git` for "files changed", runs in `asyncio.to_thread` and touches no database.
- Two locks: every `/api/*` route, the M1 pages and the dashboard shell need the `Tailscale-User-Login` header (existing `require_login`) **and**, when `auth` is configured, a valid `sb_session`; `/auth/*` and the dashboard's build files need the header only. With `bind_socket` set the daemon refuses to start without `auth`. Without `auth` (laptop) it logs a warning.
- CSRF: the existing `require_same_origin` stays on every router, so every state change (including `POST /api/queue/reorder`, push subscribe/unsubscribe/test, `POST /auth/logout`) rejects cross-site requests.
- Config: `auth.google_client_id`, `auth.allowed_emails` (1–3, compared case-insensitively), `auth.session_days` (default 30); `push.vapid_public_key`, `push.subject`; `dashboard_dir` (default `switchboard/web-ui/dist`). Secrets only from the environment, popped at startup and blanked for agents: `SWITCHBOARD_TELEGRAM_TOKEN`, `SWITCHBOARD_GOOGLE_CLIENT_SECRET`, `SWITCHBOARD_VAPID_PRIVATE_KEY`. Never in YAML, logs, events or anything sent to the browser.
- Session cookie: `sb_session`, 32 random bytes (`secrets.token_urlsafe(32)`), only its SHA-256 stored (`sessions` table), `HttpOnly; Secure; SameSite=Lax; Path=/`, `Max-Age` = `session_days`. A new session on every sign-in; the request's old session is deleted. Redirect URI = `web_base_url + "/auth/callback"`. After sign-in only same-origin paths (`safe_next`).
- The dashboard is served at `/app/` (SPA fallback for routes); `/` redirects to `/app/` when the build exists, else stays the M1 inbox (which is also at `/inbox`). The M1 pages stay.
- `dist/` is not committed; `npm ci` must reproduce `package-lock.json`. Versions pinned exactly as in the Tech Stack line. `package.json` `engines.node` is `>=22.12.0`; `.nvmrc` is `26`.
- Agent text and tool input are untrusted: React text only; no `dangerouslySetInnerHTML`/`innerHTML` anywhere (a Vitest test greps for it). Tool summaries are bounded (200 characters) and redacted before they are stored.
- The service worker precaches the app shell only; it never answers `/api/*` or `/auth/*` (no runtime routes; navigation fallback denies them), scope `/app/`. `npm run build` fails otherwise (`scripts/check-sw.mjs`).
- Web Push carries only a title ("Permission needed" …), the task title and a `/app/questions/<id>` link; never question content. Push failures never affect the question flow (listener only enqueues; 404/410 deletes the subscription; 429/5xx/network retried).
- Testing follows `AGENTS.md`: failure modes written first (module docstrings), tests before code, fakes only at external boundaries (agent runtime, Google, the orchestrator's model, the push service). The M2b end-to-end flow is a Playwright test against the real built app that writes `switchboard/tests/e2e/artifacts/m2b_flow.e2e.json` (`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites it); screenshots are extra, never compared.
- Exposure: `tailscale serve` only, never Funnel.
- Commit messages end with a blank line and `Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>`.

## Review Focus

1. **A restart (`systemctl restart`, a deploy) while a dashboard tab is open.** uvicorn waits for open responses before it shuts down, and an event stream never ends by itself, so the restart would hang until systemd kills the daemon. Expected: streams end at the first poll after shutdown starts, and `timeout_graceful_shutdown` (5 s) is the backstop. → Task 6 (`test_a_restart_is_not_held_up_by_an_open_stream`, `test_serve_bounds_graceful_shutdown`).
2. **The phone wakes up after a night (or the database was reset) and reconnects with an old `Last-Event-ID`.** Expected: the stream does not replay thousands of tool calls, nor wait forever for ids that will never come: it sends `event: reset` and the UI refetches its views. → Task 6 (`test_a_cursor_from_another_database_or_too_old_resets`) and Task 9 (`a reset refetches everything; a closed stream reconnects`).
3. **An agent in a tool-call burst (dozens of `run.tool` events a second), or a stream reconnect that resends an event.** Expected: one refetch per affected view per burst, not one per event, and the activity feed never shows a line twice. → Task 9 (`events reach listeners and invalidations are batched`), Task 12 (`shows the activity, then appends live events once without refetching`).
4. **A tab opened before a deploy asks for a hashed script the new build no longer has, or the phone keeps a year-old `index.html`/`sw.js`.** Expected: a missing file is a 404 (never `index.html` served as JavaScript, which blanks the page), hashed assets are immutable, `index.html` and `sw.js` are revalidated. → Task 8 (`test_files_outside_dist_and_missing_files_are_404`, `test_cache_headers`).
5. **The orchestrator's reply arrives before the event of its own `reply_to_user` call** (Core records the message inside the tool, the tool event after it returns). Expected: the chat's "Working: …" line clears and stays cleared under the answer. Found by the Playwright flow (4 of 8 runs failed). → Task 13 (`history, sending, and replies arriving live`, the `reply_to_user` event after the reply).

Also pinned in their owning tasks: session fixation, cookie flags, open redirects, login CSRF and replay (Task 4); SSE auth, stream cap and slot release (Task 6); CSRF on reorder and push subscribe (Tasks 5, 7); push SSRF to internal URLs and VAPID key mismatch (Task 7); XSS (Tasks 9, 11); service-worker scope and API bypass (Task 14); Enter on a focused button not hijacked by the shortcut (Task 10); a local dashboard build changing what tests see at `/` (Task 8, `conftest.py`).

## Planner rulings (beyond the brief)

Each one is a decision the brief left open; the controller should confirm them.

1. **Messages get a `message.recorded` event** (subject `message`, data `{direction, channel}`, never the text) so the chat updates over the same stream. This reverses the M2 pre-flight ruling "messages write no events"; nothing in M1/M2 counts events.
2. **The stream polls Core** every 0.5 s per connection (one indexed `SELECT … WHERE id > ?`), at most 8 streams, each ends after 15 minutes (the browser reconnects), `event: reset` when more than 1000 events behind. Chosen over an in-process notification from Core because several writers bypass RunManager (`capacity.py`, sessions, push) and Core stays synchronous and unaware of the web.
3. **Dashboard build files need only the Tailscale header**; the app shell (`index.html`, any `/app/*` route) needs the session too. Browsers fetch the PWA manifest without cookies, and the files hold no data.
4. **The M1 pages also require the Google session** when `auth` is configured (otherwise they would be a one-lock back door). With a build present `/` redirects to `/app/` and the M1 inbox moves to `/inbox`; `/q/<id>` (Telegram's links) stays.
5. **Web Push uses `py-vapid` + `http-ece`** (the libraries pywebpush is built on: VAPID signing and RFC 8291 encryption) with the daemon's own `httpx.AsyncClient`, instead of `pywebpush`, which sends through `requests` (blocking) or `aiohttp` (two extra HTTP stacks).
6. **"Files changed"** = committed on `sb/<task>` since its merge base with the default branch, plus uncommitted and untracked files while the worktree exists. Read in the worktree with `GIT_DIR`/`GIT_COMMON_DIR`/`GIT_WORK_TREE` pinned (the worktree's `.git` file and the admin dir's `commondir` are never followed), `GIT_OPTIONAL_LOCKS=0` (no index write), a 10 s timeout and 200 files.
7. **TypeScript is pinned to 5.9.3**, not 7.0.2: `openapi-typescript` 7.13.0 declares `peerDependencies: typescript ^5.x`.
8. **The host builds with `npm ci --ignore-scripts`** (no dependency needs an install script; nothing runs as root).
9. **New endpoints beyond the brief's list**, needed by the views: `POST /api/tasks/{id}/queue` (queue a draft), `POST /api/runs/{id}/interrupt`, `GET /api/repos`, `GET /api/push`, `POST /api/push/test`, `GET /api/me`. Dashboard answers are recorded as `answered_via = "api"`.
10. **Sign-in state** (state, nonce, PKCE verifier) lives in memory: at most 20 pending sign-ins, 10 minutes each, single use, bound to the browser by an `sb_login` cookie (`Path=/auth/callback`). A restart only cancels sign-ins in progress. Logout is `POST /auth/logout`.
11. **Push subscriptions**: at most 10; endpoints must be public `https` URLs (no IP literals, no `localhost`, no credentials).
12. **The Playwright flow blocks service workers** (`serviceWorkers: "block"`): the worker's rules are pinned by `scripts/check-sw.mjs` at every build instead.

---

## Library APIs used (checked against the installed packages)

| package | version | calls this plan makes |
| --- | --- | --- |
| PyJWT[crypto] | 2.15.1 | `jwt.get_unverified_header(token)`, `jwt.decode(token, key=PyJWK, algorithms=["RS256"], audience=..., issuer=[...], options={"require": [...]}, leeway=60)`, `jwt.PyJWKSet.from_dict(jwks)` and `keyset[kid]` (raises `KeyError`), `jwt.PyJWTError`; tests: `jwt.encode(..., algorithm="RS256", headers={"kid": ...})`, `jwt.algorithms.RSAAlgorithm.to_jwk(public_key, as_dict=True)` |
| py-vapid | 1.9.4 | `Vapid.from_string(raw_b64url_private)`, `Vapid().generate_keys()`, `.private_key.private_numbers().private_value`, `.public_key.public_bytes(X962, UncompressedPoint)`, `.sign({"sub", "aud", "exp"})` → `{"Authorization": "vapid t=…,k=…"}`; tests: `Vapid.verify(authorization_header)` |
| http-ece | 1.2.1 | `http_ece.encrypt(data, private_key=ec_key, dh=receiver_point, auth_secret=16_bytes, version="aes128gcm")`; tests: `http_ece.decrypt(body, private_key=..., auth_secret=..., version="aes128gcm")` |
| Starlette | 1.7.0 | `StreamingResponse` (ASGI spec 2.3 from uvicorn: it listens for `http.disconnect` and cancels the generator), `Response.set_cookie(key, value, max_age, path, secure, httponly, samesite)`, `delete_cookie(...)`, `FileResponse` |
| uvicorn | 0.41.0 | `Config(app, timeout_graceful_shutdown=5)`, `Server.shutdown(sockets=None)` (waits for open connections before the lifespan shutdown) |
| openapi-fetch | 0.17.0 | `createClient<paths>({ baseUrl, credentials, fetch })` (captures `Request` at creation; `fetch` receives a `Request`), `client.use({ onResponse })`, `client.GET/POST(path, { params: { path, query }, body })` → `{ data, error, response }` |
| openapi-typescript | 7.13.0 | CLI `openapi-typescript openapi.json -o src/api/schema.d.ts`; Node API `openapiTS(spec)`, `astToString(ast)`, `COMMENT_HEADER` (`COMMENT_HEADER + astToString(...)` equals the CLI output byte for byte) |
| react-router | 8.4.0 | `BrowserRouter basename`, `MemoryRouter initialEntries`, `Routes`, `Route`, `Link`, `NavLink end`, `useParams`, `useNavigate`, `useLocation` |
| vite-plugin-pwa | 1.3.0 | `VitePWA({ registerType: "autoUpdate", injectRegister: "script-defer", includeManifestIcons, manifest, workbox: { globPatterns, navigateFallback, navigateFallbackAllowlist, navigateFallbackDenylist, runtimeCaching: [], importScripts, cleanupOutdatedCaches } })` (workbox-build 7.4.1 `generateSW`) |
| Vitest | 5.0.3 | `defineConfig` from `vitest/config` with `test: { environment: "jsdom", setupFiles, include, restoreMocks }`, `// @vitest-environment node`, `vi.stubGlobal`, `vi.unstubAllGlobals`, fake timers |
| @playwright/test | 1.63.0 | `use.extraHTTPHeaders` (applied to navigations, fetch and EventSource, checked), `serviceWorkers: "block"`, `webServer: { command, cwd, url }`, `context.cookies()` |

Checked in Chromium 153 (Playwright's build): a `Secure` cookie set by `http://localhost` is stored and sent back, and `extraHTTPHeaders` reach `EventSource` requests, so the flow runs on plain `http://localhost` with the production cookie flags.

## File structure

```text
switchboard/
  pyproject.toml, uv.lock               # pyjwt[crypto], py-vapid, http-ece (T1)
  config.example/switchboard.yaml       # auth section, push example (T1)
  README.md, deploy/README.md           # dashboard, Google OAuth, VAPID, Node build (T16)
  src/switchboard/
    config.py                           # AuthConfig, PushConfig, secrets, dashboard_dir (T1)
    activity.py                         # bounded, redacted tool summaries (T3)
    openapi.py                          # schema export without a server (T8)
    app.py                              # wiring: secrets (T1), on_tool (T3), auth (T4),
                                        #   streams (T6), push (T7), dashboard (T8)
    cli.py                              # vapid-keys (T7), openapi (T8)
    doctor.py                           # sign-in, web push, dashboard checks (T16)
    core/
      store.py                          # sessions, push_subscriptions tables (T2)
      models.py                         # Event, Account, Session, PushSubscription (T2)
      service.py                        # paging reads, sessions, push rows, run.tool (T2)
      runs.py                           # RunManager.tool_use (T3)
      worktrees.py                      # changed_files, pinned read-only git (T5)
    runtimes/
      base.py, claude.py, fake.py       # tool_use callback (T3)
      sandbox.py                        # blank every secret for agents (T1)
    orchestrator/
      tools.py, claude_brain.py         # orchestrator.tool events (T3)
    channels/
      webpush.py                        # VAPID Web Push notifier (T7)
    web/
      oidc.py                           # Google OIDC client (T4)
      signin.py                         # sessions, /auth routes, require_session (T4)
      models.py                         # typed responses (T4, T5, T7)
      api.py                            # dashboard API (T4-T7)
      stream.py                         # server-sent events (T6)
      serve.py                          # stop streams on shutdown (T6)
      dashboard.py                      # /app/ static serving (T8)
      pages.py                          # session on M1 pages, / redirect, /inbox (T4, T8)
  tests/
    oidc_fakes.py, push_fakes.py        # fake Google, fake push service (T4, T7)
    test_*.py                           # per task, see each task
    e2e/m2b_server.py                   # the real daemon for Playwright (T15)
    e2e/artifacts/m2b_flow.e2e.json     # the deterministic M2b artifact (T15)
  web-ui/
    package.json, package-lock.json, .nvmrc, .gitignore, tsconfig.json,
    vite.config.ts, index.html, openapi.json (T8), playwright.config.ts (T15)
    public/push-sw.js, public/icons/*.png, scripts/*.mjs (T14)
    src/api/      client.ts, types.ts, queries.ts, schema.d.ts (generated) (T9)
    src/live/     LiveEvents.tsx (T9)
    src/lib/      hotkeys.ts, format.ts (T9)
    src/test/     setup.ts, utils.tsx, fixtures.ts (T9)
    src/components/ QueueList (T10), QuestionCard (T11), ActivityFeed (T12)
    src/pages/    Overview (T10), Questions (T11), RunDetail (T12),
                  Chat, NewTask, TaskDetail (T13), Settings (T14)
    src/push.ts (T14), src/App.tsx, src/main.tsx, src/styles.css (T9)
    e2e/m2b.spec.ts (T15)
```

Task order is a dependency order: 1 → 2 → … → 16. Tasks 1–8 are backend (pytest), 9–14 frontend (Vitest), 15 the browser flow, 16 docs and doctor. Task 8 must follow every task that changes the API (it commits the schema the UI is generated from).

---
### Task 1: Configuration, secrets and Python dependencies

**Files:**
- Modify: `switchboard/pyproject.toml` and `switchboard/uv.lock` (via `uv add`), `switchboard/src/switchboard/config.py`, `switchboard/src/switchboard/runtimes/sandbox.py`, `switchboard/src/switchboard/app.py` (`build`, imports), `switchboard/config.example/switchboard.yaml`
- Test: `switchboard/tests/test_config.py`, `switchboard/tests/test_app.py`, `switchboard/tests/test_claude_runtime.py`, `switchboard/tests/test_claude_brain.py`

**Interfaces:**
- Consumes: `Settings`, `Config`, `load_config`, `pop_telegram_token(environ)`, `TELEGRAM_TOKEN_ENV` (config.py); `isolation_options(config_dir, sandbox, *, git_dir=None, deny_read=())` (runtimes/sandbox.py); `build(config, runtimes=None, *, telegram_api=None, brain_factory=None, environ=None, telegram_min_interval=1.0) -> tuple[FastAPI, RunManager]` (app.py).
- Produces (config.py):
  - `GOOGLE_CLIENT_SECRET_ENV = "SWITCHBOARD_GOOGLE_CLIENT_SECRET"`, `VAPID_PRIVATE_KEY_ENV = "SWITCHBOARD_VAPID_PRIVATE_KEY"`, `SECRET_ENVS = (TELEGRAM_TOKEN_ENV, GOOGLE_CLIENT_SECRET_ENV, VAPID_PRIVATE_KEY_ENV)`, `DEFAULT_DASHBOARD_DIR: Path` (= `<switchboard>/web-ui/dist`)
  - `class AuthConfig(BaseModel)`: `google_client_id: str` (non-empty), `allowed_emails: list[str]` (1–3, stripped and lower-cased, no duplicates), `session_days: int = 30` (1–365); `allows(email: str) -> bool`
  - `class PushConfig(BaseModel)`: `vapid_public_key: str` (base64url of a 65-byte P-256 point), `subject: str` (`mailto:` or `https://`)
  - `Settings.auth: AuthConfig | None = None`, `Settings.push: PushConfig | None = None`, `Settings.dashboard_dir: Path | None = None`; properties `redirect_uri -> str` (`base_url + "/auth/callback"`), `dashboard_path -> Path`
  - `pop_secret(environ: MutableMapping[str, str], name: str) -> str | None`
- Produces (behaviour): `build()` pops all three secrets before anything else exists, raises `RuntimeError` (before the database is created) when `push` is set without `SWITCHBOARD_VAPID_PRIVATE_KEY` or `auth` without `SWITCHBOARD_GOOGLE_CLIENT_SECRET`; later tasks use the local variables `google_secret` and `vapid_key`. `isolation_options(...)["env"]` blanks every name in `SECRET_ENVS`.

- [ ] **Step 1: Write down the failure modes**

They head the new tests (`test_config.py`, comment "M2b failure modes pinned below") and `test_app.py` (comment above `VAPID_PUBLIC`): an allowlist entry with other case or spaces never matches Google's email (locked out); an empty or 4-entry allowlist; a VAPID key that is not a P-256 point or a subject that is not `mailto:`/`https://` is only noticed when every push fails; a new secret not in `SECRET_ENVS` is neither popped nor blanked for agents; the dashboard path depends on the cwd; a configured feature without its secret starts anyway and fails at the first sign-in or push.

- [ ] **Step 2: Write the failing tests**

Apply these changes to the four test files (unified diffs: `-` lines go, `+` lines come; context lines locate the spot). `tests/test_claude_runtime.py` and `tests/test_claude_brain.py` change existing expectations: every daemon secret is now blanked in the CLI environment, not only the bot token.

`switchboard/tests/test_config.py`:

```diff
--- a/tests/test_config.py
+++ b/tests/test_config.py
@@ -4,11 +4,18 @@ import pytest
 from pydantic import ValidationError
 
 from switchboard.config import (
+    DEFAULT_DASHBOARD_DIR,
+    GOOGLE_CLIENT_SECRET_ENV,
+    SECRET_ENVS,
     TELEGRAM_TOKEN_ENV,
+    VAPID_PRIVATE_KEY_ENV,
     AccountConfig,
+    AuthConfig,
     Config,
+    PushConfig,
     Settings,
     load_config,
+    pop_secret,
     pop_telegram_token,
 )
 
@@ -128,3 +135,71 @@ def test_example_config_loads() -> None:
     assert cfg.settings.bind_socket == Path("/run/switchboard/switchboard.sock")
     assert cfg.settings.worker_user == "sbworker"
     assert cfg.orchestrator_account_config().alias == "claude-a"
+    # Server mode (bind_socket) requires Google sign-in; push stays optional.
+    assert cfg.settings.auth is not None and cfg.settings.push is None
+
+
+# M2b failure modes pinned below:
+# 1. An allowlist entry with different case or stray spaces ("Me@Example.com ")
+#    never matches the email Google returns -> the operator is locked out.
+# 2. An empty allowlist (or more than three entries) silently admits nobody
+#    (or more people than the design allows).
+# 3. A VAPID public key that is not a P-256 point is only noticed when every
+#    push fails; a subject that is not mailto:/https: is rejected by push
+#    services.
+# 4. A new secret env var is not in SECRET_ENVS, so it is neither popped nor
+#    blanked for agents.
+# 5. The dashboard path depends on the cwd instead of the checkout.
+
+VAPID_PUBLIC = (
+    "BEd8CdNDfNIft_lI4BtUxS6JB96XQBkKIO4be4KVkyBqLwSrSx0MctXP93DVYbdNdVpan9SXE3N"
+    "d_YupO_4tmdQ"
+)
+
+
+def test_auth_config_normalizes_and_bounds_the_allowlist() -> None:
+    auth = AuthConfig(
+        google_client_id="id.apps.googleusercontent.com",
+        allowed_emails=[" Me@Example.com", "other@example.org"],
+    )
+    assert auth.allowed_emails == ["me@example.com", "other@example.org"]
+    assert auth.allows("ME@example.COM") and not auth.allows("x@example.com")
+    assert auth.session_days == 30
+    for bad in ([], ["a@x.io", "b@x.io", "c@x.io", "d@x.io"], ["nope"],
+                ["a@x.io", "A@x.io"], ["@x.io"], ["a@localhost"]):  # fmt: skip
+        with pytest.raises(ValidationError):
+            AuthConfig(google_client_id="id", allowed_emails=bad)
+    with pytest.raises(ValidationError):
+        AuthConfig(google_client_id="", allowed_emails=["a@x.io"])
+    with pytest.raises(ValidationError):
+        AuthConfig(google_client_id="id", allowed_emails=["a@x.io"], session_days=0)
+
+
+def test_push_config_checks_key_and_subject() -> None:
+    push = PushConfig(vapid_public_key=VAPID_PUBLIC, subject="mailto:me@example.com")
+    assert push.vapid_public_key == VAPID_PUBLIC
+    with pytest.raises(ValidationError, match="P-256"):
+        PushConfig(vapid_public_key="AAAA", subject="mailto:me@example.com")
+    with pytest.raises(ValidationError, match="base64url"):
+        PushConfig(vapid_public_key="***", subject="mailto:me@example.com")
+    with pytest.raises(ValidationError, match="mailto"):
+        PushConfig(vapid_public_key=VAPID_PUBLIC, subject="me@example.com")
+
+
+def test_m2b_settings_defaults() -> None:
+    s = settings(web_base_url="https://box.ts.net/")
+    assert s.auth is None and s.push is None
+    assert s.redirect_uri == "https://box.ts.net/auth/callback"
+    assert s.dashboard_path == DEFAULT_DASHBOARD_DIR
+    assert Path(__file__).parent.parent / "web-ui" / "dist" == DEFAULT_DASHBOARD_DIR
+    assert settings(dashboard_dir=Path("/d")).dashboard_path == Path("/d")
+
+
+def test_every_secret_is_listed_and_popped() -> None:
+    assert set(SECRET_ENVS) == {
+        TELEGRAM_TOKEN_ENV, GOOGLE_CLIENT_SECRET_ENV, VAPID_PRIVATE_KEY_ENV
+    }  # fmt: skip
+    env = {GOOGLE_CLIENT_SECRET_ENV: "s3cret", "HOME": "/h"}
+    assert pop_secret(env, GOOGLE_CLIENT_SECRET_ENV) == "s3cret"
+    assert env == {"HOME": "/h"}
+    assert pop_secret({VAPID_PRIVATE_KEY_ENV: ""}, VAPID_PRIVATE_KEY_ENV) is None
```

`switchboard/tests/test_app.py`:

```diff
--- a/tests/test_app.py
+++ b/tests/test_app.py
@@ -21,6 +21,7 @@ from fastapi.testclient import TestClient
 
 import switchboard.app as app_module
 from switchboard.app import build
+from switchboard.config import AuthConfig, PushConfig
 from switchboard.core.service import Core
 from switchboard.core.store import connect
 from switchboard.orchestrator.agent import (
@@ -302,3 +303,54 @@ def test_chat_endpoint_without_an_orchestrator(config):
     with TestClient(app) as client:
         r = client.post("/api/chat", headers=H, json={"text": "hi"})
     assert r.status_code == 409
+
+
+# M2b: every daemon secret leaves the environment before any agent exists, and
+# a configured feature without its secret refuses to start (before the
+# database is created) instead of failing at the first sign-in or push.
+
+VAPID_PUBLIC = (
+    "BEd8CdNDfNIft_lI4BtUxS6JB96XQBkKIO4be4KVkyBqLwSrSx0MctXP93DVYbdNdVpan9SXE3N"
+    "d_YupO_4tmdQ"
+)
+
+
+def with_auth(config):
+    config.settings.auth = AuthConfig(
+        google_client_id="cid.apps.googleusercontent.com",
+        allowed_emails=["me@example.com"],
+    )
+    return config
+
+
+def with_push(config):
+    config.settings.push = PushConfig(
+        vapid_public_key=VAPID_PUBLIC, subject="mailto:me@example.com"
+    )
+    return config
+
+
+def test_build_pops_every_secret(config):
+    environ = {
+        "SWITCHBOARD_TELEGRAM_TOKEN": "1:abc",
+        "SWITCHBOARD_GOOGLE_CLIENT_SECRET": "g-secret",
+        "SWITCHBOARD_VAPID_PRIVATE_KEY": "wJFV_Ugymv9fIPrNDox1tFYN3y2gV5VMximPbMMJdcQ",
+        "HOME": "/h",
+    }
+    _, manager = build(
+        with_auth(config), runtimes={"claude": FakeRuntime()}, environ=environ
+    )
+    assert environ == {"HOME": "/h"}
+    manager.core.conn.close()
+
+
+def test_auth_without_its_secret_refuses_to_start(config):
+    with pytest.raises(RuntimeError, match="SWITCHBOARD_GOOGLE_CLIENT_SECRET"):
+        build(with_auth(config), runtimes={"claude": FakeRuntime()}, environ={})
+    assert not config.settings.db_path.exists()
+
+
+def test_push_without_its_key_refuses_to_start(config):
+    with pytest.raises(RuntimeError, match="SWITCHBOARD_VAPID_PRIVATE_KEY"):
+        build(with_push(config), runtimes={"claude": FakeRuntime()}, environ={})
+    assert not config.settings.db_path.exists()
```

`switchboard/tests/test_claude_runtime.py`:

```diff
--- a/tests/test_claude_runtime.py
+++ b/tests/test_claude_runtime.py
@@ -16,7 +16,7 @@ from claude_agent_sdk import (
     ToolUseBlock,
 )
 
-from switchboard.config import TELEGRAM_TOKEN_ENV, SandboxConfig
+from switchboard.config import SECRET_ENVS, TELEGRAM_TOKEN_ENV, SandboxConfig
 from switchboard.core.runs import RunClosed
 from switchboard.runtimes.base import RunSpec
 from switchboard.runtimes.claude import ClaudeRuntime
@@ -425,8 +425,9 @@ async def test_runtime_never_hands_switchboard_secrets_to_the_cli(
     await rt.start(spec(tmp_path), "go")
     env = FakeClient.instances[0].options.env
     assert env[TELEGRAM_TOKEN_ENV] == ""
+    # Every daemon secret is blanked; nothing else from SWITCHBOARD_* is copied.
     assert {k: v for k, v in env.items() if k.startswith("SWITCHBOARD_")} == {
-        TELEGRAM_TOKEN_ENV: ""
+        name: "" for name in SECRET_ENVS
     }
     assert not {"123:secret", "hunter2"} & set(env.values())
     merged = {**os.environ, **env}  # what the SDK hands the CLI process
```

`switchboard/tests/test_claude_brain.py`:

```diff
--- a/tests/test_claude_brain.py
+++ b/tests/test_claude_brain.py
@@ -211,6 +211,8 @@ def test_options_restrict_tools_and_settings(brain, tmp_path) -> None:
     assert options.env == {
         "CLAUDE_CONFIG_DIR": str(tmp_path / "acct"),
         "SWITCHBOARD_TELEGRAM_TOKEN": "",
+        "SWITCHBOARD_GOOGLE_CLIENT_SECRET": "",
+        "SWITCHBOARD_VAPID_PRIVATE_KEY": "",
     }
     expected = isolation_options(tmp_path / "acct", SandboxConfig())
     assert options.env == expected["env"] and options.sandbox == expected["sandbox"]
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_config.py tests/test_app.py tests/test_claude_runtime.py tests/test_claude_brain.py`
Expected: `Interrupted: 3 errors during collection` — `ImportError: cannot import name 'DEFAULT_DASHBOARD_DIR' from 'switchboard.config'` (test_config.py), `cannot import name 'AuthConfig'` (test_app.py), `cannot import name 'SECRET_ENVS'` (test_claude_runtime.py).

- [ ] **Step 4: Add the Python dependencies**

Run: `cd switchboard && uv add "pyjwt[crypto]==2.15.1" "py-vapid==1.9.4" "http-ece==1.2.1"`
Expected: `pyproject.toml` `dependencies` gains `"http-ece==1.2.1"`, `"py-vapid==1.9.4"`, `"pyjwt[crypto]==2.15.1"` (sorted in with the others) and `uv.lock` resolves `cryptography` 50.0.2. Check: `uv run python -c "import jwt, py_vapid, http_ece; print(jwt.__version__)"` prints `2.15.1`.

- [ ] **Step 5: Implement**

`switchboard/src/switchboard/config.py`:

```diff
--- a/src/switchboard/config.py
+++ b/src/switchboard/config.py
@@ -1,11 +1,20 @@
+import base64
+import binascii
 from collections.abc import MutableMapping
 from pathlib import Path
 from typing import Any, Literal, Self
 
 import yaml
-from pydantic import BaseModel, Field, model_validator
+from pydantic import BaseModel, Field, field_validator, model_validator
 
 TELEGRAM_TOKEN_ENV = "SWITCHBOARD_TELEGRAM_TOKEN"
+GOOGLE_CLIENT_SECRET_ENV = "SWITCHBOARD_GOOGLE_CLIENT_SECRET"
+VAPID_PRIVATE_KEY_ENV = "SWITCHBOARD_VAPID_PRIVATE_KEY"
+# Every secret the daemon reads from its environment: popped at startup and
+# blanked in every agent CLI environment (runtimes/sandbox.py).
+SECRET_ENVS = (TELEGRAM_TOKEN_ENV, GOOGLE_CLIENT_SECRET_ENV, VAPID_PRIVATE_KEY_ENV)
+# The dashboard build (web-ui/dist next to src/) in a source checkout.
+DEFAULT_DASHBOARD_DIR = Path(__file__).resolve().parents[2] / "web-ui" / "dist"
 
 DEFAULT_SANDBOX_DOMAINS = (
     "pypi.org",
@@ -41,6 +50,59 @@ class SandboxConfig(BaseModel):
     excluded_commands: list[str] = Field(default_factory=list)
 
 
+class AuthConfig(BaseModel):
+    """Sign in with Google: the second lock after the Tailscale header."""
+
+    google_client_id: str = Field(min_length=1)
+    allowed_emails: list[str] = Field(min_length=1, max_length=3)
+    session_days: int = Field(default=30, ge=1, le=365)
+
+    @field_validator("allowed_emails")
+    @classmethod
+    def _normalize_emails(cls, emails: list[str]) -> list[str]:
+        normalized = [e.strip().lower() for e in emails]
+        for email in normalized:
+            local, _, domain = email.partition("@")
+            if not local or "." not in domain or " " in email:
+                raise ValueError(f"not an email address: {email!r}")
+        if len(set(normalized)) != len(normalized):
+            raise ValueError("allowed_emails lists an address twice")
+        return normalized
+
+    def allows(self, email: str) -> bool:
+        return email.strip().lower() in self.allowed_emails
+
+
+class PushConfig(BaseModel):
+    """Web Push (VAPID). The private key comes only from the environment."""
+
+    # base64url (no padding) of the uncompressed P-256 point: what browsers
+    # take as applicationServerKey. `switchboard vapid-keys` prints both keys.
+    vapid_public_key: str
+    # The VAPID "sub" claim: how a push service can reach the operator.
+    subject: str
+
+    @field_validator("vapid_public_key")
+    @classmethod
+    def _public_key_is_a_p256_point(cls, key: str) -> str:
+        try:
+            raw = base64.b64decode(
+                key + "=" * (-len(key) % 4), altchars=b"-_", validate=True
+            )
+        except (binascii.Error, ValueError) as exc:
+            raise ValueError("vapid_public_key is not base64url") from exc
+        if len(raw) != 65 or raw[0] != 4:
+            raise ValueError("vapid_public_key is not an uncompressed P-256 key")
+        return key
+
+    @field_validator("subject")
+    @classmethod
+    def _subject_is_contact(cls, subject: str) -> str:
+        if not subject.startswith(("mailto:", "https://")):
+            raise ValueError("subject must be a mailto: or https:// URL")
+        return subject
+
+
 class Settings(BaseModel):
     db_path: Path
     worktree_root: Path
@@ -61,6 +123,12 @@ class Settings(BaseModel):
     worker_user: str | None = None
     worker_cli: Path | None = None
     sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
+    # None: no Google sign-in (laptop; Tailscale header only). Required when
+    # bind_socket is set (app.build refuses to start without it).
+    auth: AuthConfig | None = None
+    push: PushConfig | None = None
+    # Where the built dashboard (web-ui/dist) is; default: the source checkout.
+    dashboard_dir: Path | None = None
 
     @model_validator(mode="after")
     def _worker_cli_with_worker_user(self) -> Self:
@@ -84,6 +152,15 @@ class Settings(BaseModel):
     def base_url(self) -> str:
         return self.web_base_url.rstrip("/")
 
+    @property
+    def redirect_uri(self) -> str:
+        """The OAuth redirect URI registered with Google."""
+        return f"{self.base_url}/auth/callback"
+
+    @property
+    def dashboard_path(self) -> Path:
+        return self.dashboard_dir or DEFAULT_DASHBOARD_DIR
+
 
 class Config(BaseModel):
     settings: Settings
@@ -114,9 +191,14 @@ class Config(BaseModel):
         raise KeyError("no claude account configured for the orchestrator")
 
 
+def pop_secret(environ: MutableMapping[str, str], name: str) -> str | None:
+    """Take a secret out of the environment so no child process inherits it."""
+    return environ.pop(name, None) or None
+
+
 def pop_telegram_token(environ: MutableMapping[str, str]) -> str | None:
     """Take the bot token out of the environment so no child process inherits it."""
-    return environ.pop(TELEGRAM_TOKEN_ENV, None) or None
+    return pop_secret(environ, TELEGRAM_TOKEN_ENV)
 
 
 def _read(path: Path) -> dict[str, Any]:
```

`switchboard/src/switchboard/runtimes/sandbox.py`:

```diff
--- a/src/switchboard/runtimes/sandbox.py
+++ b/src/switchboard/runtimes/sandbox.py
@@ -8,7 +8,7 @@ from collections.abc import Sequence
 from pathlib import Path
 from typing import Any
 
-from switchboard.config import TELEGRAM_TOKEN_ENV, SandboxConfig
+from switchboard.config import SECRET_ENVS, SandboxConfig
 
 
 def sandbox_settings(
@@ -66,18 +66,21 @@ def isolation_options(
 ) -> dict[str, Any]:
     """`env` and `sandbox` keyword arguments for ClaudeAgentOptions.
 
-    The SDK builds the CLI environment as {**os.environ, **options.env}, so the
-    bot token is blanked here. That is defence in depth only and depends on
-    Task 11 popping the token from os.environ at startup
-    (config.pop_telegram_token), plus sudo's env_reset for worker_cli. Never
-    copy SWITCHBOARD_* values into this env.
+    The SDK builds the CLI environment as {**os.environ, **options.env}, so
+    every daemon secret (config.SECRET_ENVS: bot token, Google client secret,
+    VAPID private key) is blanked here. That is defence in depth only and
+    depends on app.build popping them from os.environ at startup, plus sudo's
+    env_reset for worker_cli. Never copy SWITCHBOARD_* values into this env.
 
     The session's own `config_dir` is always denied to sandboxed commands,
     first, followed by `deny_read`.
     """
     denied = [config_dir, *deny_read]
     return {
-        "env": {"CLAUDE_CONFIG_DIR": str(config_dir), TELEGRAM_TOKEN_ENV: ""},
+        "env": {
+            "CLAUDE_CONFIG_DIR": str(config_dir),
+            **{name: "" for name in SECRET_ENVS},
+        },
         "sandbox": (
             sandbox_settings(sandbox, git_dir=git_dir, deny_read=denied)
             if sandbox is not None
```

`switchboard/src/switchboard/app.py`:

```diff
--- a/src/switchboard/app.py
+++ b/src/switchboard/app.py
@@ -9,7 +9,14 @@ from fastapi import FastAPI
 
 from switchboard.channels.telegram import TelegramChannel
 from switchboard.channels.telegram_api import TelegramApi
-from switchboard.config import TELEGRAM_TOKEN_ENV, Config, pop_telegram_token
+from switchboard.config import (
+    GOOGLE_CLIENT_SECRET_ENV,
+    TELEGRAM_TOKEN_ENV,
+    VAPID_PRIVATE_KEY_ENV,
+    Config,
+    pop_secret,
+    pop_telegram_token,
+)
 from switchboard.core import capacity
 from switchboard.core.runs import RunManager
 from switchboard.core.service import Core
@@ -68,9 +75,18 @@ def build(
     telegram_min_interval: float = 1.0,
 ) -> tuple[FastAPI, RunManager]:
     settings = config.settings
+    env = os.environ if environ is None else environ
     # Taken out of the environment before any runtime or orchestrator brain
-    # exists, so no agent CLI subprocess can inherit it.
-    token = pop_telegram_token(os.environ if environ is None else environ)
+    # exists, so no agent CLI subprocess can inherit them.
+    token = pop_telegram_token(env)
+    google_secret = pop_secret(env, GOOGLE_CLIENT_SECRET_ENV)
+    vapid_key = pop_secret(env, VAPID_PRIVATE_KEY_ENV)
+    if settings.push is not None and vapid_key is None:
+        raise RuntimeError(f"push is configured but {VAPID_PRIVATE_KEY_ENV} is empty")
+    if settings.auth is not None and google_secret is None:
+        raise RuntimeError(
+            f"auth is configured but {GOOGLE_CLIENT_SECRET_ENV} is empty"
+        )
     if settings.telegram_chat_id is not None and telegram_api is None:
         if token is None:
             raise RuntimeError(
```

The example config gets the `auth` section (server mode needs it from Task 4 on) and a commented `push` example:

`switchboard/config.example/switchboard.yaml`:

```diff
--- a/config.example/switchboard.yaml
+++ b/config.example/switchboard.yaml
@@ -11,8 +11,23 @@ claude_model: claude-opus-5-5
 bind_socket: /run/switchboard/switchboard.sock
 bind_host: 127.0.0.1
 bind_port: 8700
-# Absolute URL of the web pages; Telegram messages link to it.
+# Absolute URL of the web pages; Telegram messages link to it, and Google
+# redirects back to <web_base_url>/auth/callback after sign-in.
 web_base_url: https://box.your-tailnet.ts.net
+# Sign in with Google: the second lock after Tailscale. Required when
+# bind_socket is set. The client secret comes only from the
+# SWITCHBOARD_GOOGLE_CLIENT_SECRET environment variable (deploy/README.md).
+auth:
+  google_client_id: 123456789012-abcdefghijklmnop.apps.googleusercontent.com
+  allowed_emails:
+    - you@example.com
+  session_days: 30
+# Optional Web Push notifications (questions, failed runs). Generate a key
+# pair with `switchboard vapid-keys`; the private key goes only into the
+# SWITCHBOARD_VAPID_PRIVATE_KEY environment variable.
+# push:
+#   vapid_public_key: <public key printed by switchboard vapid-keys>
+#   subject: mailto:you@example.com
 # Your private chat id with the bot. The bot token comes only from the
 # SWITCHBOARD_TELEGRAM_TOKEN environment variable, never from this file.
 telegram_chat_id: 123456789
```

- [ ] **Step 6: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_config.py tests/test_app.py tests/test_claude_runtime.py tests/test_claude_brain.py`
Expected: `68 passed`.

Run: `uv run pytest -q && uv run ruff check .`
Expected: `479 passed, 2 skipped, 1 deselected` and `All checks passed!`

- [ ] **Step 7: Commit**

```bash
git add switchboard/pyproject.toml switchboard/uv.lock switchboard/config.example/switchboard.yaml \
  switchboard/src/switchboard/config.py switchboard/src/switchboard/runtimes/sandbox.py \
  switchboard/src/switchboard/app.py switchboard/tests/test_config.py switchboard/tests/test_app.py \
  switchboard/tests/test_claude_runtime.py switchboard/tests/test_claude_brain.py
git commit -m "feat(switchboard): M2b config: Google sign-in, Web Push, dashboard dir; pop and blank every secret

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 2: Core reads and records for the dashboard

**Files:**
- Modify: `switchboard/src/switchboard/core/store.py` (`SCHEMA`), `switchboard/src/switchboard/core/models.py` (append dataclasses), `switchboard/src/switchboard/core/service.py`
- Test: `switchboard/tests/test_service_dashboard.py` (new)

**Interfaces:**
- Consumes: `Core.tx()`, `Core._event(subject_type, subject_id, event_kind, **data)`, `Core.now()`, `Core.clock`, `Core.message_rowid(message_id) -> int`, `NotFound`; `iso`, `new_id` (store.py); `ACTIVE_RUN_STATUSES` (models.py).
- Produces (models.py): `Event(id: int, at: str, subject_type: str, subject_id: str, kind: str, data: dict[str, Any])` with `from_row`; `Account(alias, provider, max_runs: int, cooldown_until: str | None, usable: bool, active_runs: int)` (no `config_dir`); `Session(email, created_at, expires_at)`; `PushSubscription(id, endpoint, p256dh, auth, created_at)` with `from_row`.
- Produces (store.py): tables `sessions(token_hash PK, email, created_at, expires_at)` and `push_subscriptions(id PK, endpoint UNIQUE, p256dh, auth, created_at)` (`CREATE TABLE IF NOT EXISTS`: existing databases gain them at the next start).
- Produces (service.py), all on `Core`:
  - `MAX_ROWID = 2**63 - 1` (module constant)
  - `record_run_tool(run_id: str, tool: str, summary: str) -> None` — touches `last_activity_at`, event `run.tool {tool, summary}`
  - `events_after(after_id: int, limit: int = 200) -> list[Event]` (oldest first), `last_event_id() -> int` (0 when empty)
  - `run_events(run_id: str, *, before: int | None = None, limit: int = 100) -> list[Event]` (one page, oldest first)
  - `latest_run_activity(run_id: str) -> Event | None` (newest `run.message` or `run.tool`)
  - `conversation(*, before: str | None = None, limit: int = 50) -> list[Message]` (`user_to_orch`/`orch_to_user` only, oldest first; unknown `before` raises `NotFound`)
  - `record_message(...)` now also writes `message.recorded` (subject `message`, data `{direction, channel}`, never the text)
  - `list_accounts() -> list[Account]`
  - `create_session(token_hash: str, email: str, expires_at: datetime) -> None` (prunes expired rows; event `auth.login`), `get_session(token_hash: str) -> Session | None` (unexpired only), `delete_session(token_hash: str) -> None` (event `auth.logout` once)
  - `save_push_subscription(endpoint: str, p256dh: str, auth: str) -> PushSubscription` (upsert by endpoint), `push_subscriptions() -> list[PushSubscription]`, `delete_push_subscription(endpoint: str, *, reason: str) -> bool` (events `push.subscribed` / `push.unsubscribed` carry the row id, never the endpoint)

- [ ] **Step 1: Write down the failure modes**

They are the docstring of the new test module below (seven items: paging gaps or repeats, newest-first feeds, question notices in the chat or a silent bad cursor, chat text copied into events, expired or clear-text sessions, duplicate push rows and endpoint leaks, `config_dir` leaks and finished runs counted as busy).

- [ ] **Step 2: Write the failing tests**

`switchboard/tests/test_service_dashboard.py` (new file):

```python
"""Core reads and records for the dashboard (M2b).

Failure modes pinned here:
1. events_after skips or repeats an event at a page boundary -> the live
   stream loses or duplicates activity.
2. run_events pages overlap, or come newest-first -> the activity feed shows
   events twice or upside down.
3. The conversation includes Telegram question notices (core_to_user), or an
   unknown `before` cursor silently returns the first page again.
4. message.recorded events copy the message text into the event log (the
   stream would carry chat text twice; the text belongs to messages).
5. An expired session still authenticates; the session token is stored in
   clear (a database copy would be a login); expired rows pile up forever.
6. Re-subscribing the same browser creates a second push row (two
   notifications per question); the endpoint (a bearer capability) leaks into
   the event log.
7. The accounts overview exposes config_dir, or counts finished runs as busy.
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def core(tmp_path, clock) -> Core:
    return Core(connect(tmp_path / "db.sqlite"), clock=clock)


def make_run(core: Core):
    task = core.create_task("T", "app")
    return core.create_run(task.id, "claude", "build", "claude-a", "/wt", "sb/t")


def test_events_after_pages_without_gaps_or_repeats(core):
    run = make_run(core)
    for i in range(7):
        core.record_run_message(run.id, f"m{i}")
    seen, cursor = [], 0
    while page := core.events_after(cursor, limit=3):
        seen += [e.id for e in page]
        cursor = page[-1].id
    assert seen == sorted(set(seen))
    assert seen[-1] == core.last_event_id()
    assert len(seen) == core.last_event_id()  # ids start at 1, no gaps
    assert core.events_after(core.last_event_id()) == []


def test_run_events_page_backwards_oldest_first(core):
    run = make_run(core)
    for i in range(5):
        core.record_run_tool(run.id, "Bash", f"echo {i}")
    newest = core.run_events(run.id, limit=3)
    assert [e.data.get("summary") for e in newest] == ["echo 2", "echo 3", "echo 4"]
    older = core.run_events(run.id, before=newest[0].id, limit=3)
    assert [e.id for e in older] < [e.id for e in newest]
    assert not {e.id for e in older} & {e.id for e in newest}
    assert all(e.subject_id == run.id for e in older + newest)
    assert newest[-1].kind == "run.tool" and newest[-1].data["tool"] == "Bash"


def test_record_run_tool_touches_the_run(core, clock):
    run = make_run(core)
    clock.now += timedelta(minutes=5)
    core.record_run_tool(run.id, "Read", "README.md")
    assert core.get_run(run.id).last_activity_at == "2026-10-01T12:05:00+00:00"
    latest = core.latest_run_activity(run.id)
    assert (latest.kind, latest.data) == (
        "run.tool", {"tool": "Read", "summary": "README.md"}
    )  # fmt: skip
    core.record_run_message(run.id, "done")
    assert core.latest_run_activity(run.id).data == {"text": "done"}
    assert core.latest_run_activity("r_none") is None


def test_conversation_pages_and_skips_question_notices(core):
    ids = []
    for i in range(4):
        ids.append(core.record_message("user_to_orch", "api", f"u{i}").id)
        core.record_message("core_to_user", "telegram", f"question {i}")
        ids.append(core.record_message("orch_to_user", "telegram", f"o{i}").id)
    last = core.conversation(limit=3)
    assert [m.text for m in last] == ["o2", "u3", "o3"]
    earlier = core.conversation(before=last[0].id, limit=10)
    assert [m.text for m in earlier] == ["u0", "o0", "u1", "o1", "u2"]
    with pytest.raises(NotFound):
        core.conversation(before="m_unknown")


def test_message_events_carry_no_text(core):
    message = core.record_message("orch_to_user", "web", "secret plans")
    [event] = core.events_after(0)
    assert (event.subject_type, event.subject_id, event.kind) == (
        "message", message.id, "message.recorded"
    )  # fmt: skip
    assert event.data == {"direction": "orch_to_user", "channel": "web"}


def test_sessions_expire_and_are_pruned(core, clock):
    later = clock.now + timedelta(days=30)
    core.create_session("hash-a", "me@example.com", later)
    session = core.get_session("hash-a")
    assert session is not None and session.email == "me@example.com"
    assert core.get_session("hash-b") is None
    clock.now = later
    assert core.get_session("hash-a") is None  # expires_at is exclusive
    core.create_session("hash-c", "me@example.com", later + timedelta(days=1))
    rows = core.conn.execute("SELECT token_hash FROM sessions").fetchall()
    assert [r["token_hash"] for r in rows] == ["hash-c"]  # hash-a pruned
    core.delete_session("hash-c")
    core.delete_session("hash-c")  # idempotent
    assert core.get_session("hash-c") is None
    kinds = [e.kind for e in core.events_after(0)]
    assert kinds == ["auth.login", "auth.login", "auth.logout"]


def test_push_subscriptions_upsert_by_endpoint(core):
    endpoint = "https://fcm.googleapis.com/fcm/send/abc"
    first = core.save_push_subscription(endpoint, "key-1", "auth-1")
    again = core.save_push_subscription(endpoint, "key-2", "auth-2")
    assert again.id == first.id
    [sub] = core.push_subscriptions()
    assert (sub.p256dh, sub.auth) == ("key-2", "auth-2")
    assert core.delete_push_subscription(endpoint, reason="user") is True
    assert core.delete_push_subscription(endpoint, reason="user") is False
    assert core.push_subscriptions() == []
    events = core.events_after(0)
    assert [e.kind for e in events] == [
        "push.subscribed", "push.subscribed", "push.unsubscribed"
    ]  # fmt: skip
    assert all(endpoint not in str(e) for e in events)


def test_list_accounts_counts_only_active_runs(core):
    core.conn.execute(
        "INSERT INTO accounts (alias, provider, config_dir, max_runs)"
        " VALUES ('claude-a', 'claude', '/secret/dir', 2)"
    )
    run = make_run(core)
    done = make_run(core)
    core.set_run_status(done.id, "done")
    [account] = core.list_accounts()
    assert account.alias == "claude-a" and account.active_runs == 1
    assert account.usable is True and account.max_runs == 2
    assert "/secret/dir" not in repr(account)
    core.set_run_status(run.id, "idle")
    assert core.list_accounts()[0].active_runs == 0
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_service_dashboard.py`
Expected: 8 failures, e.g. `AttributeError: 'Core' object has no attribute 'events_after'. Did you mean: 'events_for'?`, `... has no attribute 'record_run_tool'`, `... 'save_push_subscription'`, `... 'list_accounts'`.

- [ ] **Step 4: Implement**

`switchboard/src/switchboard/core/store.py`:

```diff
--- a/src/switchboard/core/store.py
+++ b/src/switchboard/core/store.py
@@ -43,6 +43,14 @@ CREATE INDEX IF NOT EXISTS messages_external ON messages(channel, external_id);
 CREATE TABLE IF NOT EXISTS kv (
   key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
 );
+CREATE TABLE IF NOT EXISTS sessions (
+  token_hash TEXT PRIMARY KEY, email TEXT NOT NULL,
+  created_at TEXT NOT NULL, expires_at TEXT NOT NULL
+);
+CREATE TABLE IF NOT EXISTS push_subscriptions (
+  id TEXT PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL,
+  auth TEXT NOT NULL, created_at TEXT NOT NULL
+);
 """
```

`switchboard/src/switchboard/core/models.py`:

```diff
--- a/src/switchboard/core/models.py
+++ b/src/switchboard/core/models.py
@@ -85,3 +85,51 @@ class Message:
     @classmethod
     def from_row(cls, row: sqlite3.Row) -> Self:
         return cls(**dict(row))
+
+
+@dataclass(frozen=True)
+class Event:
+    id: int
+    at: str
+    subject_type: str
+    subject_id: str
+    kind: str
+    data: dict[str, Any]
+
+    @classmethod
+    def from_row(cls, row: sqlite3.Row) -> Self:
+        d = dict(row)
+        d["data"] = json.loads(d.pop("data_json"))
+        return cls(**d)
+
+
+@dataclass(frozen=True)
+class Account:
+    """An account as the dashboard shows it: no config_dir."""
+
+    alias: str
+    provider: str
+    max_runs: int
+    cooldown_until: str | None
+    usable: bool
+    active_runs: int
+
+
+@dataclass(frozen=True)
+class Session:
+    email: str
+    created_at: str
+    expires_at: str
+
+
+@dataclass(frozen=True)
+class PushSubscription:
+    id: str
+    endpoint: str
+    p256dh: str
+    auth: str
+    created_at: str
+
+    @classmethod
+    def from_row(cls, row: sqlite3.Row) -> Self:
+        return cls(**dict(row))
```

`switchboard/src/switchboard/core/service.py`:

```diff
--- a/src/switchboard/core/service.py
+++ b/src/switchboard/core/service.py
@@ -5,9 +5,22 @@ from contextlib import contextmanager
 from datetime import datetime
 from typing import Any
 
-from switchboard.core.models import MESSAGE_DIRECTIONS, Message, Question, Run, Task
+from switchboard.core.models import (
+    ACTIVE_RUN_STATUSES,
+    MESSAGE_DIRECTIONS,
+    Account,
+    Event,
+    Message,
+    PushSubscription,
+    Question,
+    Run,
+    Session,
+    Task,
+)
 from switchboard.core.store import iso, new_id, utcnow
 
+MAX_ROWID = 2**63 - 1  # SQLite's largest INTEGER: "no cursor yet"
+
 
 class NotFound(Exception):
     pass
@@ -273,6 +286,16 @@ class Core:
             )
             self._event("run", run_id, "run.message", text=text)
 
+    def record_run_tool(self, run_id: str, tool: str, summary: str) -> None:
+        """A tool call by the run's agent; `summary` is already bounded and
+        redacted (switchboard.activity.summarize_tool)."""
+        with self.tx():
+            self.conn.execute(
+                "UPDATE runs SET last_activity_at = ? WHERE id = ?",
+                (self.now(), run_id),
+            )
+            self._event("run", run_id, "run.tool", tool=tool, summary=summary)
+
     # --- questions -------------------------------------------------------
 
     def raise_question(self, run_id: str, kind: str, body: dict[str, Any]) -> Question:
@@ -357,6 +380,38 @@ class Core:
 
     # --- generic events --------------------------------------------------
 
+    def events_after(self, after_id: int, limit: int = 200) -> list[Event]:
+        """Events with id > after_id, oldest first (the live stream's source)."""
+        rows = self.conn.execute(
+            "SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?",
+            (after_id, limit),
+        )
+        return [Event.from_row(r) for r in rows]
+
+    def last_event_id(self) -> int:
+        row = self.conn.execute("SELECT COALESCE(MAX(id), 0) AS id FROM events")
+        return int(row.fetchone()["id"])
+
+    def run_events(
+        self, run_id: str, *, before: int | None = None, limit: int = 100
+    ) -> list[Event]:
+        """One page of a run's events, oldest first; `before` pages backwards."""
+        rows = self.conn.execute(
+            "SELECT * FROM events WHERE subject_type = 'run' AND subject_id = ?"
+            " AND id < ? ORDER BY id DESC LIMIT ?",
+            (run_id, MAX_ROWID if before is None else before, limit),
+        ).fetchall()
+        return [Event.from_row(r) for r in reversed(rows)]
+
+    def latest_run_activity(self, run_id: str) -> Event | None:
+        """The run's newest assistant text or tool call."""
+        row = self.conn.execute(
+            "SELECT * FROM events WHERE subject_type = 'run' AND subject_id = ?"
+            " AND kind IN ('run.message', 'run.tool') ORDER BY id DESC LIMIT 1",
+            (run_id,),
+        ).fetchone()
+        return Event.from_row(row) if row else None
+
     def record_event(
         self, subject_type: str, subject_id: str, event_kind: str, **data: Any
     ) -> None:
@@ -382,6 +437,12 @@ class Core:
                 " created_at) VALUES (?,?,?,?,?,?)",
                 (message_id, direction, channel, text, question_id, self.now()),
             )
+            # Not a state transition: this row only tells the live stream that
+            # the conversation changed (the text stays in messages).
+            self._event(
+                "message", message_id, "message.recorded",
+                direction=direction, channel=channel,
+            )
         return self.get_message(message_id)
 
     def get_message(self, message_id: str) -> Message:
@@ -426,6 +487,19 @@ class Core:
         )
         return [Message.from_row(r) for r in rows]
 
+    def conversation(
+        self, *, before: str | None = None, limit: int = 50
+    ) -> list[Message]:
+        """User <-> orchestrator messages, oldest first; `before` is a message id
+        and pages backwards."""
+        cursor = MAX_ROWID if before is None else self.message_rowid(before)
+        rows = self.conn.execute(
+            "SELECT * FROM messages WHERE direction IN ('user_to_orch', "
+            "'orch_to_user') AND rowid < ? ORDER BY rowid DESC LIMIT ?",
+            (cursor, limit),
+        ).fetchall()
+        return [Message.from_row(r) for r in reversed(rows)]
+
     def message_rowid(self, message_id: str) -> int:
         row = self.conn.execute(
             "SELECT rowid FROM messages WHERE id = ?", (message_id,)
@@ -475,3 +549,111 @@ class Core:
                     " updated_at = excluded.updated_at",
                     (key, value, self.now()),
                 )
+
+    # --- dashboard reads ---------------------------------------------------
+
+    def list_accounts(self) -> list[Account]:
+        marks = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
+        rows = self.conn.execute(
+            "SELECT a.alias, a.provider, a.max_runs, a.cooldown_until, a.usable,"
+            " (SELECT COUNT(*) FROM runs r WHERE r.account = a.alias"
+            f" AND r.status IN ({marks})) AS active_runs"
+            " FROM accounts a ORDER BY a.alias",
+            ACTIVE_RUN_STATUSES,
+        )
+        return [
+            Account(
+                alias=r["alias"],
+                provider=r["provider"],
+                max_runs=int(r["max_runs"]),
+                cooldown_until=r["cooldown_until"],
+                usable=bool(r["usable"]),
+                active_runs=int(r["active_runs"]),
+            )
+            for r in rows
+        ]
+
+    # --- sign-in sessions (only the SHA-256 of the cookie is stored) -------
+
+    def create_session(
+        self, token_hash: str, email: str, expires_at: datetime
+    ) -> None:
+        with self.tx():
+            self.conn.execute(
+                "DELETE FROM sessions WHERE expires_at <= ?", (self.now(),)
+            )
+            self.conn.execute(
+                "INSERT INTO sessions (token_hash, email, created_at, expires_at)"
+                " VALUES (?,?,?,?)",
+                (token_hash, email, self.now(), iso(expires_at)),
+            )
+            self._event("auth", email, "auth.login")
+
+    def get_session(self, token_hash: str) -> Session | None:
+        """The session if it exists and has not expired."""
+        row = self.conn.execute(
+            "SELECT email, created_at, expires_at FROM sessions"
+            " WHERE token_hash = ? AND expires_at > ?",
+            (token_hash, self.now()),
+        ).fetchone()
+        return Session(**dict(row)) if row else None
+
+    def delete_session(self, token_hash: str) -> None:
+        with self.tx():
+            row = self.conn.execute(
+                "SELECT email FROM sessions WHERE token_hash = ?", (token_hash,)
+            ).fetchone()
+            if row is None:
+                return
+            self.conn.execute(
+                "DELETE FROM sessions WHERE token_hash = ?", (token_hash,)
+            )
+            self._event("auth", row["email"], "auth.logout")
+
+    # --- Web Push subscriptions (the endpoint is a capability: no events
+    # carry it) ---------------------------------------------------------------
+
+    def save_push_subscription(
+        self, endpoint: str, p256dh: str, auth: str
+    ) -> PushSubscription:
+        """Insert, or refresh the keys of, the subscription for `endpoint`."""
+        with self.tx():
+            row = self.conn.execute(
+                "SELECT id FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
+            ).fetchone()
+            sub_id = row["id"] if row else new_id("p")
+            self.conn.execute(
+                "INSERT INTO push_subscriptions (id, endpoint, p256dh, auth,"
+                " created_at) VALUES (?,?,?,?,?) ON CONFLICT(endpoint) DO UPDATE"
+                " SET p256dh = excluded.p256dh, auth = excluded.auth",
+                (sub_id, endpoint, p256dh, auth, self.now()),
+            )
+            self._event("push", sub_id, "push.subscribed")
+        return self._push_subscription(sub_id)
+
+    def _push_subscription(self, sub_id: str) -> PushSubscription:
+        row = self.conn.execute(
+            "SELECT * FROM push_subscriptions WHERE id = ?", (sub_id,)
+        ).fetchone()
+        if row is None:
+            raise NotFound(sub_id)
+        return PushSubscription.from_row(row)
+
+    def push_subscriptions(self) -> list[PushSubscription]:
+        rows = self.conn.execute(
+            "SELECT * FROM push_subscriptions ORDER BY created_at, rowid"
+        )
+        return [PushSubscription.from_row(r) for r in rows]
+
+    def delete_push_subscription(self, endpoint: str, *, reason: str) -> bool:
+        with self.tx():
+            row = self.conn.execute(
+                "SELECT id FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
+            ).fetchone()
+            if row is None:
+                return False
+            self.conn.execute(
+                "DELETE FROM push_subscriptions WHERE id = ?", (row["id"],)
+            )
+            self._event("push", row["id"], "push.unsubscribed", reason=reason)
+        return True
```

- [ ] **Step 5: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_service_dashboard.py`
Expected: `8 passed`.

Run: `uv run pytest -q && uv run ruff check .`
Expected: `487 passed, 2 skipped, 1 deselected` and `All checks passed!` (the M1 and M2 artifacts are unchanged: they list task, run and question events only).

- [ ] **Step 6: Commit**

```bash
git add switchboard/src/switchboard/core/store.py switchboard/src/switchboard/core/models.py \
  switchboard/src/switchboard/core/service.py switchboard/tests/test_service_dashboard.py
git commit -m "feat(switchboard): core paging reads, sessions, push subscriptions, run.tool and message events

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 3: Agent activity — tool calls as `run.tool` and `orchestrator.tool` events

**Files:**
- Create: `switchboard/src/switchboard/activity.py`
- Modify: `switchboard/src/switchboard/runtimes/base.py` (`RuntimeCallbacks`), `switchboard/src/switchboard/runtimes/claude.py` (`_pump`), `switchboard/src/switchboard/runtimes/fake.py`, `switchboard/src/switchboard/core/runs.py` (`RunManager.tool_use`), `switchboard/src/switchboard/orchestrator/tools.py` (`_guarded`, `OrchestratorTools.record_tool`), `switchboard/src/switchboard/orchestrator/claude_brain.py` (`on_tool`), `switchboard/src/switchboard/app.py` (`claude_brain_factory`)
- Test: `switchboard/tests/test_activity.py` (new), `switchboard/tests/test_runs.py`, `switchboard/tests/test_claude_runtime.py`, `switchboard/tests/test_orchestrator_tools.py`, `switchboard/tests/test_claude_brain.py`, `switchboard/tests/test_app.py`

**Interfaces:**
- Consumes: `Core.record_run_tool(run_id, tool, summary)`, `Core.record_event(subject_type, subject_id, event_kind, **data)` (Task 2); `claude_agent_sdk.ToolUseBlock(id: str, name: str, input: dict[str, Any])` (0.2.162, checked); `ClaudeBrain._can_use_tool(tool_name, tool_input, context)`.
- Produces (activity.py): `SUMMARY_MAX = 200`, `REDACTED = "***"`, `redact(text: str) -> str`, `one_line(text: str, limit: int = SUMMARY_MAX) -> str`, `summarize_tool(name: str, tool_input: Any) -> str` (Bash → command, Read/Write/Edit → path, Grep → `pattern in path`, MCP/unknown tools → argument names only, never values), `summarize_args(args: Any) -> str` (orchestrator tools).
- Produces: `RuntimeCallbacks.tool_use(run_id: str, tool: str, tool_input: dict[str, Any]) -> None` (called by `ClaudeRuntime._pump` for every `ToolUseBlock`, after the text); `RunManager.tool_use(...)` (ignored for `done`/`stopped` runs); `FakeRuntime.say(run_id, text)` and `FakeRuntime.use_tool(run_id, tool, tool_input)` (both report `activity` first, like the Claude pump); `OrchestratorTools.record_tool(tool_name: str, summary: str, ok: bool) -> None` (never raises); `ClaudeBrain(..., on_tool: Callable[[str, str, bool], None] | None = None)`; events `run.tool {tool, summary}` and `orchestrator.tool {tool, summary, ok}` (subject `orchestrator`/`orchestrator`).

- [ ] **Step 1: Write down the failure modes**

They are the docstring of `tests/test_activity.py` (file content, edit text or MCP argument values stored; credentials in commands stored verbatim; a multi-line or huge command bloating every row; a malformed input raising inside the message pump) and the comment above the new tests in `test_orchestrator_tools.py` (refused calls not recorded; a failing event log failing the tool).

- [ ] **Step 2: Write the failing tests**

`switchboard/tests/test_activity.py` (new file):

```python
"""Tool-call summaries for the live activity feed.

Failure modes pinned here:
1. A Write/Edit call's file content, or an MCP tool's argument values, end up
   in the event log and on the dashboard.
2. A command carrying a credential (an env assignment, a --password flag, a
   bearer header, a token in a URL, a well-known token shape) is stored and
   streamed verbatim.
3. A multi-line or huge command bloats every event row and breaks the
   one-line feed.
4. A malformed tool input (not a dict, a non-string field) raises inside the
   runtime's message pump, which would fail the run.
"""

import pytest

from switchboard.activity import (
    REDACTED,
    SUMMARY_MAX,
    one_line,
    redact,
    summarize_args,
    summarize_tool,
)


@pytest.mark.parametrize(
    ("tool", "tool_input", "summary"),
    [
        ("Bash", {"command": "uv run pytest -q"}, "uv run pytest -q"),
        ("Read", {"file_path": "src/app.py"}, "src/app.py"),
        ("Write", {"file_path": "a.py", "content": "API_KEY = 'x'"}, "a.py"),
        ("Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"}, "a.py"),
        ("Glob", {"pattern": "**/*.py"}, "**/*.py"),
        ("Grep", {"pattern": "TODO", "path": "src"}, "TODO in src"),
        ("TodoWrite", {"todos": [{}, {}]}, "2 todos"),
        ("AskUserQuestion", {"questions": [{}]}, "1 question(s)"),
        ("mcp__db__query", {"sql": "select secret", "db": "prod"}, "db, sql"),
        ("Bash", "not a dict", ""),
        ("Bash", {"command": ["ls"]}, ""),
    ],
)
def test_summaries_name_the_target_never_the_content(tool, tool_input, summary):
    assert summarize_tool(tool, tool_input) == summary


@pytest.mark.parametrize(
    "command",
    [
        "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 gh pr list",
        "export AWS_SECRET_ACCESS_KEY=abc123def456",
        "mysql --password hunter2 -e 'select 1'",
        "curl --token=abcdefghijkl https://api.example.com",
        'curl -H "Authorization: Bearer abcdefghijklmnop" https://x.io',
        "git clone https://user:hunter2@example.com/repo.git",
        "echo sk-abcdefghijklmnopqrstuvwxyz",
        "echo AKIAABCDEFGHIJKLMNOP",
        "echo eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl",
    ],
)
def test_credentials_are_redacted(command):
    summary = summarize_tool("Bash", {"command": command})
    assert REDACTED in summary
    for secret in ("hunter2", "abcdefghijklmnop", "abc123def456", "ghp_",
                   "sk-abc", "AKIAABC", "c2lnbmF0dXJl"):  # fmt: skip
        assert secret not in summary, summary


def test_summaries_are_one_bounded_line():
    long = "echo " + "x" * 1000 + "\n\nrm -rf build"
    summary = summarize_tool("Bash", {"command": long})
    assert "\n" not in summary and len(summary) == SUMMARY_MAX
    assert summary.endswith("…")
    assert one_line("a\n  b\tc") == "a b c"


def test_ordinary_text_is_left_alone():
    assert redact("git commit -m 'fix the author list'") == (
        "git commit -m 'fix the author list'"
    )


def test_orchestrator_args_are_short_and_redacted():
    summary = summarize_args(
        {
            "title": "Fix README",
            "start": True,
            "task_ids": ["t_1", "t_2"],
            "text": "use TOKEN=abc123456789 " + "y" * 200,
            "nested": {"x": 1},
        }
    )
    assert summary.startswith("start=True task_ids=[2] text=use TOKEN=***")
    assert summary.endswith("title=Fix README")
    assert "abc123456789" not in summary and "nested" not in summary
    assert summarize_args("oops") == ""
```

`switchboard/tests/test_runs.py`:

```diff
--- a/tests/test_runs.py
+++ b/tests/test_runs.py
@@ -537,3 +537,19 @@ async def test_spec_carries_the_repo_git_dir(env):
     await manager.start_task(core.create_task("T", "app").id)
     spec, _ = fake.started[0]
     assert spec.git_dir == manager.config.repos[0].path / ".git"
+
+
+async def test_tool_use_is_recorded_as_a_bounded_summary(env):
+    core, manager, fake, _ = env
+    task = core.create_task("Fix bug", "app")
+    run = await manager.start_task(task.id)
+    await fake.use_tool(run.id, "Bash", {"command": "TOKEN=abc123456789 make"})
+    await fake.use_tool(run.id, "Write", {"file_path": "a.py", "content": "x"})
+    tools = [e for e in core.run_events(run.id) if e.kind == "run.tool"]
+    assert [e.data for e in tools] == [
+        {"tool": "Bash", "summary": "TOKEN=*** make"},
+        {"tool": "Write", "summary": "a.py"},
+    ]
+    await manager.stop(run.id)
+    await fake.use_tool(run.id, "Bash", {"command": "late"})  # ignored
+    assert [e.kind for e in core.run_events(run.id)][-1] == "run.status"
```

`Recorder` (the callbacks fake in `test_claude_runtime.py`) gets `tool_use`, and the existing tool-only test now expects the calls:

`switchboard/tests/test_claude_runtime.py`:

```diff
--- a/tests/test_claude_runtime.py
+++ b/tests/test_claude_runtime.py
@@ -69,6 +69,9 @@ class Recorder:
     async def message(self, run_id, text):
         self.events.append(("message", text))
 
+    async def tool_use(self, run_id, tool, tool_input):
+        self.events.append(("tool", tool, tool_input))
+
     async def question(self, run_id, kind, body):
         self.events.append(("question", kind, body))
         if self.raises:
@@ -321,6 +324,30 @@ async def test_every_stream_message_counts_as_activity(tmp_path):
     await asyncio.sleep(0.01)
     assert rec.activity_count == 3
     assert not [e for e in rec.events if e[0] == "message"]  # no text: no message
+    assert [e for e in rec.events if e[0] == "tool"] == [
+        ("tool", "Bash", {"command": "ls"}),
+        ("tool", "Bash", {"command": "ls"}),
+    ]
+    await rt.close("r_1")
+
+
+async def test_text_then_tool_calls_are_reported_in_order(tmp_path):
+    rt, rec, client = await start(tmp_path)
+    mixed = AssistantMessage(
+        content=[
+            TextBlock(text="Running the tests."),
+            ToolUseBlock(id="tu_1", name="Bash", input={"command": "uv run pytest"}),
+            ToolUseBlock(id="tu_2", name="Read", input={"file_path": "README.md"}),
+        ],
+        model="m",
+    )
+    await client.inbox.put(mixed)
+    await asyncio.sleep(0.01)
+    assert rec.events == [
+        ("message", "Running the tests."),
+        ("tool", "Bash", {"command": "uv run pytest"}),
+        ("tool", "Read", {"file_path": "README.md"}),
+    ]
     await rt.close("r_1")
```

`switchboard/tests/test_orchestrator_tools.py`:

```diff
--- a/tests/test_orchestrator_tools.py
+++ b/tests/test_orchestrator_tools.py
@@ -397,3 +397,33 @@ async def test_stop_and_close_work_once_the_question_is_answered(env) -> None:
     assert payload(await env.tools.stop_run({"run_id": rid}))["status"] == "stopped"
     closed = payload(await env.tools.close_task({"task_id": tid, "status": "done"}))
     assert closed["status"] == "done"
+
+
+# M2b: every tool call is recorded as an orchestrator.tool event (the
+# dashboard shows what the orchestrator is doing), including refused calls,
+# and a failure to record never changes the tool's result.
+
+
+def orchestrator_events(core):
+    return [e.data for e in core.events_after(0) if e.kind == "orchestrator.tool"]
+
+
+async def test_tool_calls_are_recorded_with_outcome(env):
+    ok = await env.tools.create_task(new_task(title="Fix README"))
+    assert not ok.get("is_error")
+    refused = await env.tools.stop_run({"run_id": "r_missing"})
+    assert refused["is_error"]
+    assert orchestrator_events(env.core) == [
+        {"tool": "create_task", "summary": "body= repo=app title=Fix README",
+         "ok": True},
+        {"tool": "stop_run", "summary": "run_id=r_missing", "ok": False},
+    ]  # fmt: skip
+
+
+async def test_a_failing_event_log_does_not_fail_the_tool(env, monkeypatch):
+    def broken(*args, **kwargs):
+        raise RuntimeError("database is locked")
+
+    monkeypatch.setattr(env.core, "record_event", broken)
+    result = await env.tools.status({})
+    assert not result.get("is_error")
```

`switchboard/tests/test_claude_brain.py`:

```diff
--- a/tests/test_claude_brain.py
+++ b/tests/test_claude_brain.py
@@ -452,3 +452,20 @@ async def test_can_use_tool_delegates_and_denies_on_policy_errors(
     denied = await brain._can_use_tool("Read", {"file_path": "/x"}, ctx)
     assert isinstance(denied, PermissionResultDeny)
     assert denied.interrupt is False
+
+
+async def test_built_in_tool_calls_are_reported(brain, tmp_path) -> None:
+    seen = []
+    brain.on_tool = lambda *args: seen.append(args)
+    ctx = ToolPermissionContext()
+    inside = str(tmp_path / "repo" / "README.md")
+    await brain._can_use_tool("Read", {"file_path": inside}, ctx)
+    await brain._can_use_tool("Bash", {"command": "cat /etc/passwd"}, ctx)
+    assert seen == [("Read", inside, True), ("Bash", "cat /etc/passwd", False)]
+
+    def broken(*args):
+        raise RuntimeError("log down")
+
+    brain.on_tool = broken
+    allowed = await brain._can_use_tool("Read", {"file_path": inside}, ctx)
+    assert isinstance(allowed, PermissionResultAllow)
```

`switchboard/tests/test_app.py`:

```diff
--- a/tests/test_app.py
+++ b/tests/test_app.py
@@ -354,3 +354,18 @@ def test_push_without_its_key_refuses_to_start(config):
     with pytest.raises(RuntimeError, match="SWITCHBOARD_VAPID_PRIVATE_KEY"):
         build(with_push(config), runtimes={"claude": FakeRuntime()}, environ={})
     assert not config.settings.db_path.exists()
+
+
+def test_the_orchestrator_brain_records_its_tool_calls(config):
+    from switchboard.app import claude_brain_factory
+    from switchboard.orchestrator.tools import OrchestratorTools
+
+    _, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
+
+    async def send(text: str) -> None:
+        pass
+
+    tools = OrchestratorTools(manager, send)
+    brain = claude_brain_factory(config)(tools)
+    assert brain.on_tool == tools.record_tool
+    manager.core.conn.close()
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_activity.py`
Expected: `ModuleNotFoundError: No module named 'switchboard.activity'`.

Run: `uv run pytest -q tests/test_runs.py tests/test_orchestrator_tools.py tests/test_claude_brain.py tests/test_claude_runtime.py tests/test_app.py`
Expected: 6 failed — `AttributeError: 'FakeRuntime' object has no attribute 'use_tool'`, `'ClaudeBrain' object has no attribute 'on_tool'`, and assertion errors where no `tool` events or `orchestrator.tool` rows were recorded.

- [ ] **Step 4: Implement**

`switchboard/src/switchboard/activity.py` (new file):

```python
"""One-line, bounded, secret-free summaries of agent tool calls.

Stored in `run.tool` / `orchestrator.tool` events and streamed to the
dashboard, so a summary never contains file contents, edit text or anything
that looks like a credential. Redaction is best effort; the inputs that carry
content (Write, Edit, MCP tool arguments) are reduced to a path or to argument
names instead.
"""

import re
from typing import Any

SUMMARY_MAX = 200
REDACTED = "***"

# Which input field summarizes each built-in tool (never a content field).
_FIELD = {
    "Bash": "command",
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
    "Glob": "pattern",
    "WebFetch": "url",
    "WebSearch": "query",
    "Task": "description",
    "Agent": "description",
    "Skill": "skill",
}

# Applied in order; each keeps group 1 (and group 3) and hides group 2.
_SECRETS = (
    # Authorization header values
    re.compile(r"(?i)(\b(?:bearer|basic|token)\s+)([A-Za-z0-9._~+/=-]{8,})"),
    # user:password@ in URLs
    re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)"),
    # NAME=value / NAME: value where NAME mentions a secret
    re.compile(
        r"(?i)\b([A-Z0-9_.-]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|"
        r"ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIALS?|AUTH)[A-Z0-9_.-]*"
        r"\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
    ),
    # --password value, --token=value
    re.compile(
        r"(?i)(--?(?:token|password|passwd|secret|api-key|apikey|auth)[= ]\s*)"
        r"(\"[^\"]*\"|'[^']*'|\S+)"
    ),
)
# Well-known token shapes, replaced whole.
_TOKENS = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"glpat-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"\.[A-Za-z0-9_-]+)"
)


def _hide(match: re.Match[str]) -> str:
    tail = match.group(3) if match.re.groups >= 3 else ""
    return match.group(1) + REDACTED + tail


def redact(text: str) -> str:
    text = _TOKENS.sub(REDACTED, text)
    for pattern in _SECRETS:
        text = pattern.sub(_hide, text)
    return text


def one_line(text: str, limit: int = SUMMARY_MAX) -> str:
    """Collapse whitespace and cut to `limit` characters (ending with "…")."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def summarize_tool(name: str, tool_input: Any) -> str:
    """What a tool call is about, for the activity feed."""
    if not isinstance(tool_input, dict):
        return ""
    if name == "Grep":
        pattern, path = tool_input.get("pattern"), tool_input.get("path")
        text = str(pattern) if isinstance(pattern, str) else ""
        if isinstance(path, str) and path:
            text = f"{text} in {path}"
    elif name == "TodoWrite":
        todos = tool_input.get("todos")
        text = f"{len(todos)} todos" if isinstance(todos, list) else ""
    elif name == "AskUserQuestion":
        questions = tool_input.get("questions")
        text = f"{len(questions)} question(s)" if isinstance(questions, list) else ""
    elif (field := _FIELD.get(name)) is not None:
        value = tool_input.get(field)
        text = value if isinstance(value, str) else ""
    else:
        # MCP and unknown tools: argument names only, never their values.
        text = ", ".join(sorted(str(k) for k in tool_input)[:10])
    return one_line(redact(text))


def summarize_args(args: Any) -> str:
    """Orchestrator tool arguments: short string values, redacted."""
    if not isinstance(args, dict):
        return ""
    parts = []
    for key in sorted(args):
        value = args[key]
        if isinstance(value, str):
            parts.append(f"{key}={one_line(value, 60)}")
        elif isinstance(value, bool | int):
            parts.append(f"{key}={value}")
        elif isinstance(value, list):
            parts.append(f"{key}=[{len(value)}]")
    return one_line(redact(" ".join(parts)))
```

`switchboard/src/switchboard/runtimes/base.py`:

```diff
--- a/src/switchboard/runtimes/base.py
+++ b/src/switchboard/runtimes/base.py
@@ -21,6 +21,12 @@ class RuntimeCallbacks(Protocol):
 
     async def session_started(self, run_id: str, session_id: str) -> None: ...
     async def message(self, run_id: str, text: str) -> None: ...
+    async def tool_use(
+        self, run_id: str, tool: str, tool_input: dict[str, Any]
+    ) -> None:
+        """The agent called a tool (before any permission decision)."""
+        ...
+
     async def question(
         self, run_id: str, kind: str, body: dict[str, Any]
     ) -> dict[str, Any]: ...
```

`switchboard/src/switchboard/runtimes/claude.py`:

```diff
--- a/src/switchboard/runtimes/claude.py
+++ b/src/switchboard/runtimes/claude.py
@@ -16,6 +16,7 @@ from claude_agent_sdk import (
     SystemMessage,
     TextBlock,
     ToolPermissionContext,
+    ToolUseBlock,
 )
 
 from switchboard.config import Config, SandboxConfig
@@ -159,6 +160,9 @@ class ClaudeRuntime:
                     )
                     if text:
                         await cb.message(run_id, text)
+                    for block in msg.content:
+                        if isinstance(block, ToolUseBlock):
+                            await cb.tool_use(run_id, block.name, block.input)
                 elif isinstance(msg, ResultMessage):
                     await cb.session_started(run_id, msg.session_id)
                     if msg.is_error:
```

`switchboard/src/switchboard/runtimes/fake.py`:

```diff
--- a/src/switchboard/runtimes/fake.py
+++ b/src/switchboard/runtimes/fake.py
@@ -42,3 +42,17 @@ class FakeRuntime:
     def ask(self, run_id: str, kind: str, body: dict[str, Any]) -> asyncio.Task:
         assert self.callbacks
         return asyncio.create_task(self.callbacks.question(run_id, kind, body))
+
+    async def say(self, run_id: str, text: str) -> None:
+        """The agent writes text (as the Claude runtime reports it)."""
+        assert self.callbacks
+        await self.callbacks.activity(run_id)
+        await self.callbacks.message(run_id, text)
+
+    async def use_tool(
+        self, run_id: str, tool: str, tool_input: dict[str, Any]
+    ) -> None:
+        """The agent calls a tool (as the Claude runtime reports it)."""
+        assert self.callbacks
+        await self.callbacks.activity(run_id)
+        await self.callbacks.tool_use(run_id, tool, tool_input)
```

`switchboard/src/switchboard/core/runs.py`:

```diff
--- a/src/switchboard/core/runs.py
+++ b/src/switchboard/core/runs.py
@@ -5,6 +5,7 @@ from datetime import datetime, timedelta
 from pathlib import Path
 from typing import Any, Literal
 
+from switchboard.activity import summarize_tool
 from switchboard.config import Config
 from switchboard.core import capacity, worktrees
 from switchboard.core.models import Question, Run, Task
@@ -212,6 +213,13 @@ class RunManager:
             return
         self.core.record_run_message(run_id, text)
 
+    async def tool_use(
+        self, run_id: str, tool: str, tool_input: dict[str, Any]
+    ) -> None:
+        if self._closed(run_id):
+            return
+        self.core.record_run_tool(run_id, tool, summarize_tool(tool, tool_input))
+
     async def question(
         self, run_id: str, kind: str, body: dict[str, Any]
     ) -> dict[str, Any]:
```

`_guarded` keeps its behaviour (every exception becomes an error result) and now records each call, refused ones included:

`switchboard/src/switchboard/orchestrator/tools.py`:

```diff
--- a/src/switchboard/orchestrator/tools.py
+++ b/src/switchboard/orchestrator/tools.py
@@ -16,6 +16,7 @@ from typing import Any
 
 from claude_agent_sdk import McpSdkServerConfig, create_sdk_mcp_server, tool
 
+from switchboard.activity import summarize_args
 from switchboard.core.runs import RunClosed, RunManager
 from switchboard.core.service import NotFound
 from switchboard.core.snapshot import status_snapshot
@@ -77,23 +78,33 @@ def _guarded(method: Handler) -> Handler:
 
     @functools.wraps(method)
     async def wrapper(self: "OrchestratorTools", args: dict[str, Any]) -> ToolResult:
-        if not isinstance(args, dict):
-            return _error("arguments must be an object")
-        try:
-            return await method(self, args)
-        except ToolInputError as exc:
-            return _error(str(exc))
-        except NotFound as exc:
-            return _error(f"not found: {exc}")
-        except RunClosed as exc:
-            return _error(f"run {exc} is closed")
-        except Exception as exc:
-            log.exception("orchestrator tool %s failed", method.__name__)
-            return _error(f"{method.__name__} failed: {type(exc).__name__}: {exc}")
+        result = await _run(method, self, args)
+        self.record_tool(
+            method.__name__, summarize_args(args), not result.get("is_error", False)
+        )
+        return result
 
     return wrapper
 
 
+async def _run(
+    method: Handler, tools: "OrchestratorTools", args: dict[str, Any]
+) -> ToolResult:
+    if not isinstance(args, dict):
+        return _error("arguments must be an object")
+    try:
+        return await method(tools, args)
+    except ToolInputError as exc:
+        return _error(str(exc))
+    except NotFound as exc:
+        return _error(f"not found: {exc}")
+    except RunClosed as exc:
+        return _error(f"run {exc} is closed")
+    except Exception as exc:
+        log.exception("orchestrator tool %s failed", method.__name__)
+        return _error(f"{method.__name__} failed: {type(exc).__name__}: {exc}")
+
+
 def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
     return {
         "type": "object",
@@ -186,6 +197,17 @@ class OrchestratorTools:
         self.core = manager.core
         self.send_to_user = send_to_user
 
+    def record_tool(self, tool_name: str, summary: str, ok: bool) -> None:
+        """An `orchestrator.tool` event for the dashboard; never raises (a
+        tool's effect must not be reported as failed because of the log)."""
+        try:
+            self.core.record_event(
+                "orchestrator", "orchestrator", "orchestrator.tool",
+                tool=tool_name, summary=summary, ok=ok,
+            )
+        except Exception:
+            log.exception("could not record orchestrator tool %s", tool_name)
+
     @_guarded
     async def status(self, args: dict[str, Any]) -> ToolResult:
         return _ok(status_snapshot(self.core))
```

`switchboard/src/switchboard/orchestrator/claude_brain.py`:

```diff
--- a/src/switchboard/orchestrator/claude_brain.py
+++ b/src/switchboard/orchestrator/claude_brain.py
@@ -19,6 +19,7 @@ from claude_agent_sdk import (
     ToolPermissionContext,
 )
 
+from switchboard.activity import summarize_tool
 from switchboard.config import RepoConfig, SandboxConfig
 from switchboard.orchestrator.agent import BrainReply
 from switchboard.orchestrator.policy import (
@@ -130,6 +131,7 @@ class ClaudeBrain:
         cli_path: Path | None = None,
         sandbox: SandboxConfig | None = None,
         client_factory: Callable[..., Any] = ClaudeSDKClient,
+        on_tool: Callable[[str, str, bool], None] | None = None,
     ) -> None:
         self.model = model
         self.config_dir = config_dir
@@ -140,6 +142,9 @@ class ClaudeBrain:
         self.cli_path = cli_path
         self.sandbox = sandbox
         self.client_factory = client_factory
+        # (tool name, summary, allowed) for each built-in tool call (the MCP
+        # tools record themselves in OrchestratorTools).
+        self.on_tool = on_tool
         self._client: Any = None
 
     def options(self, session_id: str | None) -> ClaudeAgentOptions:
@@ -232,6 +237,11 @@ class ClaudeBrain:
         except Exception:
             log.exception("orchestrator policy failed for %s; denied", tool_name)
             allowed = False
+        if self.on_tool is not None:
+            try:
+                self.on_tool(tool_name, summarize_tool(tool_name, tool_input), allowed)
+            except Exception:
+                log.exception("could not record orchestrator tool %s", tool_name)
         if allowed:
             return PermissionResultAllow()
         return PermissionResultDeny(message=DENIED)
```

`switchboard/src/switchboard/app.py`:

```diff
--- a/src/switchboard/app.py
+++ b/src/switchboard/app.py
@@ -50,6 +50,7 @@ def claude_brain_factory(config: Config) -> BrainFactory:
             repos=config.repos,
             cli_path=s.worker_cli,
             sandbox=s.sandbox,
+            on_tool=tools.record_tool,
         )
 
     return factory
```

- [ ] **Step 5: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_activity.py tests/test_runs.py tests/test_orchestrator_tools.py tests/test_claude_brain.py tests/test_claude_runtime.py tests/test_app.py`
Expected: `158 passed`.

Run: `uv run pytest -q && uv run ruff check .`
Expected: `516 passed, 2 skipped, 1 deselected` and `All checks passed!` (the M2 artifact is unchanged: its scripted brain calls the real tools, which now also write `orchestrator.tool` rows the artifact does not list).

- [ ] **Step 6: Commit**

```bash
git add switchboard/src/switchboard/activity.py switchboard/src/switchboard/runtimes \
  switchboard/src/switchboard/core/runs.py switchboard/src/switchboard/orchestrator \
  switchboard/src/switchboard/app.py switchboard/tests/test_activity.py switchboard/tests/test_runs.py \
  switchboard/tests/test_claude_runtime.py switchboard/tests/test_orchestrator_tools.py \
  switchboard/tests/test_claude_brain.py switchboard/tests/test_app.py
git commit -m "feat(switchboard): record agent and orchestrator tool calls as bounded, redacted events

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 4: Google sign-in (OIDC with PKCE) and sessions — the second lock

**Files:**
- Create: `switchboard/src/switchboard/web/oidc.py`, `switchboard/src/switchboard/web/signin.py`, `switchboard/src/switchboard/web/models.py`, `switchboard/tests/oidc_fakes.py`
- Modify: `switchboard/src/switchboard/web/api.py` (`api_router` signature, session dependency, `GET /api/me`), `switchboard/src/switchboard/web/pages.py` (`pages_router` signature, session dependency, out of the OpenAPI schema), `switchboard/src/switchboard/app.py` (server-mode refusal, `Auth` wiring, `auth_router`, `oidc_provider`/`oidc_http`, `app.state.auth`)
- Test: `switchboard/tests/test_oidc.py` (new), `switchboard/tests/test_signin.py` (new), `switchboard/tests/test_serve.py`

**Interfaces:**
- Consumes: `AuthConfig`, `Settings.redirect_uri`, `google_secret` in `build` (Task 1); `Core.create_session/get_session/delete_session`, `Core.record_event`, `Core.clock` (Task 2); `require_login(settings)`, `require_same_origin` (web/auth.py).
- Produces (web/oidc.py): `OidcProvider(issuers: tuple[str, ...], authorization_endpoint: str, token_endpoint: str, jwks_uri: str)`; `GOOGLE: OidcProvider`; `class LoginError(Exception)` (message safe to show); `Identity(subject: str, email: str, email_verified: bool)`; `code_challenge(verifier: str) -> str`; `OidcClient(provider, *, client_id, client_secret, redirect_uri, http: httpx.AsyncClient, monotonic=time.monotonic)` with `authorization_url(*, state, nonce, verifier) -> str`, `async exchange(code, verifier) -> str` (ID token), `async verify(id_token, *, nonce) -> Identity` (RS256 only, issuer, audience, exp/iat/sub required, 60 s leeway; JWKS cached 1 h, unknown `kid` refetched at most once a minute).
- Produces (web/signin.py): `SESSION_COOKIE = "sb_session"`, `LOGIN_COOKIE = "sb_login"`, `LOGIN_PATH = "/auth/callback"`, `DEFAULT_NEXT = "/app/"`, `LOGIN_TTL_SECONDS = 600.0`, `MAX_PENDING_LOGINS = 20`; `hash_token(token: str) -> str` (SHA-256 hex); `safe_next(value: str | None) -> str`; `Auth(core, config: AuthConfig, oidc: OidcClient, *, monotonic=time.monotonic)` with `begin(next_path) -> tuple[str, str]` (authorization URL, state), `forget(state)`, `async complete(state, code) -> tuple[str, str]` (session token, next path), `email_for(token: str | None) -> str | None`, `end(token: str | None) -> None`; `require_session(auth: Auth | None, *, redirect: bool = False) -> Callable[[Request], Awaitable[str | None]]` (async; 401, or 303 to `/auth/login?next=…`); `auth_router(auth: Auth | None, settings: Settings) -> APIRouter` (`GET /auth/login`, `GET /auth/callback`, `POST /auth/logout`).
- Produces (web/models.py): `MeOut(email: str | None, auth_enabled: bool)`.
- Produces (signatures): `api_router(manager, *, chat=None, auth: Auth | None = None)`; `pages_router(manager, *, auth: Auth | None = None)`; `build(..., oidc_provider: OidcProvider = GOOGLE, oidc_http: httpx.AsyncClient | None = None)`; `app.state.auth: Auth | None`. `build` raises `RuntimeError("bind_socket is set (server mode) but auth is not configured …")` before the database exists.
- Produces (tests/oidc_fakes.py, reused by Task 15): `CLIENT_ID = "cid.apps.googleusercontent.com"`, `CLIENT_SECRET = "test-client-secret"`, `new_key()`, `FakeIdP(issuer="https://idp.test", *, email="me@example.com", email_verified=True)` with `.app` (FastAPI: `/authorize`, `/token`, `/jwks`), `.provider()`, `.http()`, `.jwks()`, `.id_token(nonce, **claims)`, `.approve(authorization_url) -> str` (the callback path and query), `.claims`, `.sign_with`, `.jwks_requests`, `.codes`.

- [ ] **Step 1: Write down the failure modes**

They are the docstrings of `tests/test_oidc.py` (six: wrong aud/iss/exp/key accepted; algorithm confusion; a token from another sign-in; JWKS fetched every time or hammered by unknown kids, rotation missed; codes or provider bodies in errors and logs; `email_verified` ignored) and `tests/test_signin.py` (nine: one lock instead of two; cookie flags and clear-text tokens; open redirects; login CSRF, replayed or cancelled callbacks; session fixation; unlisted or unverified emails; cross-site logout; expired sessions; a sync session dependency and unbounded pending sign-ins).

- [ ] **Step 2: Write the fake identity provider and the failing tests**

The fake provider issues real RS256 ID tokens and serves the JWKS, so the production verification runs unchanged; the daemon reaches it in process through `httpx.ASGITransport`.

`switchboard/tests/oidc_fakes.py` (new file):

```python
"""A fake OpenID provider that behaves like Google's endpoints.

It issues real RS256 ID tokens signed with a test key and serves the matching
JWKS, so the production verification code runs unchanged. Used by the sign-in
tests (through httpx.ASGITransport) and by the M2b browser end-to-end server
(mounted under /_idp so the browser can follow the authorization redirect).
"""

import base64
import hashlib
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import RedirectResponse
from jwt.algorithms import RSAAlgorithm

from switchboard.web.oidc import OidcProvider

CLIENT_ID = "cid.apps.googleusercontent.com"
CLIENT_SECRET = "test-client-secret"


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeIdP:
    def __init__(
        self,
        issuer: str = "https://idp.test",
        *,
        email: str = "me@example.com",
        email_verified: bool = True,
    ) -> None:
        self.issuer = issuer
        self.email = email
        self.email_verified = email_verified
        self.key = new_key()
        self.kid = "test-key-1"
        self.codes: dict[str, dict[str, str]] = {}
        self.token_requests: list[dict[str, str]] = []
        self.jwks_requests = 0
        # Overrides merged into the next ID token's claims (negative tests).
        self.claims: dict[str, Any] = {}
        self.sign_with: rsa.RSAPrivateKey | None = None
        self.app = self._build_app()

    def provider(self) -> OidcProvider:
        return OidcProvider(
            issuers=(self.issuer,),
            authorization_endpoint=f"{self.issuer}/authorize",
            token_endpoint=f"{self.issuer}/token",
            jwks_uri=f"{self.issuer}/jwks",
        )

    def http(self) -> httpx.AsyncClient:
        """The daemon's client for the token and JWKS endpoints."""
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app))

    def jwks(self) -> dict[str, Any]:
        jwk = RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        jwk.update(kid=self.kid, alg="RS256", use="sig")
        return {"keys": [jwk]}

    def id_token(self, nonce: str, **claims: Any) -> str:
        now = int(time.time())
        payload = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "sub": "1234567890",
            "email": self.email,
            "email_verified": self.email_verified,
            "iat": now,
            "exp": now + 3600,
            "nonce": nonce,
            **self.claims,
            **claims,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        key = self.sign_with or self.key
        return jwt.encode(payload, key, algorithm="RS256", headers={"kid": self.kid})

    def approve(self, authorization_url: str) -> str:
        """What Google does when the user picks their account: the callback
        URL (path and query) the browser is sent to."""
        raw = parse_qs(urlsplit(authorization_url).query)
        query = {k: v[0] for k, v in raw.items()}
        location = self._authorize(query)
        parts = urlsplit(location)
        return f"{parts.path}?{parts.query}"

    def _authorize(self, query: dict[str, str]) -> str:
        if query.get("client_id") != CLIENT_ID or query.get("response_type") != "code":
            raise HTTPException(400, "bad authorization request")
        if query.get("code_challenge_method") != "S256":
            raise HTTPException(400, "PKCE S256 required")
        code = secrets.token_urlsafe(16)
        self.codes[code] = {
            "nonce": query["nonce"],
            "challenge": query["code_challenge"],
            "redirect_uri": query["redirect_uri"],
        }
        params = urlencode({"code": code, "state": query["state"]})
        return f"{query['redirect_uri']}?{params}"

    def _build_app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/authorize")
        async def authorize(
            client_id: str = "", response_type: str = "", redirect_uri: str = "",
            state: str = "", nonce: str = "", code_challenge: str = "",
            code_challenge_method: str = "", scope: str = "", prompt: str = "",
        ) -> RedirectResponse:  # fmt: skip
            location = self._authorize(
                {
                    "client_id": client_id, "response_type": response_type,
                    "redirect_uri": redirect_uri, "state": state, "nonce": nonce,
                    "code_challenge": code_challenge,
                    "code_challenge_method": code_challenge_method,
                }
            )  # fmt: skip
            return RedirectResponse(location, status_code=303)

        @app.post("/token")
        async def token(
            grant_type: str = Form(""), code: str = Form(""),
            client_id: str = Form(""), client_secret: str = Form(""),
            redirect_uri: str = Form(""), code_verifier: str = Form(""),
        ) -> dict[str, Any]:  # fmt: skip
            self.token_requests.append({"code": code, "client_id": client_id})
            grant = self.codes.pop(code, None)  # single use
            digest = hashlib.sha256(code_verifier.encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if (
                grant is None
                or grant_type != "authorization_code"
                or client_id != CLIENT_ID
                or client_secret != CLIENT_SECRET
                or redirect_uri != grant["redirect_uri"]
                or challenge != grant["challenge"]
            ):
                raise HTTPException(400, "invalid_grant")
            return {
                "access_token": "fake-access-token",
                "token_type": "Bearer",
                "expires_in": 3600,
                "id_token": self.id_token(grant["nonce"]),
            }

        @app.get("/jwks")
        async def jwks() -> dict[str, Any]:
            self.jwks_requests += 1
            return self.jwks()

        return app
```

`switchboard/tests/test_oidc.py` (new file):

```python
"""ID token verification against a fake provider issuing real RS256 tokens.

Failure modes pinned here (each one would let a stranger in or lock me out):
1. A token for another client (aud), from another issuer, expired, or signed
   by a key that is not the provider's is accepted.
2. Algorithm confusion: an HS256 token "signed" with a public value, or an
   unsigned (alg none) token, is accepted.
3. A token minted for another sign-in (nonce mismatch, or no nonce) is
   replayed into this one.
4. Every sign-in downloads the provider's keys (slow, rate-limited), or an
   unknown kid makes us refetch on every request (a garbage-token flood
   hammers Google), or a key rotation is never picked up.
5. The token endpoint's error body or the authorization code ends up in the
   error shown to the user or in logs.
6. email_verified is ignored or misread ("true" string vs boolean).
"""

import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest

from switchboard.web.oidc import (
    JWKS_MIN_REFRESH_SECONDS,
    LoginError,
    OidcClient,
    code_challenge,
)
from tests.oidc_fakes import CLIENT_ID, CLIENT_SECRET, FakeIdP, new_key


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def idp() -> FakeIdP:
    return FakeIdP()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(idp, clock) -> OidcClient:
    return OidcClient(
        idp.provider(),
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        redirect_uri="https://box.ts.net/auth/callback",
        http=idp.http(),
        monotonic=clock,
    )


def test_authorization_url_uses_pkce_s256_state_and_nonce(client) -> None:
    url = client.authorization_url(state="st", nonce="nn", verifier="v" * 64)
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://idp.test/authorize"
    assert query == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": "https://box.ts.net/auth/callback",
        "scope": "openid email",
        "state": "st",
        "nonce": "nn",
        "code_challenge": code_challenge("v" * 64),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    digest = hashlib.sha256(b"v" * 64).digest()
    assert query["code_challenge"] == (
        base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    )
    assert len(query["code_challenge"]) == 43 and "=" not in query["code_challenge"]


async def test_a_valid_token_yields_the_identity(client, idp) -> None:
    identity = await client.verify(idp.id_token("n1"), nonce="n1")
    assert (identity.email, identity.email_verified) == ("me@example.com", True)
    idp.email = "Me@Example.COM"
    token = idp.id_token("n2", email_verified="true")
    identity = await client.verify(token, nonce="n2")
    assert (identity.email, identity.email_verified) == ("me@example.com", True)
    unverified = await client.verify(
        idp.id_token("n3", email_verified=False), nonce="n3"
    )
    assert unverified.email_verified is False


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "someone-else.apps.googleusercontent.com"},
        {"iss": "https://evil.test"},
        {"exp": 1_000_000_000},  # long expired, beyond any leeway
        {"nonce": "another-sign-in"},
        {"nonce": None},
        {"email": None},
        {"sub": None},
    ],
)
async def test_tokens_with_wrong_claims_are_refused(client, idp, claims) -> None:
    idp.claims = claims
    with pytest.raises(LoginError):
        await client.verify(idp.id_token("n1"), nonce="n1")


async def test_tokens_not_signed_by_the_provider_are_refused(client, idp) -> None:
    idp.sign_with = new_key()
    with pytest.raises(LoginError, match="not valid"):
        await client.verify(idp.id_token("n1"), nonce="n1")
    idp.sign_with = None
    claims = {"iss": idp.issuer, "aud": CLIENT_ID, "sub": "1", "nonce": "n1",
              "email": "me@example.com", "iat": 1, "exp": 9_999_999_999}  # fmt: skip
    hs256 = jwt.encode(claims, "x" * 32, algorithm="HS256", headers={"kid": idp.kid})
    unsigned = jwt.encode(claims, None, algorithm="none", headers={"kid": idp.kid})
    for token in (hs256, unsigned, "not-a-jwt"):
        with pytest.raises(LoginError):
            await client.verify(token, nonce="n1")


async def test_signing_keys_are_cached_and_refetched_with_a_floor(
    client, idp, clock
) -> None:
    await client.verify(idp.id_token("a"), nonce="a")
    await client.verify(idp.id_token("b"), nonce="b")
    assert idp.jwks_requests == 1
    # Rotation: a token with a new kid. Refetched at most once per minute.
    old_key, idp.key, idp.kid = idp.key, new_key(), "test-key-2"
    with pytest.raises(LoginError, match="unknown key"):
        await client.verify(idp.id_token("c"), nonce="c")
    clock.t += 1
    with pytest.raises(LoginError, match="unknown key"):
        await client.verify(idp.id_token("c"), nonce="c")
    assert idp.jwks_requests == 1  # too soon: no refetch
    clock.t += JWKS_MIN_REFRESH_SECONDS
    assert (await client.verify(idp.id_token("d"), nonce="d")).email
    assert idp.jwks_requests == 2
    assert old_key is not idp.key


async def test_token_endpoint_errors_reveal_nothing(client, idp, caplog) -> None:
    with pytest.raises(LoginError) as refused:
        await client.exchange("secret-code-123", "verifier")
    assert "secret-code-123" not in str(refused.value)
    assert "secret-code-123" not in caplog.text
    assert CLIENT_SECRET not in caplog.text

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    client.http = httpx.AsyncClient(transport=httpx.MockTransport(unreachable))
    with pytest.raises(LoginError, match="could not be reached"):
        await client.exchange("code", "verifier")
```

`switchboard/tests/test_signin.py` (new file):

```python
"""Google sign-in through the real app, with a fake identity provider.

Failure modes pinned here:
1. The API or the M1 pages answer with only the Tailscale header when sign-in
   is configured (one lock instead of two), or /auth/* answers without it.
2. Cookie flags: the session cookie is readable by scripts, sent over plain
   HTTP or cross-site (missing HttpOnly, Secure, SameSite=Lax), or the token
   itself (not its hash) is stored in the database.
3. Open redirect: `next` sends the browser to another site after sign-in
   (`https://evil.test`, `//evil.test`, `/\\evil.test`) or loops into /auth/.
4. Login CSRF / mix-up: a callback whose state did not start in this browser,
   a replayed callback, or a cancelled sign-in creates a session.
5. Session fixation: a session cookie planted before sign-in survives it.
6. An email outside the allowlist, or an unverified one, gets a session.
7. Logout by a cross-site form, or a logout that leaves the session valid.
8. An expired session still works.
9. The session dependency is sync (FastAPI would run its SQLite read in a
   worker thread) or pending sign-ins grow without bound.
"""

import inspect
from datetime import timedelta
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import AuthConfig
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.oidc import LoginError
from switchboard.web.signin import (
    LOGIN_COOKIE,
    MAX_PENDING_LOGINS,
    SESSION_COOKIE,
    hash_token,
    require_session,
    safe_next,
)
from tests.oidc_fakes import CLIENT_ID, CLIENT_SECRET, FakeIdP

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def idp() -> FakeIdP:
    return FakeIdP()


@pytest.fixture
def signed(config, idp):
    config.settings.web_base_url = "https://box.ts.net"
    config.settings.auth = AuthConfig(
        google_client_id=CLIENT_ID, allowed_emails=["Me@Example.com"]
    )
    app, manager = build(
        config, runtimes={"claude": FakeRuntime()},
        environ={"SWITCHBOARD_GOOGLE_CLIENT_SECRET": CLIENT_SECRET},
        oidc_provider=idp.provider(), oidc_http=idp.http(),
    )  # fmt: skip
    with TestClient(app, base_url="https://box.ts.net") as client:
        yield client, manager.core
    manager.core.conn.close()


def set_cookies(response) -> dict[str, SimpleCookie]:
    found = {}
    for header in response.headers.get_list("set-cookie"):
        cookie = SimpleCookie()
        cookie.load(header)
        for name, morsel in cookie.items():
            found[name] = morsel
    return found


def sign_in(client, idp, next_path="/app/runs/r_1"):
    start = client.get(
        "/auth/login", params={"next": next_path}, headers=H, follow_redirects=False
    )
    assert start.status_code == 303
    callback = idp.approve(start.headers["location"])
    return start, client.get(callback, headers=H, follow_redirects=False)


def test_sign_in_sets_a_hashed_http_only_secure_session(signed, idp) -> None:
    client, core = signed
    assert client.get("/api/inbox", headers=H).status_code == 401
    start, done = sign_in(client, idp)
    assert start.headers["location"].startswith("https://idp.test/authorize?")
    login = set_cookies(start)[LOGIN_COOKIE]
    assert login["path"] == "/auth/callback" and login["httponly"] and login["secure"]
    assert login["samesite"] == "lax"
    assert done.status_code == 303 and done.headers["location"] == "/app/runs/r_1"
    session = set_cookies(done)[SESSION_COOKIE]
    assert session["httponly"] and session["secure"] and session["path"] == "/"
    assert session["samesite"] == "lax"
    assert int(session["max-age"]) == 30 * 86400
    token = session.value
    assert len(token) >= 43  # 32 random bytes, base64url
    rows = core.conn.execute("SELECT token_hash, email FROM sessions").fetchall()
    assert [tuple(r) for r in rows] == [(hash_token(token), "me@example.com")]
    me = client.get("/api/me", headers=H)
    assert me.json() == {"email": "me@example.com", "auth_enabled": True}
    assert client.get("/api/inbox", headers=H).status_code == 200
    assert client.get("/api/inbox").status_code == 403  # still two locks


def test_pages_and_auth_routes_need_their_locks(signed) -> None:
    client, _ = signed
    page = client.get("/q/q_1?x=1", headers=H, follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/auth/login?next=%2Fq%2Fq_1%3Fx%3D1"
    assert client.get("/auth/login", follow_redirects=False).status_code == 403
    assert client.get("/auth/callback?state=a&code=b").status_code == 403


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/app/questions/q_1?focus=1", "/app/questions/q_1?focus=1"),
        ("/run/r_1", "/run/r_1"),
        ("https://evil.test/", "/app/"),
        ("//evil.test/x", "/app/"),
        ("/\\evil.test", "/app/"),
        ("/\t/evil.test", "/app/"),
        ("/auth/logout", "/app/"),
        ("javascript:alert(1)", "/app/"),
        ("", "/app/"),
        (None, "/app/"),
    ],
)
def test_next_is_always_a_local_path(target, expected) -> None:
    assert safe_next(target) == expected


def test_open_redirect_through_the_flow_lands_on_the_app(signed, idp) -> None:
    client, _ = signed
    _, done = sign_in(client, idp, next_path="https://evil.test/")
    assert done.headers["location"] == "/app/"


def test_callbacks_that_did_not_start_here_are_refused(signed, idp) -> None:
    client, core = signed
    start = client.get("/auth/login", headers=H, follow_redirects=False)
    callback = idp.approve(start.headers["location"])
    client.cookies.clear()  # another browser: no sb_login cookie
    foreign = client.get(callback, headers=H, follow_redirects=False)
    assert foreign.status_code == 400
    _, done = sign_in(client, idp)
    assert done.status_code == 303
    replayed = client.get(str(done.request.url), headers=H, follow_redirects=False)
    assert replayed.status_code in (400, 403)  # the same callback twice
    cancelled = client.get(
        "/auth/callback?error=access_denied&state=x", headers=H,
        follow_redirects=False,
    )  # fmt: skip
    assert cancelled.status_code == 400
    assert core.conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"] == 1


def test_planted_session_cookie_does_not_survive_sign_in(signed, idp) -> None:
    client, core = signed
    expires = core.clock() + timedelta(days=1)
    core.create_session(hash_token("planted"), "me@example.com", expires)
    client.cookies.set(SESSION_COOKIE, "planted", domain="box.ts.net")
    _, done = sign_in(client, idp)
    assert set_cookies(done)[SESSION_COOKIE].value != "planted"
    assert core.get_session(hash_token("planted")) is None


@pytest.mark.parametrize(
    ("email", "verified"),
    [("stranger@example.com", True), ("me@example.com", False)],
)
def test_only_allowed_verified_emails_get_a_session(
    signed, idp, email, verified
) -> None:
    client, core = signed
    idp.email, idp.email_verified = email, verified
    _, done = sign_in(client, idp)
    assert done.status_code == 403
    assert "not allowed" in done.text
    assert SESSION_COOKIE not in set_cookies(done)
    assert core.conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"] == 0
    [event] = [e for e in core.events_after(0) if e.kind == "auth.rejected"]
    assert event.subject_id == email


def test_logout_needs_same_origin_and_ends_the_session(signed, idp) -> None:
    client, core = signed
    sign_in(client, idp)
    cross = client.post("/auth/logout", headers={**H, "Sec-Fetch-Site": "cross-site"})
    assert cross.status_code == 403
    assert client.get("/api/inbox", headers=H).status_code == 200
    out = client.post("/auth/logout", headers=H)
    assert out.status_code == 200
    assert core.conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"] == 0
    client.cookies.set(SESSION_COOKIE, "stale", domain="box.ts.net")
    assert client.get("/api/inbox", headers=H).status_code == 401


def test_expired_sessions_are_refused(signed) -> None:
    client, core = signed
    expired = core.clock() - timedelta(seconds=1)
    core.create_session(hash_token("old"), "me@example.com", expired)
    client.cookies.set(SESSION_COOKIE, "old", domain="box.ts.net")
    assert client.get("/api/inbox", headers=H).status_code == 401


def test_without_auth_config_the_tailscale_header_is_enough(config) -> None:
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    with TestClient(app) as client:
        assert client.get("/api/me", headers=H).json() == {
            "email": None, "auth_enabled": False
        }  # fmt: skip
        assert client.get("/auth/login", headers=H).status_code == 404
    manager.core.conn.close()


async def test_session_dependency_is_async_and_pending_logins_are_bounded(
    signed, idp
) -> None:
    client, _ = signed
    auth = client.app.state.auth
    assert inspect.iscoroutinefunction(require_session(auth))
    for _ in range(MAX_PENDING_LOGINS + 5):
        url, state = auth.begin("/app/")
        query = parse_qs(urlsplit(url).query)
        assert query["state"] == [state]
    assert len(auth._pending) == MAX_PENDING_LOGINS
    with pytest.raises(LoginError, match="expired"):
        await auth.complete("never-issued", "code")
```

Server mode now needs `auth`, and with `auth` the API needs a session: `test_serve.py` pins the refusal and signs its socket client in.

`switchboard/tests/test_serve.py`:

```diff
--- a/tests/test_serve.py
+++ b/tests/test_serve.py
@@ -19,6 +19,7 @@ import stat
 import tempfile
 import threading
 import time
+from datetime import timedelta
 from pathlib import Path
 
 import httpx
@@ -29,9 +30,11 @@ import yaml
 from switchboard import app as app_module
 from switchboard.app import build
 from switchboard.cli import main
+from switchboard.config import AuthConfig
 from switchboard.runtimes.fake import FakeRuntime
 from switchboard.web import serve as serve_module
 from switchboard.web.serve import bind_unix_socket, serve
+from switchboard.web.signin import SESSION_COOKIE, hash_token
 
 H = {"Tailscale-User-Login": "me@example.com"}
 
@@ -157,9 +160,25 @@ def test_serve_keeps_http_loggers_quiet(config, fake_server) -> None:
         assert logging.getLogger(name).level == logging.WARNING
 
 
+def test_server_mode_requires_google_sign_in(config, sock_dir) -> None:
+    config.settings.bind_socket = sock_dir / "sb.sock"
+    with pytest.raises(RuntimeError, match="auth is not configured"):
+        build(config, runtimes={"claude": FakeRuntime()}, environ={})
+    assert not config.settings.db_path.exists()
+
+
 def test_app_answers_over_the_socket(config, sock_dir) -> None:
     config.settings.bind_socket = sock_dir / "sb.sock"
-    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
+    config.settings.auth = AuthConfig(
+        google_client_id="cid", allowed_emails=["me@example.com"]
+    )
+    app, manager = build(
+        config, runtimes={"claude": FakeRuntime()},
+        environ={"SWITCHBOARD_GOOGLE_CLIENT_SECRET": "s"},
+    )  # fmt: skip
+    expires = manager.core.clock() + timedelta(days=1)
+    manager.core.create_session(hash_token("tok"), "me@example.com", expires)
+    signed_in = {**H, "Cookie": f"{SESSION_COOKIE}=tok"}
     sock = bind_unix_socket(config.settings.bind_socket)
     server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
     thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
@@ -170,7 +189,8 @@ def test_app_answers_over_the_socket(config, sock_dir) -> None:
             time.sleep(0.02)
         transport = httpx.HTTPTransport(uds=str(config.settings.bind_socket))
         with httpx.Client(transport=transport, base_url="http://sb") as client:
-            assert client.get("/api/inbox", headers=H).status_code == 200
+            assert client.get("/api/inbox", headers=signed_in).status_code == 200
+            assert client.get("/api/inbox", headers=H).status_code == 401
             assert client.get("/api/inbox").status_code == 403
     finally:
         server.should_exit = True
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_oidc.py tests/test_signin.py tests/test_serve.py`
Expected: `Interrupted: 3 errors during collection` — `ModuleNotFoundError: No module named 'switchboard.web.oidc'` (test_oidc.py, test_signin.py via oidc_fakes) and `No module named 'switchboard.web.signin'` (test_serve.py).

- [ ] **Step 4: Implement the OIDC client**

`switchboard/src/switchboard/web/oidc.py` (new file):

```python
"""OpenID Connect sign-in with Google: authorization code flow with PKCE.

The identity provider is an injectable boundary (`OidcProvider` + the httpx
client), so tests and the end-to-end run use a fake provider that issues real
RS256-signed ID tokens; the verification below is the production code path.
Signature, issuer, audience, expiry and algorithm checks are PyJWT's
(`jwt.decode`); nothing here parses or verifies a JWT by hand.
"""

import base64
import hashlib
import hmac
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

log = logging.getLogger(__name__)

SCOPES = "openid email"
ALGORITHMS = ["RS256"]  # Google signs ID tokens with RS256 only
LEEWAY_SECONDS = 60
JWKS_TTL_SECONDS = 3600.0
# An unknown kid refetches the key set at most this often (key rotation
# without letting garbage tokens hammer the provider).
JWKS_MIN_REFRESH_SECONDS = 60.0
HTTP_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class OidcProvider:
    issuers: tuple[str, ...]
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str


GOOGLE = OidcProvider(
    # Google documents both forms of its issuer.
    issuers=("https://accounts.google.com", "accounts.google.com"),
    authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
    token_endpoint="https://oauth2.googleapis.com/token",
    jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
)


class LoginError(Exception):
    """Sign-in failed. The message is shown to the user: it never contains a
    token, a code or provider response bodies."""


@dataclass(frozen=True)
class Identity:
    subject: str
    email: str
    email_verified: bool


def code_challenge(verifier: str) -> str:
    """PKCE S256: base64url(sha256(verifier)) without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class OidcClient:
    def __init__(
        self,
        provider: OidcProvider,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        http: httpx.AsyncClient,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.provider = provider
        self.client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.http = http
        self._monotonic = monotonic
        self._keys: jwt.PyJWKSet | None = None
        self._fetched_at = float("-inf")

    def authorization_url(self, *, state: str, nonce: str, verifier: str) -> str:
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": SCOPES,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge(verifier),
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        return f"{self.provider.authorization_endpoint}?{urlencode(params)}"

    async def exchange(self, code: str, verifier: str) -> str:
        """Trade the authorization code for an ID token (never logged)."""
        try:
            response = await self.http.post(
                self.provider.token_endpoint,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": self.client_id,
                    "client_secret": self._client_secret,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": verifier,
                },
                headers={"Accept": "application/json"},
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            log.warning("token endpoint unreachable: %r", exc)
            raise LoginError("Google could not be reached. Try again.") from exc
        if response.status_code != 200:
            log.warning("token endpoint answered HTTP %s", response.status_code)
            raise LoginError("Google refused the sign-in. Sign in again.")
        try:
            id_token = response.json().get("id_token")
        except ValueError:
            id_token = None
        if not isinstance(id_token, str) or not id_token:
            raise LoginError("Google returned no ID token. Sign in again.")
        return id_token

    async def verify(self, id_token: str, *, nonce: str) -> Identity:
        try:
            kid = jwt.get_unverified_header(id_token).get("kid")
        except jwt.PyJWTError as exc:
            raise LoginError("The ID token is malformed.") from exc
        key = await self._key(kid if isinstance(kid, str) else "")
        try:
            claims: dict[str, Any] = jwt.decode(
                id_token,
                key=key,
                algorithms=ALGORITHMS,
                audience=self.client_id,
                issuer=list(self.provider.issuers),
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                leeway=LEEWAY_SECONDS,
            )
        except jwt.PyJWTError as exc:
            log.warning("ID token rejected: %s", type(exc).__name__)
            raise LoginError("The ID token is not valid. Sign in again.") from exc
        token_nonce = claims.get("nonce")
        if not isinstance(token_nonce, str) or not hmac.compare_digest(
            token_nonce.encode(), nonce.encode()
        ):
            raise LoginError("The ID token does not belong to this sign-in.")
        email = claims.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise LoginError("Google did not share an email address.")
        verified = claims.get("email_verified") in (True, "true")
        return Identity(str(claims["sub"]), email.strip().lower(), verified)

    async def _key(self, kid: str) -> jwt.PyJWK:
        now = self._monotonic()
        stale = now - self._fetched_at >= JWKS_TTL_SECONDS
        known = self._keys is not None and _has(self._keys, kid)
        may_refresh = now - self._fetched_at >= JWKS_MIN_REFRESH_SECONDS
        if stale or (not known and may_refresh):
            await self._fetch_keys()
        if self._keys is None or not _has(self._keys, kid):
            raise LoginError("The ID token was signed with an unknown key.")
        return self._keys[kid]

    async def _fetch_keys(self) -> None:
        try:
            response = await self.http.get(
                self.provider.jwks_uri, timeout=HTTP_TIMEOUT_SECONDS
            )
            response.raise_for_status()
            keys = jwt.PyJWKSet.from_dict(response.json())
        except (httpx.HTTPError, ValueError, jwt.PyJWTError) as exc:
            log.warning("could not fetch the provider's signing keys: %r", exc)
            if self._keys is None:
                raise LoginError("Google's signing keys could not be read.") from exc
            return  # keep the old set; it may still verify this token
        self._keys = keys
        self._fetched_at = self._monotonic()


def _has(keys: jwt.PyJWKSet, kid: str) -> bool:
    try:
        keys[kid]
    except KeyError:
        return False
    return True
```

- [ ] **Step 5: Implement sessions and the /auth routes**

Notes: `require_session` is `async` (it reads SQLite; FastAPI would run a sync dependency in a worker thread). `/auth/callback` has `response_model=None` because it returns either a page or a redirect. The `sb_login` cookie (`Path=/auth/callback`) binds the `state` to this browser: a callback whose state did not start here is refused before the code is spent.

`switchboard/src/switchboard/web/signin.py` (new file):

```python
"""Google sign-in sessions: the second lock after the Tailscale header.

A session is a random 32-byte cookie (`sb_session`, HttpOnly, Secure,
SameSite=Lax, Path=/); only its SHA-256 is stored, through Core. A new session
is created on every successful sign-in (never reused from the request, so a
planted cookie cannot be fixated) and the request's previous session, if any,
is deleted.
"""

import hashlib
import hmac
import html
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from switchboard.config import AuthConfig, Settings
from switchboard.core.service import Core
from switchboard.web.auth import require_login, require_same_origin
from switchboard.web.oidc import LoginError, OidcClient

log = logging.getLogger(__name__)

SESSION_COOKIE = "sb_session"
LOGIN_COOKIE = "sb_login"
LOGIN_PATH = "/auth/callback"
DEFAULT_NEXT = "/app/"
LOGIN_TTL_SECONDS = 600.0
MAX_PENDING_LOGINS = 20
NOT_ALLOWED = "This Google account is not allowed to use Switchboard."


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def safe_next(value: str | None) -> str:
    """A same-origin path to return to after sign-in; anything else -> /app/.

    Rejects absolute and scheme-relative URLs (`https://x`, `//x`, `/\\x`),
    control characters, and /auth/ paths (a sign-in loop).
    """
    if not value or not value.startswith("/") or value.startswith("//"):
        return DEFAULT_NEXT
    if "\\" in value or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return DEFAULT_NEXT
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or parts.path.startswith("/auth/"):
        return DEFAULT_NEXT
    return value


@dataclass(frozen=True)
class PendingLogin:
    nonce: str
    verifier: str
    next_path: str
    started: float


class Auth:
    """Sign-in flow state (in memory: a restart only cancels sign-ins in
    progress) and session lookups (in the database, through Core)."""

    def __init__(
        self,
        core: Core,
        config: AuthConfig,
        oidc: OidcClient,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.core = core
        self.config = config
        self.oidc = oidc
        self._monotonic = monotonic
        self._pending: OrderedDict[str, PendingLogin] = OrderedDict()

    def begin(self, next_path: str | None) -> tuple[str, str]:
        """(authorization URL, state) for a new sign-in."""
        now = self._monotonic()
        for state, login in list(self._pending.items()):
            if now - login.started > LOGIN_TTL_SECONDS:
                del self._pending[state]
        while len(self._pending) >= MAX_PENDING_LOGINS:
            self._pending.popitem(last=False)
        state = secrets.token_urlsafe(32)
        login = PendingLogin(
            nonce=secrets.token_urlsafe(32),
            verifier=secrets.token_urlsafe(64),
            next_path=safe_next(next_path),
            started=now,
        )
        self._pending[state] = login
        url = self.oidc.authorization_url(
            state=state, nonce=login.nonce, verifier=login.verifier
        )
        return url, state

    def forget(self, state: str) -> None:
        self._pending.pop(state, None)

    async def complete(self, state: str, code: str) -> tuple[str, str]:
        """(session token, next path) once Google vouches for an allowed email."""
        login = self._pending.pop(state, None)  # single use
        if login is None or self._monotonic() - login.started > LOGIN_TTL_SECONDS:
            raise LoginError("This sign-in expired or was already used. Sign in again.")
        id_token = await self.oidc.exchange(code, login.verifier)
        identity = await self.oidc.verify(id_token, nonce=login.nonce)
        if not identity.email_verified:
            self._reject(identity.email, "email not verified")
        if not self.config.allows(identity.email):
            self._reject(identity.email, "not in allowed_emails")
        token = secrets.token_urlsafe(32)
        expires = self.core.clock() + timedelta(days=self.config.session_days)
        self.core.create_session(hash_token(token), identity.email, expires)
        return token, login.next_path

    def _reject(self, email: str, reason: str) -> None:
        log.warning("sign-in refused for %s: %s", email, reason)
        self.core.record_event("auth", email, "auth.rejected", reason=reason)
        raise LoginError(NOT_ALLOWED)

    def email_for(self, token: str | None) -> str | None:
        if not token:
            return None
        session = self.core.get_session(hash_token(token))
        return session.email if session else None

    def end(self, token: str | None) -> None:
        if token:
            self.core.delete_session(hash_token(token))


def require_session(
    auth: Auth | None, *, redirect: bool = False
) -> Callable[[Request], Awaitable[str | None]]:
    """The signed-in email (None when sign-in is not configured).

    Async on purpose: FastAPI runs sync dependencies in a thread pool, and this
    one reads SQLite. API requests without a session get 401; pages
    (`redirect=True`) are sent to sign in and come back afterwards.
    """

    async def dependency(request: Request) -> str | None:
        if auth is None:
            return None
        email = auth.email_for(request.cookies.get(SESSION_COOKIE))
        if email is not None:
            return email
        if redirect:
            target = request.url.path
            if request.url.query:
                target += f"?{request.url.query}"
            location = "/auth/login?" + urlencode({"next": target})
            raise HTTPException(303, "sign in required", {"Location": location})
        raise HTTPException(401, "sign in required")

    return dependency


def _page(status: int, message: str) -> HTMLResponse:
    body = (
        "<!doctype html><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        "<title>Switchboard sign-in</title>"
        f"<p>{html.escape(message)}</p>"
        '<p><a href="/auth/login">Sign in again</a></p>'
    )
    return HTMLResponse(body, status_code=status)


def auth_router(auth: Auth | None, settings: Settings) -> APIRouter:
    """/auth/*: behind the Tailscale header only (there is no session yet)."""
    router = APIRouter(
        prefix="/auth",
        dependencies=[Depends(require_login(settings)), Depends(require_same_origin)],
    )
    max_age = (settings.auth.session_days if settings.auth else 0) * 86400

    def enabled() -> Auth:
        if auth is None:
            raise HTTPException(404, "sign-in is not configured")
        return auth

    @router.get("/login", include_in_schema=False)
    async def login(next: str | None = None) -> RedirectResponse:
        url, state = enabled().begin(next)
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(
            LOGIN_COOKIE, state, max_age=int(LOGIN_TTL_SECONDS), path=LOGIN_PATH,
            secure=True, httponly=True, samesite="lax",
        )  # fmt: skip
        return response

    @router.get("/callback", include_in_schema=False, response_model=None)
    async def callback(
        request: Request, state: str = "", code: str = "", error: str = ""
    ) -> HTMLResponse | RedirectResponse:
        flow = enabled()
        started_here = request.cookies.get(LOGIN_COOKIE, "")
        if error:
            flow.forget(state)
            return _page(400, "Google sign-in was cancelled or failed.")
        if not (state and code and started_here) or not hmac.compare_digest(
            started_here.encode(), state.encode()
        ):
            return _page(400, "This sign-in did not start in this browser.")
        try:
            token, next_path = await flow.complete(state, code)
        except LoginError as exc:
            return _page(403, str(exc))
        flow.end(request.cookies.get(SESSION_COOKIE))  # no session fixation
        response = RedirectResponse(next_path, status_code=303)
        response.set_cookie(
            SESSION_COOKIE, token, max_age=max_age, path="/",
            secure=True, httponly=True, samesite="lax",
        )  # fmt: skip
        response.delete_cookie(
            LOGIN_COOKIE, path=LOGIN_PATH, secure=True, httponly=True
        )
        return response

    @router.post("/logout")
    async def logout(request: Request) -> JSONResponse:
        if auth is not None:
            auth.end(request.cookies.get(SESSION_COOKIE))
        response = JSONResponse({"status": "signed out"})
        response.delete_cookie(
            SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax"
        )
        return response

    return router
```

`switchboard/src/switchboard/web/models.py` (new file):

```python
"""Typed API responses: the OpenAPI schema the dashboard's client is built from."""

from pydantic import BaseModel


class MeOut(BaseModel):
    email: str | None  # None when sign-in is not configured
    auth_enabled: bool
```

- [ ] **Step 6: Put both locks on the API and the pages; wire it in build()**

`switchboard/src/switchboard/web/api.py`:

```diff
--- a/src/switchboard/web/api.py
+++ b/src/switchboard/web/api.py
@@ -8,6 +8,8 @@ from pydantic import BaseModel
 from switchboard.core.runs import RunClosed, RunManager
 from switchboard.core.service import AlreadyAnswered, NotFound
 from switchboard.web.auth import require_login, require_same_origin
+from switchboard.web.models import MeOut
+from switchboard.web.signin import Auth, require_session
 
 
 class NewTask(BaseModel):
@@ -36,18 +38,28 @@ class ChatBody(BaseModel):
 
 
 def api_router(
-    manager: RunManager, *, chat: Callable[[str], Awaitable[None]] | None = None
+    manager: RunManager,
+    *,
+    chat: Callable[[str], Awaitable[None]] | None = None,
+    auth: Auth | None = None,
 ) -> APIRouter:
     """`chat` records a user_to_orch message and wakes the orchestrator; None
-    when the orchestrator is off."""
+    when the orchestrator is off. `auth`: Google sign-in sessions (None: the
+    Tailscale header alone, laptop mode)."""
     core = manager.core
+    session = require_session(auth)
     router = APIRouter(
         dependencies=[
             Depends(require_login(manager.config.settings)),
             Depends(require_same_origin),
+            Depends(session),
         ]
     )
 
+    @router.get("/me")
+    async def me(email: str | None = Depends(session)) -> MeOut:
+        return MeOut(email=email, auth_enabled=auth is not None)
+
     def found(fn: Callable[..., Any], *args: Any) -> Any:
         try:
             return fn(*args)
```

`switchboard/src/switchboard/web/pages.py`:

```diff
--- a/src/switchboard/web/pages.py
+++ b/src/switchboard/web/pages.py
@@ -10,19 +10,24 @@ from switchboard.core.runs import RunClosed, RunManager
 from switchboard.core.service import AlreadyAnswered, NotFound
 from switchboard.web.answers import form_to_answer
 from switchboard.web.auth import require_login, require_same_origin
+from switchboard.web.signin import Auth, require_session
 
 # Jinja2Templates autoescapes .html templates; agent text is untrusted, so
 # templates must never use |safe.
 TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
 
 
-def pages_router(manager: RunManager) -> APIRouter:
+def pages_router(manager: RunManager, *, auth: Auth | None = None) -> APIRouter:
+    """The M1 server-rendered pages (the phone fallback): both locks, like the
+    API; without a session they send the browser to sign in."""
     core = manager.core
     router = APIRouter(
+        include_in_schema=False,
         dependencies=[
             Depends(require_login(manager.config.settings)),
             Depends(require_same_origin),
-        ]
+            Depends(require_session(auth, redirect=True)),
+        ],
     )
 
     def found(fn: Callable[..., Any], *args: Any) -> Any:
```

`switchboard/src/switchboard/app.py`:

```diff
--- a/src/switchboard/app.py
+++ b/src/switchboard/app.py
@@ -5,6 +5,7 @@ import os
 from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
 from typing import Any
 
+import httpx
 from fastapi import FastAPI
 
 from switchboard.channels.telegram import TelegramChannel
@@ -28,7 +29,9 @@ from switchboard.orchestrator.tools import (
     build_server,
 )
 from switchboard.web.api import api_router
+from switchboard.web.oidc import GOOGLE, OidcClient, OidcProvider
 from switchboard.web.pages import pages_router
+from switchboard.web.signin import Auth, auth_router
 
 TICK_SECONDS = 10
 log = logging.getLogger(__name__)
@@ -74,7 +77,11 @@ def build(
     brain_factory: BrainFactory | None = None,
     environ: MutableMapping[str, str] | None = None,
     telegram_min_interval: float = 1.0,
+    oidc_provider: OidcProvider = GOOGLE,
+    oidc_http: httpx.AsyncClient | None = None,
 ) -> tuple[FastAPI, RunManager]:
+    """Wire the daemon. `oidc_provider`/`oidc_http` are the sign-in boundary
+    (Google and a fresh client by default; a fake identity provider in tests)."""
     settings = config.settings
     env = os.environ if environ is None else environ
     # Taken out of the environment before any runtime or orchestrator brain
@@ -84,7 +91,18 @@ def build(
     vapid_key = pop_secret(env, VAPID_PRIVATE_KEY_ENV)
     if settings.push is not None and vapid_key is None:
         raise RuntimeError(f"push is configured but {VAPID_PRIVATE_KEY_ENV} is empty")
-    if settings.auth is not None and google_secret is None:
+    if settings.auth is None:
+        if settings.bind_socket is not None:
+            raise RuntimeError(
+                "bind_socket is set (server mode) but auth is not configured: "
+                "the dashboard must not rely on the Tailscale header alone; "
+                "configure Google sign-in (see deploy/README.md)"
+            )
+        log.warning(
+            "auth is not configured: the dashboard and API rely on the "
+            "Tailscale header alone"
+        )
+    elif google_secret is None:
         raise RuntimeError(
             f"auth is configured but {GOOGLE_CLIENT_SECRET_ENV} is empty"
         )
@@ -106,6 +124,20 @@ def build(
     for runtime in runtimes.values():
         runtime.callbacks = manager
 
+    auth: Auth | None = None
+    own_http: httpx.AsyncClient | None = None
+    if settings.auth is not None and google_secret is not None:
+        if oidc_http is None:
+            oidc_http = own_http = httpx.AsyncClient()
+        oidc = OidcClient(
+            oidc_provider,
+            client_id=settings.auth.google_client_id,
+            client_secret=google_secret,
+            redirect_uri=settings.redirect_uri,
+            http=oidc_http,
+        )
+        auth = Auth(core, settings.auth, oidc)
+
     telegram: TelegramChannel | None = None
     if telegram_api is not None and settings.telegram_chat_id is not None:
         telegram = TelegramChannel(
@@ -191,10 +223,14 @@ def build(
                     await telegram_api.close()
                 except Exception:
                     log.exception("closing the Telegram client failed")
+            if own_http is not None:
+                await own_http.aclose()
 
     app = FastAPI(title="Switchboard", lifespan=lifespan)
-    app.include_router(api_router(manager, chat=chat), prefix="/api")
-    app.include_router(pages_router(manager))
+    app.include_router(api_router(manager, chat=chat, auth=auth), prefix="/api")
+    app.include_router(auth_router(auth, settings))
+    app.include_router(pages_router(manager, auth=auth))
     app.state.telegram = telegram
     app.state.orchestrator = orchestrator
+    app.state.auth = auth
     return app, manager
```

- [ ] **Step 7: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_oidc.py tests/test_signin.py tests/test_serve.py`
Expected: `44 passed`.

Run: `uv run pytest -q && uv run ruff check .`
Expected: `550 passed, 2 skipped, 1 deselected` and `All checks passed!`

- [ ] **Step 8: Commit**

```bash
git add switchboard/src/switchboard/web/oidc.py switchboard/src/switchboard/web/signin.py \
  switchboard/src/switchboard/web/models.py switchboard/src/switchboard/web/api.py \
  switchboard/src/switchboard/web/pages.py switchboard/src/switchboard/app.py \
  switchboard/tests/oidc_fakes.py switchboard/tests/test_oidc.py switchboard/tests/test_signin.py \
  switchboard/tests/test_serve.py
git commit -m "feat(switchboard): Google sign-in with PKCE and server-side sessions as the second lock

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 5: The typed dashboard API — overview, activity, files changed, conversation, queue, accounts

**Files:**
- Modify: `switchboard/src/switchboard/core/worktrees.py` (`_git` gains `timeout`, new `_run_git`, `FileChange`, `ChangedFiles`, `changed_files`), `switchboard/src/switchboard/web/models.py` (all response models), `switchboard/src/switchboard/web/api.py` (whole file)
- Test: `switchboard/tests/test_api_dashboard.py` (new), `switchboard/tests/test_worktrees.py`

**Interfaces:**
- Consumes: Task 2's `Core` reads (`last_event_id`, `latest_run_activity`, `run_events`, `conversation`, `list_accounts`), `Core.reorder_queue(task_ids)`, `Core.queue_task(task_id)`, `RunManager.interrupt(run_id)`, `RunManager.pump_queue()`, `OPEN_RUN_STATUSES` (core/snapshot.py), `require_session` and `MeOut` (Task 4).
- Produces (worktrees.py): `GIT_TIMEOUT_SECONDS = 10.0`, `MAX_CHANGED_FILES = 200`; `_git(repo: Path, *args: str, timeout: float | None = None) -> str`; `_run_git(repo, args: list[str], *, admin_dir: Path | None = None, work_tree: Path | None = None, timeout: float | None = None) -> str`; `FileChange(path: str, added: int | None, deleted: int | None, untracked: bool = False)`; `ChangedFiles(base: str, files: list[FileChange], total: int)`; `changed_files(repo: RepoConfig, worktree: Path | None, branch: str) -> ChangedFiles` (blocking; raises `WorktreeError`).
- Produces (web/models.py): `MeOut`, `TaskOut`, `RunOut`, `QuestionOut`, `EventOut`, `MessageOut`, `InboxOut`, `TaskDetailOut`, `RunDetailOut`, `SentOut(status: Literal["sent", "queued"])`, `ActiveRunOut(RunOut + title, latest: EventOut | None, pending_question_id)`, `OverviewOut(queue, drafts, runs, pending_questions, last_event_id)`, `ActivityPage(events, next_before: int | None)`, `ConversationPage(messages, next_before: str | None, orchestrator_on: bool)`, `FileChangeOut`, `FilesOut(base, files, total, error)`, `AccountOut`, `CapacityOut(accounts, max_concurrent_runs, active_runs)`, `RepoOut(alias, default_branch)`, `QueueOut(queue)`. Field names equal the core dataclasses, so the JSON of the M1 endpoints does not change (their tests pass unchanged).
- Produces (routes under `/api`, all `async`, all behind both locks and CSRF): typed `GET /inbox`, `GET /tasks`, `POST /tasks` (new `queue: bool`, `title` 1–200, `body` ≤ 32 000), `GET /tasks/{task_id}`, `POST /tasks/{task_id}/close`, `GET /questions/{id}`, `POST /questions/{id}/answer`, `GET /runs/{id}`, `POST /runs/{id}/send`, `POST /runs/{id}/stop`, `POST /chat`; new `GET /overview`, `GET /runs/{run_id}/activity?before=&limit=` (1–200), `GET /runs/{run_id}/files`, `POST /runs/{run_id}/interrupt` (409 unless running), `POST /tasks/{task_id}/queue` (409 unless draft), `POST /queue/reorder {task_ids}` (404 unknown, 422 duplicate or not queued, nothing written on error), `GET /conversation?before=&limit=`, `GET /accounts`, `GET /repos`. Helper `event_out(event: Event) -> EventOut`.

- [ ] **Step 1: Write down the failure modes**

They are the docstring of `tests/test_api_dashboard.py` (seven) and the comment above the new tests in `test_worktrees.py`: following worker-writable git pointers (the worktree's `.git` file, the admin dir's `commondir`) into a git dir whose config runs a program as the daemon; writing the worktree's index; a hung or huge git call; a closed task (no worktree) erroring instead of listing its commits.

- [ ] **Step 2: Write the failing tests**

`switchboard/tests/test_api_dashboard.py` (new file):

```python
"""The JSON API the dashboard reads (M2b).

Failure modes pinned here:
1. The overview omits waiting or failed runs, lists finished ones, shows the
   wrong "latest activity" line, or reads last_event_id after the lists (an
   event in between is never streamed).
2. Activity or conversation paging repeats or drops entries, or offers a
   "load older" cursor at the end (an endless button).
3. Queue reorder: cross-site requests reorder the queue (CSRF); an unknown,
   duplicate or non-queued id half-applies.
4. Queueing a task that is not a draft re-queues a running task.
5. Files: a run without a branch, or a git failure, is a 500 instead of a
   readable error; the account overview leaks config_dir.
6. Interrupt on an idle run calls into a closed session (500).
7. Untyped responses: the generated client sees `{[key: string]: unknown}`.
"""

from pathlib import Path

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from tests.test_worktrees import make_repo

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app), core, manager, fake


def start(client, title="T") -> tuple[str, str]:
    r = client.post(
        "/api/tasks", headers=H, json={"title": title, "repo": "app", "start": True}
    )
    tid = r.json()["id"]
    return tid, client.get(f"/api/tasks/{tid}", headers=H).json()["runs"][0]["id"]


def test_overview_lists_open_runs_with_latest_activity(env):
    client, core, manager, fake = env
    _, running = start(client, "Running")
    _, waiting = start(client, "Waiting")
    anyio.run(fake.say, running, "Reading the code")
    anyio.run(fake.use_tool, running, "Bash", {"command": "uv run pytest"})
    q = core.raise_question(waiting, "permission", {"tool": "Bash"})
    draft = core.create_task("Later", "app")
    queued = client.post(
        "/api/tasks", headers=H, json={"title": "Next", "repo": "app", "queue": True}
    ).json()
    before = core.last_event_id()
    body = client.get("/api/overview", headers=H).json()
    assert body["last_event_id"] == before
    assert body["pending_questions"] == 1
    by_title = {r["title"]: r for r in body["runs"]}
    assert set(by_title) == {"Running", "Waiting"}
    assert by_title["Running"]["latest"]["kind"] == "run.tool"
    assert by_title["Running"]["latest"]["data"] == {
        "tool": "Bash", "summary": "uv run pytest"
    }  # fmt: skip
    assert by_title["Waiting"]["pending_question_id"] == q.id
    assert [t["id"] for t in body["queue"]] == [queued["id"]]
    assert [t["id"] for t in body["drafts"]] == [draft.id]
    anyio.run(manager.stop, running)
    after = client.get("/api/overview", headers=H).json()
    assert {r["title"] for r in after["runs"]} == {"Waiting"}  # stopped: gone


def test_activity_pages_backwards_to_the_end(env):
    client, core, _, fake = env
    _, run_id = start(client)
    for i in range(5):
        anyio.run(fake.use_tool, run_id, "Read", {"file_path": f"f{i}.py"})
    total = len(core.run_events(run_id, limit=200))
    seen, before = [], None
    while True:
        params = {"limit": 2, **({"before": before} if before else {})}
        page = client.get(
            f"/api/runs/{run_id}/activity", headers=H, params=params
        ).json()
        seen = [e["id"] for e in page["events"]] + seen
        before = page["next_before"]
        if before is None:
            break
    assert seen == sorted(seen) and len(seen) == len(set(seen)) == total
    assert client.get("/api/runs/r_x/activity", headers=H).status_code == 404
    bad = client.get(f"/api/runs/{run_id}/activity", headers=H, params={"limit": 0})
    assert bad.status_code == 422


def test_conversation_pages_and_reports_the_orchestrator(env):
    client, core, *_ = env
    for i in range(3):
        core.record_message("user_to_orch", "api", f"u{i}")
        core.record_message("orch_to_user", "telegram", f"o{i}")
    page = client.get("/api/conversation", headers=H, params={"limit": 4}).json()
    assert [m["text"] for m in page["messages"]] == ["u1", "o1", "u2", "o2"]
    assert page["orchestrator_on"] is False
    assert "external_id" not in page["messages"][0]
    older = client.get(
        "/api/conversation", headers=H,
        params={"limit": 4, "before": page["next_before"]},
    ).json()  # fmt: skip
    assert [m["text"] for m in older["messages"]] == ["u0", "o0"]
    assert older["next_before"] is None
    missing = client.get("/api/conversation", headers=H, params={"before": "m_x"})
    assert missing.status_code == 404


def test_queue_reorder_is_all_or_nothing_and_csrf_protected(env):
    client, core, *_ = env
    ids = [core.create_task(f"T{i}", "app", queued=True).id for i in range(3)]
    cross = {**H, "Sec-Fetch-Site": "cross-site"}
    url = "/api/queue/reorder"
    refused = client.post(url, headers=cross, json={"task_ids": ids[::-1]})
    assert refused.status_code == 403
    ok = client.post(url, headers=H, json={"task_ids": [ids[2]]})
    assert [t["id"] for t in ok.json()["queue"]] == [ids[2], ids[0], ids[1]]
    for bad, status in (([ids[0], ids[0]], 422), (["t_missing"], 404)):
        assert client.post(url, headers=H, json={"task_ids": bad}).status_code == status
    draft = core.create_task("D", "app")
    assert client.post(url, headers=H, json={"task_ids": [draft.id]}).status_code == 422
    assert [t.id for t in core.list_tasks(("queued",))] == [ids[2], ids[0], ids[1]]


def test_queue_a_draft_pumps_and_refuses_other_states(env):
    client, core, *_ = env
    draft = core.create_task("D", "app")
    r = client.post(f"/api/tasks/{draft.id}/queue", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "active"  # capacity free
    again = client.post(f"/api/tasks/{draft.id}/queue", headers=H)
    assert again.status_code == 409


def test_files_and_interrupt_errors_are_readable(env):
    client, core, _, fake = env
    tid, run_id = start(client)
    task = core.get_task(tid)
    (Path(task.worktree) / "new.txt").write_text("x\n")
    files = client.get(f"/api/runs/{run_id}/files", headers=H).json()
    assert files["error"] is None
    assert [(f["path"], f["untracked"]) for f in files["files"]] == [("new.txt", True)]
    core.conn.execute("UPDATE runs SET branch = NULL WHERE id = ?", (run_id,))
    nobranch = client.get(f"/api/runs/{run_id}/files", headers=H).json()
    assert nobranch["error"] == "no branch yet" and nobranch["files"] == []
    core.conn.execute("UPDATE runs SET branch = 'sb/nope' WHERE id = ?", (run_id,))
    broken = client.get(f"/api/runs/{run_id}/files", headers=H)
    assert broken.status_code == 200 and broken.json()["error"]
    assert client.post(f"/api/runs/{run_id}/interrupt", headers=H).status_code == 200
    assert fake.interrupted == [run_id]
    anyio.run(fake.callbacks.turn_finished, run_id, "done")
    idle = client.post(f"/api/runs/{run_id}/interrupt", headers=H)
    assert idle.status_code == 409


def test_accounts_and_repos_hide_paths(env):
    client, *_ = env
    start(client)
    body = client.get("/api/accounts", headers=H).json()
    assert body["max_concurrent_runs"] == 2 and body["active_runs"] == 1
    assert [a["alias"] for a in body["accounts"]] == ["claude-a", "claude-b"]
    assert "config_dir" not in body["accounts"][0]
    assert client.get("/api/repos", headers=H).json() == [
        {"alias": "app", "default_branch": "main"}
    ]


def test_responses_are_typed_in_the_openapi_schema(env):
    client, *_ = env
    paths = client.app.openapi()["paths"]
    for path, method in (
        ("/api/overview", "get"), ("/api/inbox", "get"),
        ("/api/runs/{run_id}/activity", "get"), ("/api/conversation", "get"),
        ("/api/queue/reorder", "post"), ("/api/tasks/{task_id}", "get"),
        ("/api/questions/{question_id}/answer", "post"), ("/api/accounts", "get"),
    ):  # fmt: skip
        ok = paths[path][method]["responses"]
        schema = (ok.get("200") or ok.get("201"))["content"]["application/json"]
        assert "$ref" in schema["schema"], path
```

`switchboard/tests/test_worktrees.py`:

```diff
--- a/tests/test_worktrees.py
+++ b/tests/test_worktrees.py
@@ -9,8 +9,10 @@ import pytest
 
 from switchboard.config import RepoConfig
 from switchboard.core.worktrees import (
+    MAX_CHANGED_FILES,
     WorktreeError,
     _git,
+    changed_files,
     ensure_worktree,
     release_worktree,
 )
@@ -223,3 +225,77 @@ def test_daemon_git_ignores_system_config_filters(tmp_path, monkeypatch):
     path, _ = ensure_worktree(repo, tmp_path / "wt", "t_1")
     assert (path / "README").read_text() == "hello\n"
     assert not marker.exists()
+
+
+# M2b: the dashboard's "files changed" list. Failure modes: the query follows
+# worker-writable pointers (the worktree's .git file, the admin dir's
+# commondir) into a git dir whose config runs a program as the daemon; it
+# writes the worktree's index (the agent's next `git add` races it); a huge or
+# hung git call blocks the daemon; a closed task (no worktree) errors instead
+# of listing its committed files.
+
+
+def commit_all(path: Path, message: str) -> None:
+    git("add", "-A", cwd=path)
+    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", message,
+        cwd=path)  # fmt: skip
+
+
+def test_changed_files_lists_committed_uncommitted_and_untracked(tmp_path):
+    repo = make_repo(tmp_path / "repo")
+    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
+    (path / "done.py").write_text("a\nb\n")
+    (path / "logo.bin").write_bytes(b"\0\1\2")
+    commit_all(path, "work")
+    (path / "done.py").write_text("a\nc\nd\n")  # uncommitted edit
+    (path / "notes.md").write_text("new\n")  # untracked
+    index = path / ".git"
+    before = (repo.path / ".git" / "worktrees" / "t_1" / "index").stat().st_mtime_ns
+    result = changed_files(repo, path, branch)
+    assert [(f.path, f.added, f.deleted, f.untracked) for f in result.files] == [
+        ("done.py", 3, 0, False),
+        ("logo.bin", None, None, False),
+        ("notes.md", None, None, True),
+    ]
+    assert result.total == 3 and len(result.base) == 12
+    after = (repo.path / ".git" / "worktrees" / "t_1" / "index").stat().st_mtime_ns
+    assert before == after and index.is_file()  # read-only
+    release_worktree(repo, path)
+    closed = changed_files(repo, path, branch)  # only what was committed
+    assert [(f.path, f.added) for f in closed.files] == [
+        ("done.py", 2), ("logo.bin", None)
+    ]  # fmt: skip
+
+
+def test_changed_files_ignores_worker_planted_git_pointers(tmp_path):
+    repo = make_repo(tmp_path / "repo")
+    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
+    marker = tmp_path / "pwned"
+    evil = tmp_path / "evil.git"
+    git("init", "--bare", str(evil), cwd=tmp_path)
+    (evil / "config").write_text(
+        f"[core]\n\tfsmonitor = touch {marker}\n\thooksPath = {tmp_path}\n"
+    )
+    admin = repo.path / ".git" / "worktrees" / "t_1"
+    (admin / "commondir").write_text(str(evil))
+    (path / ".git").write_text(f"gitdir: {evil}\n")
+    (path / "x.txt").write_text("x\n")
+    result = changed_files(repo, path, branch)
+    assert [f.path for f in result.files] == ["x.txt"]
+    assert not marker.exists()
+
+
+def test_changed_files_is_bounded(tmp_path, monkeypatch):
+    repo = make_repo(tmp_path / "repo")
+    path, branch = ensure_worktree(repo, tmp_path / "wt", "t_1")
+    for i in range(MAX_CHANGED_FILES + 5):
+        (path / f"f{i:03}.txt").write_text("x\n")
+    result = changed_files(repo, path, branch)
+    assert len(result.files) == MAX_CHANGED_FILES and result.total == 205
+
+    def hang(*args, **kwargs):
+        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
+
+    monkeypatch.setattr(subprocess, "run", hang)
+    with pytest.raises(WorktreeError, match="timed out"):
+        changed_files(repo, path, branch)
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_api_dashboard.py tests/test_worktrees.py`
Expected: `ImportError while loading conftest … cannot import name 'MAX_CHANGED_FILES' from 'switchboard.core.worktrees'` (conftest imports `tests.test_worktrees`).

- [ ] **Step 4: Implement "files changed"**

Read-only and pinned: `GIT_DIR` is the worktree's admin dir (`<repo>/.git/worktrees/<task_id>`, the name `git worktree add` gives a `<root>/<alias>/<task_id>` checkout), `GIT_COMMON_DIR` the repo's `.git`, `GIT_WORK_TREE` the checkout, `GIT_OPTIONAL_LOCKS=0`, plus the existing `-c core.hooksPath=/dev/null -c core.fsmonitor=false` and the `commondir` refusal. The new test plants a `commondir` and a `.git` file pointing at a git dir whose config sets `core.fsmonitor = touch <marker>`; an unpinned `git status` in that worktree does create the marker (checked).

`switchboard/src/switchboard/core/worktrees.py`:

```diff
--- a/src/switchboard/core/worktrees.py
+++ b/src/switchboard/core/worktrees.py
@@ -1,5 +1,6 @@
 import os
 import subprocess
+from dataclasses import dataclass
 from pathlib import Path
 
 from switchboard.config import RepoConfig
@@ -15,7 +16,23 @@ class WorktreeError(Exception):
 _SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
 
 
-def _git(repo: Path, *args: str) -> str:
+GIT_TIMEOUT_SECONDS = 10.0
+MAX_CHANGED_FILES = 200
+_DIFF = ("--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv")
+
+
+def _git(repo: Path, *args: str, timeout: float | None = None) -> str:
+    return _run_git(repo, list(args), timeout=timeout)
+
+
+def _run_git(
+    repo: Path,
+    args: list[str],
+    *,
+    admin_dir: Path | None = None,
+    work_tree: Path | None = None,
+    timeout: float | None = None,
+) -> str:
     # .git itself stays group-writable, so a worker could also plant
     # .git/commondir pointing at a git dir it controls; git would then read
     # that dir's config and info/attributes (a filter driver runs during our
@@ -25,6 +42,12 @@ def _git(repo: Path, *args: str) -> str:
     # Pinning keeps config (filter drivers) on the real, immutable .git/config,
     # but git's ref store still follows a commondir file (git 2.54), so a main
     # repository that has one is refused outright: it is never legitimate.
+    #
+    # Read-only queries inside a task worktree (`admin_dir` is its
+    # .git/worktrees/<name>, `work_tree` the checkout) pin the same way: the
+    # worktree's own `.git` file and the admin dir's `commondir`/`gitdir`
+    # files, all writable by the worker, are never followed, and
+    # GIT_OPTIONAL_LOCKS=0 keeps `git diff` from rewriting the index.
     git_dir = repo.absolute() / ".git"
     if os.path.lexists(git_dir / "commondir"):
         raise WorktreeError(
@@ -33,23 +56,89 @@ def _git(repo: Path, *args: str) -> str:
         )
     env = {
         **os.environ,
-        "GIT_DIR": str(git_dir),
+        "GIT_DIR": str(admin_dir or git_dir),
         "GIT_COMMON_DIR": str(git_dir),
         # A system-wide filter (`git lfs install --system`) would run for any
         # path a committed .gitattributes assigns to it.
         "GIT_CONFIG_NOSYSTEM": "1",
     }
-    proc = subprocess.run(
-        ["git", *_SAFE, "-C", str(repo), *args],
-        capture_output=True,
-        text=True,
-        env=env,
-    )
+    if work_tree is not None:
+        env["GIT_WORK_TREE"] = str(work_tree)
+        env["GIT_OPTIONAL_LOCKS"] = "0"
+    try:
+        proc = subprocess.run(
+            ["git", *_SAFE, "-C", str(work_tree or repo), *args],
+            capture_output=True,
+            text=True,
+            env=env,
+            timeout=timeout,
+        )
+    except subprocess.TimeoutExpired as exc:
+        raise WorktreeError(f"git {args[0]} timed out after {timeout}s") from exc
     if proc.returncode != 0:
         raise WorktreeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
     return proc.stdout.strip()
 
 
+@dataclass(frozen=True)
+class FileChange:
+    path: str
+    added: int | None  # None: binary, or not tracked yet
+    deleted: int | None
+    untracked: bool = False
+
+
+@dataclass(frozen=True)
+class ChangedFiles:
+    base: str  # merge base of the default branch and the task branch
+    files: list[FileChange]  # at most MAX_CHANGED_FILES
+    total: int
+
+
+def _numstat(output: str) -> list[FileChange]:
+    changes = []
+    for record in output.split("\0"):
+        if not record.strip():
+            continue
+        added, deleted, path = record.strip("\n").split("\t", 2)
+        changes.append(
+            FileChange(
+                path=path,
+                added=None if added == "-" else int(added),
+                deleted=None if deleted == "-" else int(deleted),
+            )
+        )
+    return changes
+
+
+def changed_files(repo: RepoConfig, worktree: Path | None, branch: str) -> ChangedFiles:
+    """Files the task changed: committed on `branch` since it left the default
+    branch, plus (while the worktree exists) uncommitted and untracked files.
+
+    Read-only and bounded (timeout, MAX_CHANGED_FILES). Blocking: call it with
+    asyncio.to_thread (it touches no database).
+    """
+    t = GIT_TIMEOUT_SECONDS
+    base = _git(repo.path, "merge-base", repo.default_branch, branch, timeout=t)
+    admin = None
+    if worktree is not None and worktree.is_dir():
+        admin = repo.path.absolute() / ".git" / "worktrees" / worktree.name
+    if admin is not None and admin.is_dir():
+        live = {"admin_dir": admin, "work_tree": worktree, "timeout": t}
+        files = _numstat(_run_git(repo.path, ["diff", *_DIFF, base, "--"], **live))
+        others = ["ls-files", "-z", "--others", "--exclude-standard"]
+        files += [
+            FileChange(path=path, added=None, deleted=None, untracked=True)
+            for path in _run_git(repo.path, others, **live).split("\0")
+            if path
+        ]
+    else:  # the task was closed: only what was committed
+        diff = _git(repo.path, "diff", *_DIFF, base, branch, "--", timeout=t)
+        files = _numstat(diff)
+    kept = files[:MAX_CHANGED_FILES]
+    return ChangedFiles(base=base[:12], files=kept, total=len(files))
+
+
 def ensure_worktree(repo: RepoConfig, root: Path, task_id: str) -> tuple[Path, str]:
     branch = f"sb/{task_id}"
     path = root / repo.alias / task_id
```

- [ ] **Step 5: Implement the response models**

Replace `switchboard/src/switchboard/web/models.py` with:

```python
"""Typed API responses: the OpenAPI schema the dashboard's client is built from.

Field names match the core dataclasses (`Model(**asdict(row))`), so the JSON
of the M1 endpoints is unchanged by typing them.
"""

from typing import Any, Literal

from pydantic import BaseModel


class MeOut(BaseModel):
    email: str | None  # None when sign-in is not configured
    auth_enabled: bool


class TaskOut(BaseModel):
    id: str
    title: str
    body: str
    repo: str
    linear_id: str | None
    parent_id: str | None
    status: str
    queue_pos: int | None
    phase: str
    default_runtime: str
    worktree: str | None
    branch: str | None
    created_at: str


class RunOut(BaseModel):
    id: str
    task_id: str
    runtime: str
    role: str
    account: str | None
    worktree: str | None
    branch: str | None
    session_id: str | None
    status: str
    last_activity_at: str
    created_at: str


class QuestionOut(BaseModel):
    id: str
    run_id: str
    kind: str
    body: dict[str, Any]
    status: str
    answer: dict[str, Any] | None
    answered_by: str | None
    answered_via: str | None
    answered_at: str | None
    created_at: str


class EventOut(BaseModel):
    id: int
    at: str
    subject_type: str
    subject_id: str
    kind: str
    data: dict[str, Any]


class MessageOut(BaseModel):
    id: str
    direction: str
    channel: str
    text: str
    question_id: str | None
    created_at: str


class InboxOut(BaseModel):
    questions: list[QuestionOut]
    runs: list[RunOut]


class TaskDetailOut(TaskOut):
    runs: list[RunOut]
    events: list[dict[str, Any]]


class RunDetailOut(RunOut):
    events: list[dict[str, Any]]


class SentOut(BaseModel):
    status: Literal["sent", "queued"]


class ActiveRunOut(RunOut):
    title: str
    latest: EventOut | None  # newest assistant text or tool call
    pending_question_id: str | None


class OverviewOut(BaseModel):
    queue: list[TaskOut]
    drafts: list[TaskOut]
    runs: list[ActiveRunOut]
    pending_questions: int
    last_event_id: int  # the live stream continues after this id


class ActivityPage(BaseModel):
    events: list[EventOut]  # oldest first
    next_before: int | None  # pass as `before` for older events


class ConversationPage(BaseModel):
    messages: list[MessageOut]  # oldest first
    next_before: str | None
    orchestrator_on: bool


class FileChangeOut(BaseModel):
    path: str
    added: int | None
    deleted: int | None
    untracked: bool


class FilesOut(BaseModel):
    base: str | None
    files: list[FileChangeOut]
    total: int
    error: str | None


class AccountOut(BaseModel):
    alias: str
    provider: str
    max_runs: int
    cooldown_until: str | None
    usable: bool
    active_runs: int


class CapacityOut(BaseModel):
    accounts: list[AccountOut]
    max_concurrent_runs: int
    active_runs: int


class RepoOut(BaseModel):
    alias: str
    default_branch: str


class QueueOut(BaseModel):
    queue: list[TaskOut]
```

- [ ] **Step 6: Implement the API**

Replace `switchboard/src/switchboard/web/api.py` with the file below. Notes: `GET /overview` reads `last_event_id` **before** the lists, so an event written in between is streamed rather than lost; `GET /runs/{id}/files` runs git with `asyncio.to_thread` (no database access in the thread) and turns every git or config error into `error`, never a 500.

```python
import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from switchboard.core import worktrees
from switchboard.core.models import ACTIVE_RUN_STATUSES, Event
from switchboard.core.runs import RunClosed, RunManager
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.core.snapshot import OPEN_RUN_STATUSES
from switchboard.web.auth import require_login, require_same_origin
from switchboard.web.models import (
    AccountOut,
    ActiveRunOut,
    ActivityPage,
    CapacityOut,
    ConversationPage,
    EventOut,
    FileChangeOut,
    FilesOut,
    InboxOut,
    MeOut,
    MessageOut,
    OverviewOut,
    QuestionOut,
    QueueOut,
    RepoOut,
    RunDetailOut,
    RunOut,
    SentOut,
    TaskDetailOut,
    TaskOut,
)
from switchboard.web.signin import Auth, require_session

PAGE_MAX = 200


class NewTask(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    repo: str
    body: str = Field(default="", max_length=32000)
    runtime: Literal["claude", "codex"] = "claude"
    start: bool = False
    queue: bool = False


class AnswerBody(BaseModel):
    answer: dict[str, Any]


class SendBody(BaseModel):
    text: str
    mode: Literal["queue", "interrupt"] = "queue"


class CloseBody(BaseModel):
    status: Literal["done", "cancelled"]


class ChatBody(BaseModel):
    text: str


class ReorderBody(BaseModel):
    task_ids: list[str] = Field(max_length=500)


def event_out(event: Event) -> EventOut:
    return EventOut(**asdict(event))


def api_router(
    manager: RunManager,
    *,
    chat: Callable[[str], Awaitable[None]] | None = None,
    auth: Auth | None = None,
) -> APIRouter:
    """`chat` records a user_to_orch message and wakes the orchestrator; None
    when the orchestrator is off. `auth`: Google sign-in sessions (None: the
    Tailscale header alone, laptop mode)."""
    core = manager.core
    settings = manager.config.settings
    session = require_session(auth)
    router = APIRouter(
        dependencies=[
            Depends(require_login(settings)),
            Depends(require_same_origin),
            Depends(session),
        ]
    )

    def found(fn: Callable[..., Any], *args: Any) -> Any:
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    def queued() -> list[TaskOut]:
        return [TaskOut(**asdict(t)) for t in core.list_tasks(("queued",))]

    @router.get("/me")
    async def me(email: str | None = Depends(session)) -> MeOut:
        return MeOut(email=email, auth_enabled=auth is not None)

    @router.get("/inbox")
    async def inbox() -> InboxOut:
        return InboxOut(
            questions=[QuestionOut(**asdict(q)) for q in core.pending_questions()],
            runs=[RunOut(**asdict(r)) for r in core.list_runs()[:50]],
        )

    @router.get("/overview")
    async def overview() -> OverviewOut:
        last_event_id = core.last_event_id()  # before the reads: no gap
        titles = {t.id: t.title for t in core.list_tasks()}
        pending = {q.run_id: q.id for q in core.pending_questions()}
        runs = [
            ActiveRunOut(
                **asdict(r),
                title=titles.get(r.task_id, ""),
                latest=(
                    event_out(e) if (e := core.latest_run_activity(r.id)) else None
                ),
                pending_question_id=pending.get(r.id),
            )
            for r in core.list_runs(statuses=OPEN_RUN_STATUSES)[:50]
        ]
        return OverviewOut(
            queue=queued(),
            drafts=[TaskOut(**asdict(t)) for t in core.list_tasks(("draft",))[:50]],
            runs=runs,
            pending_questions=len(pending),
            last_event_id=last_event_id,
        )

    @router.get("/tasks")
    async def tasks() -> list[TaskOut]:
        return [TaskOut(**asdict(t)) for t in core.list_tasks()]

    @router.post("/tasks", status_code=201)
    async def create_task(body: NewTask) -> TaskOut:
        try:
            manager.config.repo(body.repo)
        except KeyError as exc:
            raise HTTPException(422, f"unknown repo {body.repo}") from exc
        if reason := manager.unavailable_reason(body.runtime):
            raise HTTPException(422, reason)
        task = core.create_task(
            body.title,
            body.repo,
            body=body.body,
            runtime=body.runtime,
            queued=body.queue and not body.start,
        )
        if body.start:
            await manager.start_task(task.id)
        elif body.queue:
            await manager.pump_queue()
        return TaskOut(**asdict(core.get_task(task.id)))

    @router.get("/tasks/{task_id}")
    async def task(task_id: str) -> TaskDetailOut:
        t = found(core.get_task, task_id)
        return TaskDetailOut(
            **asdict(t),
            runs=[RunOut(**asdict(r)) for r in core.list_runs(task_id=task_id)],
            events=core.events_for("task", task_id),
        )

    @router.post("/tasks/{task_id}/queue")
    async def queue_task(task_id: str) -> TaskOut:
        t = found(core.get_task, task_id)
        if t.status != "draft":
            raise HTTPException(409, f"task is {t.status}, not a draft")
        if reason := manager.unavailable_reason(t.default_runtime):
            raise HTTPException(422, reason)
        core.queue_task(task_id)
        await manager.pump_queue()
        return TaskOut(**asdict(core.get_task(task_id)))

    @router.post("/tasks/{task_id}/close")
    async def close_task(task_id: str, body: CloseBody) -> TaskOut:
        found(core.get_task, task_id)
        return TaskOut(**asdict(await manager.close_task(task_id, body.status)))

    @router.post("/queue/reorder")
    async def reorder_queue(body: ReorderBody) -> QueueOut:
        try:
            core.reorder_queue(body.task_ids)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return QueueOut(queue=queued())

    @router.get("/questions/{question_id}")
    async def question(question_id: str) -> QuestionOut:
        return QuestionOut(**asdict(found(core.get_question, question_id)))

    @router.post("/questions/{question_id}/answer")
    async def answer(question_id: str, body: AnswerBody) -> QuestionOut:
        found(core.get_question, question_id)
        try:
            q = await manager.answer(question_id, body.answer, via="api")
        except AlreadyAnswered as exc:
            raise HTTPException(
                409,
                {
                    "answered_by": exc.question.answered_by,
                    "answered_via": exc.question.answered_via,
                    "status": exc.question.status,
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return QuestionOut(**asdict(q))

    @router.get("/runs/{run_id}")
    async def run(run_id: str) -> RunDetailOut:
        r = found(core.get_run, run_id)
        return RunDetailOut(**asdict(r), events=core.events_for("run", run_id)[-50:])

    @router.get("/runs/{run_id}/activity")
    async def run_activity(
        run_id: str,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=PAGE_MAX),
    ) -> ActivityPage:
        found(core.get_run, run_id)
        events = core.run_events(run_id, before=before, limit=limit)
        older = len(events) == limit and events
        return ActivityPage(
            events=[event_out(e) for e in events],
            next_before=events[0].id if older else None,
        )

    @router.get("/runs/{run_id}/files")
    async def run_files(run_id: str) -> FilesOut:
        r = found(core.get_run, run_id)
        task = core.get_task(r.task_id)
        if not r.branch:
            return FilesOut(base=None, files=[], total=0, error="no branch yet")
        try:
            repo = manager.config.repo(task.repo)
            worktree = Path(r.worktree) if r.worktree else None
            # git runs in a worker thread: it touches no database.
            changed = await asyncio.to_thread(
                worktrees.changed_files, repo, worktree, r.branch
            )
        except (KeyError, worktrees.WorktreeError) as exc:
            return FilesOut(base=None, files=[], total=0, error=str(exc)[:500])
        return FilesOut(
            base=changed.base,
            files=[FileChangeOut(**asdict(f)) for f in changed.files],
            total=changed.total,
            error=None,
        )

    @router.post("/runs/{run_id}/send")
    async def send(run_id: str, body: SendBody) -> SentOut:
        found(core.get_run, run_id)
        try:
            await manager.send(run_id, body.text, body.mode)
        except RunClosed as exc:
            raise HTTPException(409, "run is closed") from exc
        return SentOut(status="sent")

    @router.post("/runs/{run_id}/interrupt")
    async def interrupt(run_id: str) -> RunOut:
        found(core.get_run, run_id)
        try:
            await manager.interrupt(run_id)
        except RunClosed as exc:
            raise HTTPException(409, "run is not running") from exc
        return RunOut(**asdict(core.get_run(run_id)))

    @router.post("/runs/{run_id}/stop")
    async def stop(run_id: str) -> RunOut:
        found(core.get_run, run_id)
        return RunOut(**asdict(await manager.stop(run_id)))

    @router.get("/conversation")
    async def conversation(
        before: str | None = None,
        limit: int = Query(default=50, ge=1, le=PAGE_MAX),
    ) -> ConversationPage:
        try:
            messages = core.conversation(before=before, limit=limit)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc
        return ConversationPage(
            messages=[MessageOut(**_message(m)) for m in messages],
            next_before=messages[0].id if len(messages) == limit else None,
            orchestrator_on=chat is not None,
        )

    @router.post("/chat", status_code=202)
    async def chat_route(body: ChatBody) -> SentOut:
        if chat is None:
            raise HTTPException(409, "the orchestrator is off")
        text = body.text.strip()
        if not text:
            raise HTTPException(422, "text is empty")
        await chat(text)
        return SentOut(status="queued")

    @router.get("/accounts")
    async def accounts() -> CapacityOut:
        rows = core.list_accounts()
        return CapacityOut(
            accounts=[AccountOut(**asdict(a)) for a in rows],
            max_concurrent_runs=settings.max_concurrent_runs,
            active_runs=len(core.list_runs(statuses=ACTIVE_RUN_STATUSES)),
        )

    @router.get("/repos")
    async def repos() -> list[RepoOut]:
        return [
            RepoOut(alias=r.alias, default_branch=r.default_branch)
            for r in manager.config.repos
        ]

    return router


def _message(message: Any) -> dict[str, Any]:
    data = asdict(message)
    data.pop("external_id", None)
    return data
```

- [ ] **Step 7: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_api_dashboard.py tests/test_worktrees.py tests/test_api.py`
Expected: `34 passed` (the M1 API tests pass unchanged: same JSON).

Run: `uv run pytest -q && uv run ruff check .`
Expected: `561 passed, 2 skipped, 1 deselected` and `All checks passed!`

- [ ] **Step 8: Commit**

```bash
git add switchboard/src/switchboard/core/worktrees.py switchboard/src/switchboard/web/models.py \
  switchboard/src/switchboard/web/api.py switchboard/tests/test_api_dashboard.py \
  switchboard/tests/test_worktrees.py
git commit -m "feat(switchboard): typed dashboard API: overview, activity, files changed, conversation, queue

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 6: Live event stream (server-sent events) with resume, limits and clean shutdown

**Files:**
- Create: `switchboard/src/switchboard/web/stream.py`
- Modify: `switchboard/src/switchboard/web/api.py` (`streams` parameter, `GET /api/events/stream`), `switchboard/src/switchboard/app.py` (`streams` parameter, `live.stop()` in the lifespan, `app.state.streams`), `switchboard/src/switchboard/web/serve.py` (`GRACEFUL_SHUTDOWN_SECONDS`, `stop_streams_first`)
- Test: `switchboard/tests/test_stream.py` (new), `switchboard/tests/test_serve.py`

**Interfaces:**
- Consumes: `Core.events_after(after_id, limit)`, `Core.last_event_id()`, `Event` (Task 2); `api_router(..., auth=...)` (Task 5).
- Produces (web/stream.py): `EventStreams(core, *, max_streams=8, poll_interval=0.5, heartbeat_interval=15.0, lifetime=900.0, batch=200, max_backlog=1000, monotonic=time.monotonic, sleep=asyncio.sleep)` with attributes `active: int`, `stopping: bool`; `full() -> bool`; `stop() -> None`; `@staticmethod cursor(last_event_id: str | None, after: int | None) -> int | None` (header wins; garbage or negative → None); `async stream(after: int | None) -> AsyncIterator[str]`.
- Produces (wire format, consumed by Task 9): first `retry: 3000`; with no usable cursor (none, beyond the last id, or more than `max_backlog` behind) `id: <last>\nevent: reset\ndata: {"id": <last>}`; then per row `id: <events.id>\ndata: <EventOut JSON>` (default event type, so `EventSource.onmessage`); `: ping` after 15 s of quiet; the stream ends after `lifetime` or at `stop()`.
- Produces: `GET /api/events/stream?after=` (header `Last-Event-ID`), `text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`; 503 with `Retry-After: 5` when `max_streams` are open. `api_router(..., streams: EventStreams | None = None)`; `build(..., streams: EventStreams | None = None)`; `app.state.streams`. `serve.py`: `GRACEFUL_SHUTDOWN_SECONDS = 5`; `stop_streams_first(server, app) -> None` wraps `server.shutdown` so it calls `app.state.streams.stop()` first; both `uvicorn.Config` calls pass `timeout_graceful_shutdown=5`.

- [ ] **Step 1: Write down the failure modes**

They are the docstring of `tests/test_stream.py` (seven: resume losing or repeating events; replaying a night of events; waiting forever on a cursor from another database; no heartbeats; streams that never end and a restart that hangs; the stream cap and slot release; the stream without auth).

- [ ] **Step 2: Write the failing tests**

`test_a_restart_is_not_held_up_by_an_open_stream` runs a real uvicorn server with `timeout_graceful_shutdown=30`, opens a stream with httpx and asks the server to exit: it must be gone in under 5 s. Without `stop_streams_first` it hangs until the 30 s timeout (checked: the test fails after ~21 s).

`switchboard/tests/test_stream.py` (new file):

```python
"""The live event stream (server-sent events).

Failure modes pinned here:
1. A reconnect (Last-Event-ID) loses or repeats events, or the header is
   ignored in favour of a stale ?after=.
2. A phone that was asleep all night reconnects with an old cursor and the
   stream replays thousands of tool calls (the client should refetch).
3. A cursor from before a database reset (larger than the last id) waits
   forever for ids that will never come.
4. No heartbeats: proxies drop a quiet stream, and a vanished client keeps
   its slot until the next event.
5. Streams never end: unbounded open connections, and a restart hangs until
   systemd kills the daemon (uvicorn waits for open responses).
6. More concurrent streams than the cap are accepted; a closed stream keeps
   its slot.
7. The stream is reachable without the Tailscale header or a session.
"""

import json
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from switchboard.web.serve import stop_streams_first
from switchboard.web.stream import EventStreams

H = {"Tailscale-User-Login": "me@example.com"}


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def core(tmp_path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))


def frames(chunks: list[str]) -> list[dict[str, str]]:
    """Parse SSE frames: {"id", "event", "data", "comment"} per frame."""
    parsed = []
    for chunk in "".join(chunks).split("\n\n"):
        if not chunk:
            continue
        frame: dict[str, str] = {}
        for line in chunk.split("\n"):
            if line.startswith(":"):
                frame["comment"] = line[1:].strip()
            else:
                key, _, value = line.partition(": ")
                frame[key] = value
        parsed.append(frame)
    return parsed


async def collect(streams: EventStreams, after, *, polls: int, between=None):
    """Run a stream for `polls` sleeps; `between(i)` runs at each sleep."""
    chunks: list[str] = []
    count = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal count
        count += 1
        if between is not None:
            between(count)
        if count >= polls:
            streams.stop()

    streams._sleep = fake_sleep
    async for chunk in streams.stream(after):
        chunks.append(chunk)
    return frames(chunks)


async def test_without_a_cursor_the_client_is_told_to_reset(core):
    core.record_event("queue", "queue", "queue.reordered", order=[])
    streams = EventStreams(core)
    got = await collect(
        streams, None, polls=2,
        between=lambda i: core.record_event("task", "t_1", "task.queued"),
    )  # fmt: skip
    assert got[0] == {"retry": "3000"}
    assert got[1] == {"id": "1", "event": "reset", "data": '{"id": 1}'}
    assert [json.loads(f["data"])["kind"] for f in got[2:]] == ["task.queued"]
    assert got[2]["id"] == "2"
    assert streams.active == 0


async def test_resume_after_a_cursor_in_order(core):
    for i in range(5):
        core.record_event("run", "r_1", "run.message", text=f"m{i}")
    streams = EventStreams(core, batch=2)
    got = await collect(streams, 2, polls=1)
    assert [f["id"] for f in got[1:]] == ["3", "4", "5"]
    assert json.loads(got[1]["data"]) == {
        "id": 3, "at": json.loads(got[1]["data"])["at"], "subject_type": "run",
        "subject_id": "r_1", "kind": "run.message", "data": {"text": "m2"},
    }  # fmt: skip


@pytest.mark.parametrize("after", [10, 0])
async def test_a_cursor_from_another_database_or_too_old_resets(core, after):
    for _ in range(4):
        core.record_event("run", "r_1", "run.tool", tool="Bash", summary="ls")
    streams = EventStreams(core, max_backlog=3)
    got = await collect(streams, after, polls=1)
    assert got[1] == {"id": "4", "event": "reset", "data": '{"id": 4}'}
    assert len(got) == 2


async def test_heartbeats_and_lifetime(core):
    clock = Clock()
    streams = EventStreams(
        core, heartbeat_interval=15, lifetime=60, monotonic=clock
    )

    async def tick(_seconds: float) -> None:
        clock.t += 10

    streams._sleep = tick
    chunks = [c async for c in streams.stream(core.last_event_id())]
    got = frames(chunks)
    assert [f.get("comment") for f in got[1:]] == ["ping", "ping", "ping"]
    assert clock.t == 60 and streams.active == 0


async def test_a_closed_consumer_frees_its_slot(core):
    streams = EventStreams(core, max_streams=1)
    stream = streams.stream(None)
    await anext(stream)
    assert streams.full()
    await stream.aclose()
    assert streams.active == 0 and not streams.full()


def test_cursor_prefers_the_header_and_rejects_garbage():
    assert EventStreams.cursor("7", 3) == 7
    assert EventStreams.cursor(None, 3) == 3
    assert EventStreams.cursor("abc", 3) is None
    assert EventStreams.cursor("-1", None) is None
    assert EventStreams.cursor(None, None) is None


@pytest.fixture
def api(tmp_path, config, core):
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    streams = EventStreams(core, poll_interval=0.01, lifetime=0.05, max_streams=1)
    app = FastAPI()
    app.include_router(api_router(manager, streams=streams), prefix="/api")
    return TestClient(app), streams


def test_route_streams_with_headers_and_resumes(api, core):
    client, streams = api
    for i in range(3):
        core.record_event("run", "r_1", "run.message", text=f"m{i}")
    r = client.get("/api/events/stream", headers={**H, "Last-Event-ID": "1"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    assert [f.get("id") for f in frames([r.text])[1:]] == ["2", "3"]
    assert client.get("/api/events/stream").status_code == 403
    streams.active = 1  # another stream holds the only slot
    full = client.get("/api/events/stream", headers=H)
    assert full.status_code == 503 and full.headers["retry-after"] == "5"


def test_lifespan_end_stops_the_streams(config):
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    with TestClient(app):
        assert app.state.streams.stopping is False
    assert app.state.streams.stopping is True
    manager.core.conn.close()


def test_a_restart_is_not_held_up_by_an_open_stream(config):
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=30)
    )
    stop_streams_first(server, app)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    received = threading.Event()

    def listen() -> None:
        url = f"http://127.0.0.1:{port}/api/events/stream"
        try:
            with httpx.stream("GET", url, headers=H, timeout=30) as r:
                for _ in r.iter_text():
                    received.set()
        except httpx.HTTPError:
            pass

    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        listener = threading.Thread(target=listen)
        listener.start()
        assert received.wait(10)
        began = time.monotonic()
        server.should_exit = True
        thread.join(15)
        assert not thread.is_alive()
        assert time.monotonic() - began < 5  # not the 30 s graceful timeout
        listener.join(5)
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
        manager.core.conn.close()
```

`switchboard/tests/test_serve.py`:

```diff
--- a/tests/test_serve.py
+++ b/tests/test_serve.py
@@ -267,3 +267,11 @@ def test_cli_serve_binds_before_build_and_serves_that_socket(
     assert seen["listening"] is True and len(seen["sockets"]) == 1
     assert seen["sockets"][0].fileno() == -1  # closed once serving ended
     assert bound == [path]
+
+
+def test_serve_bounds_graceful_shutdown(config, fake_server) -> None:
+    # Backstop for stop_streams_first: open event streams must never hold a
+    # restart for longer than this.
+    serve("app", config.settings)
+    cfg, _ = fake_server[0]
+    assert cfg.timeout_graceful_shutdown == 5
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_stream.py tests/test_serve.py`
Expected: `ImportError: cannot import name 'stop_streams_first' from 'switchboard.web.serve'`.

- [ ] **Step 4: Implement the stream**

`switchboard/src/switchboard/web/stream.py` (new file):

```python
"""Server-sent events: the live feed of `events` rows for the dashboard.

Each connection polls Core on the event loop (no threads) every
`poll_interval` seconds: one indexed `SELECT ... WHERE id > ?` per stream,
which is cheap for SQLite and catches every writer, including rows written
outside RunManager (capacity, sessions), without a notification hook in Core.
With at most `max_streams` streams this is a handful of queries per second.

Protocol:
- `retry: 3000` first, so EventSource reconnects after 3 s.
- Each row is a default ("message") event with `id: <events.id>` and the
  row as JSON; EventSource resends the last id as Last-Event-ID on
  reconnect, and the stream resumes after it.
- `event: reset` (with the current last id) when the client has no cursor,
  an invalid one, or one too far behind (more than `max_backlog` rows): the
  client refetches its views instead of replaying a night of tool calls.
- `: ping` comments as heartbeats, so proxies keep the connection and a
  vanished client is noticed when a write fails.
- A stream ends after `lifetime` seconds (the browser reconnects) and as soon
  as the server shuts down (`stop()`).
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict

from switchboard.core.service import Core


class EventStreams:
    def __init__(
        self,
        core: Core,
        *,
        max_streams: int = 8,
        poll_interval: float = 0.5,
        heartbeat_interval: float = 15.0,
        lifetime: float = 900.0,
        batch: int = 200,
        max_backlog: int = 1000,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.core = core
        self.max_streams = max_streams
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.lifetime = lifetime
        self.batch = batch
        self.max_backlog = max_backlog
        self._monotonic = monotonic
        self._sleep = sleep
        self.active = 0
        self.stopping = False

    def full(self) -> bool:
        return self.active >= self.max_streams

    def stop(self) -> None:
        """End every stream at its next poll (server shutdown)."""
        self.stopping = True

    @staticmethod
    def cursor(last_event_id: str | None, after: int | None) -> int | None:
        """Where to resume: the Last-Event-ID header wins over ?after=."""
        raw = last_event_id if last_event_id is not None else after
        try:
            value = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
        return value if value is not None and value >= 0 else None

    async def stream(self, after: int | None) -> AsyncIterator[str]:
        self.active += 1
        try:
            yield "retry: 3000\n\n"
            last = self.core.last_event_id()
            if after is None or after > last or last - after > self.max_backlog:
                after = last
                yield f"id: {last}\nevent: reset\ndata: {json.dumps({'id': last})}\n\n"
            started = quiet_since = self._monotonic()
            while not self.stopping:
                events = self.core.events_after(after, self.batch)
                for event in events:
                    after = event.id
                    data = json.dumps(asdict(event), sort_keys=True)
                    yield f"id: {event.id}\ndata: {data}\n\n"
                now = self._monotonic()
                if events:
                    quiet_since = now
                elif now - quiet_since >= self.heartbeat_interval:
                    quiet_since = now
                    yield ": ping\n\n"
                if now - started >= self.lifetime:
                    return
                if len(events) < self.batch:
                    await self._sleep(self.poll_interval)
        finally:
            self.active -= 1
```

- [ ] **Step 5: Add the route, the wiring and the shutdown hook**

`stop_streams_first` patches the server instance (not a subclass) because `tests/test_serve.py` replaces `uvicorn.Server` with a fake that has no `shutdown`; the helper then does nothing.

`switchboard/src/switchboard/web/api.py`:

```diff
--- a/src/switchboard/web/api.py
+++ b/src/switchboard/web/api.py
@@ -4,7 +4,8 @@ from dataclasses import asdict
 from pathlib import Path
 from typing import Any, Literal
 
-from fastapi import APIRouter, Depends, HTTPException, Query
+from fastapi import APIRouter, Depends, Header, HTTPException, Query
+from fastapi.responses import StreamingResponse
 from pydantic import BaseModel, Field
 
 from switchboard.core import worktrees
@@ -36,6 +37,7 @@ from switchboard.web.models import (
     TaskOut,
 )
 from switchboard.web.signin import Auth, require_session
+from switchboard.web.stream import EventStreams
 
 PAGE_MAX = 200
 
@@ -79,13 +81,16 @@ def api_router(
     *,
     chat: Callable[[str], Awaitable[None]] | None = None,
     auth: Auth | None = None,
+    streams: EventStreams | None = None,
 ) -> APIRouter:
     """`chat` records a user_to_orch message and wakes the orchestrator; None
     when the orchestrator is off. `auth`: Google sign-in sessions (None: the
-    Tailscale header alone, laptop mode)."""
+    Tailscale header alone, laptop mode). `streams`: the live event stream's
+    limits (defaults when None)."""
     core = manager.core
     settings = manager.config.settings
     session = require_session(auth)
+    live = streams or EventStreams(core)
     router = APIRouter(
         dependencies=[
             Depends(require_login(settings)),
@@ -107,6 +112,25 @@ def api_router(
     async def me(email: str | None = Depends(session)) -> MeOut:
         return MeOut(email=email, auth_enabled=auth is not None)
 
+    @router.get(
+        "/events/stream",
+        response_class=StreamingResponse,
+        responses={200: {"content": {"text/event-stream": {}}}},
+    )
+    async def event_stream(
+        after: int | None = Query(default=None, ge=0),
+        last_event_id: str | None = Header(default=None),
+    ) -> StreamingResponse:
+        if live.full():
+            raise HTTPException(
+                503, "too many live streams", headers={"Retry-After": "5"}
+            )
+        return StreamingResponse(
+            live.stream(live.cursor(last_event_id, after)),
+            media_type="text/event-stream",
+            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
+        )
+
     @router.get("/inbox")
     async def inbox() -> InboxOut:
         return InboxOut(
```

`switchboard/src/switchboard/app.py`:

```diff
--- a/src/switchboard/app.py
+++ b/src/switchboard/app.py
@@ -32,6 +32,7 @@ from switchboard.web.api import api_router
 from switchboard.web.oidc import GOOGLE, OidcClient, OidcProvider
 from switchboard.web.pages import pages_router
 from switchboard.web.signin import Auth, auth_router
+from switchboard.web.stream import EventStreams
 
 TICK_SECONDS = 10
 log = logging.getLogger(__name__)
@@ -79,6 +80,7 @@ def build(
     telegram_min_interval: float = 1.0,
     oidc_provider: OidcProvider = GOOGLE,
     oidc_http: httpx.AsyncClient | None = None,
+    streams: EventStreams | None = None,
 ) -> tuple[FastAPI, RunManager]:
     """Wire the daemon. `oidc_provider`/`oidc_http` are the sign-in boundary
     (Google and a fresh client by default; a fake identity provider in tests)."""
@@ -137,6 +139,7 @@ def build(
             http=oidc_http,
         )
         auth = Auth(core, settings.auth, oidc)
+    live = streams or EventStreams(core)
 
     telegram: TelegramChannel | None = None
     if telegram_api is not None and settings.telegram_chat_id is not None:
@@ -213,6 +216,7 @@ def build(
         try:
             yield
         finally:
+            live.stop()
             for task in background:
                 await _stop(task)
             if orchestrator is not None:
@@ -227,10 +231,13 @@ def build(
                 await own_http.aclose()
 
     app = FastAPI(title="Switchboard", lifespan=lifespan)
-    app.include_router(api_router(manager, chat=chat, auth=auth), prefix="/api")
+    app.include_router(
+        api_router(manager, chat=chat, auth=auth, streams=live), prefix="/api"
+    )
     app.include_router(auth_router(auth, settings))
     app.include_router(pages_router(manager, auth=auth))
     app.state.telegram = telegram
     app.state.orchestrator = orchestrator
     app.state.auth = auth
+    app.state.streams = live
     return app, manager
```

`switchboard/src/switchboard/web/serve.py`:

```diff
--- a/src/switchboard/web/serve.py
+++ b/src/switchboard/web/serve.py
@@ -82,6 +82,28 @@ def quiet_http_loggers() -> None:
         logging.getLogger(name).setLevel(logging.WARNING)
 
 
+GRACEFUL_SHUTDOWN_SECONDS = 5
+
+
+def stop_streams_first(server: Any, app: Any) -> None:
+    """End the live event streams as soon as uvicorn starts shutting down.
+
+    uvicorn waits for open responses to finish before it runs the lifespan
+    shutdown, and an event stream never finishes on its own: without this a
+    restart would hang until GRACEFUL_SHUTDOWN_SECONDS (or systemd's kill).
+    """
+    original = getattr(server, "shutdown", None)
+    streams = getattr(getattr(app, "state", None), "streams", None)
+    if original is None or streams is None:
+        return
+
+    async def shutdown(sockets: list[socket.socket] | None = None) -> None:
+        streams.stop()
+        await original(sockets=sockets)
+
+    server.shutdown = shutdown
+
+
 def serve(
     app: Any, settings: Settings, *, sock: socket.socket | None = None
 ) -> None:
@@ -93,13 +115,24 @@ def serve(
     if settings.bind_socket is not None:
         if sock is None:
             sock = bind_unix_socket(settings.bind_socket)
-        config = uvicorn.Config(app)
+        config = uvicorn.Config(
+            app, timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS
+        )
         quiet_http_loggers()  # Config() just applied uvicorn's logging config
+        server = uvicorn.Server(config)
+        stop_streams_first(server, app)
         try:
-            uvicorn.Server(config).run(sockets=[sock])
+            server.run(sockets=[sock])
         finally:
             sock.close()
     else:
-        config = uvicorn.Config(app, host=settings.bind_host, port=settings.bind_port)
+        config = uvicorn.Config(
+            app,
+            host=settings.bind_host,
+            port=settings.bind_port,
+            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
+        )
         quiet_http_loggers()
-        uvicorn.Server(config).run()
+        server = uvicorn.Server(config)
+        stop_streams_first(server, app)
+        server.run()
```

- [ ] **Step 6: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_stream.py tests/test_serve.py`
Expected: `22 passed`.

Run: `uv run pytest -q && uv run ruff check .`
Expected: `572 passed, 2 skipped, 1 deselected` and `All checks passed!`

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/web/stream.py switchboard/src/switchboard/web/api.py \
  switchboard/src/switchboard/app.py switchboard/src/switchboard/web/serve.py \
  switchboard/tests/test_stream.py switchboard/tests/test_serve.py
git commit -m "feat(switchboard): server-sent event stream with resume, limits and clean shutdown

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 7: Web Push channel (VAPID), subscriptions API and `switchboard vapid-keys`

**Files:**
- Create: `switchboard/src/switchboard/channels/webpush.py`, `switchboard/tests/push_fakes.py`
- Modify: `switchboard/src/switchboard/web/models.py` (`PushInfoOut`), `switchboard/src/switchboard/web/api.py` (`push` parameter, `/api/push*` routes), `switchboard/src/switchboard/app.py` (key-pair check before the database, `PushNotifier` wiring, `push_http`/`push_allow_insecure`, send loop, `app.state.push`), `switchboard/src/switchboard/cli.py` (`vapid-keys`)
- Test: `switchboard/tests/test_webpush.py` (new)

**Interfaces:**
- Consumes: `PushConfig`, `vapid_key` in `build` (Task 1); `Core.save_push_subscription`, `push_subscriptions`, `delete_push_subscription`, `PushSubscription` (Task 2); `RunManager.listeners` (`Listener = Callable[[str, dict[str, Any]], Awaitable[None]]`; kinds `question {question_id}`, `task_start_failed {task_id, error}`, `run_idle`); `SentOut` (Task 5); `py_vapid.Vapid`, `http_ece.encrypt` (see "Library APIs used").
- Produces (channels/webpush.py): `TTL_SECONDS = 3600`, `RETRY_DELAYS = (1.0, 4.0)`, `MAX_SUBSCRIPTIONS = 10`, `TITLES` (kind → title); `public_key_of(vapid: Vapid) -> str`; `vapid_public_key(private_key: str) -> str` (ValueError if invalid); `generate_vapid_keys() -> tuple[str, str]` (private raw base64url, public base64url point); `validate_subscription(endpoint, p256dh, auth, *, allow_insecure=False) -> None` (ValueError); `Notification(title, body, url, tag)` with `payload() -> bytes`; `PushNotifier(core, *, private_key, public_key, subject, http: httpx.AsyncClient, allow_insecure=False, sleep=asyncio.sleep, retry_delays=RETRY_DELAYS)` with `public_key`, `allow_insecure`, `async listener(kind, data)` (never raises, only enqueues), `notify(notification)`, `describe(kind, data) -> Notification | None`, `async send_loop()`, `async flush()`, `async deliver(notification) -> dict[str, str]`, `async send_one(sub, payload) -> str` (`"sent"`, `"gone"`, `"failed"`).
- Produces (API): `PushInfoOut(enabled: bool, public_key: str | None, subscriptions: int)`; `GET /api/push`; `POST /api/push/subscriptions` (body = `PushSubscription.toJSON()`: `{endpoint, keys: {p256dh, auth}}`; 201; 409 when push is off or 10 are stored; 422 invalid); `POST /api/push/unsubscribe {endpoint}`; `POST /api/push/test` (202). `api_router(..., push: PushNotifier | None = None)`; `build(..., push_http: httpx.AsyncClient | None = None, push_allow_insecure: bool = False)`; `app.state.push`. `build` raises `RuntimeError` before the database exists when the private key is invalid or does not match `push.vapid_public_key`.
- Produces (CLI): `switchboard vapid-keys` (no `--config`) prints `SWITCHBOARD_VAPID_PRIVATE_KEY=<private>` and `vapid_public_key: <public>`.
- Produces (tests/push_fakes.py, reused by Task 15): `VAPID_PRIVATE`, `VAPID_PUBLIC` (a fixed test pair), `b64(raw) -> str`, `PushReceiver(endpoint)` with `subscription() -> dict` and `decrypt(body) -> dict`; `FakePushService(receivers)` with `statuses: list[int]`, `delivered`, `requests`, `client() -> httpx.AsyncClient` (checks every VAPID signature).

- [ ] **Step 1: Write down the failure modes**

They are the docstring of `tests/test_webpush.py` (six: question content in a notification; a push outage blocking or failing the question flow; gone subscriptions retried forever and 4xx retried pointlessly; a mismatched key pair noticed only when every push 403s; SSRF through internal or non-https endpoints and malformed keys; CSRF, push-off and unbounded subscriptions on the API).

- [ ] **Step 2: Write the push fakes and the failing tests**

`switchboard/tests/push_fakes.py` (new file):

```python
"""A browser's push subscription and a push service, for Web Push tests.

PushReceiver holds the keys a browser would generate (p256dh, auth) and
decrypts what the daemon sends; FakePushService answers like FCM/Mozilla
(scripted status codes) and checks the VAPID signature on every request.
"""

import base64
import json
import os
from typing import Any

import http_ece
import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid

# A fixed test key pair (`switchboard vapid-keys` output); never used anywhere
# but tests.
VAPID_PRIVATE = "wJFV_Ugymv9fIPrNDox1tFYN3y2gV5VMximPbMMJdcQ"
VAPID_PUBLIC = (
    "BEd8CdNDfNIft_lI4BtUxS6JB96XQBkKIO4be4KVkyBqLwSrSx0MctXP93DVYbdNdVpan9SXE3N"
    "d_YupO_4tmdQ"
)


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class PushReceiver:
    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.secret = os.urandom(16)

    def subscription(self) -> dict[str, Any]:
        """PushSubscription.toJSON() as the browser sends it."""
        point = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": b64(point), "auth": b64(self.secret)},
        }

    def decrypt(self, body: bytes) -> dict[str, Any]:
        plain = http_ece.decrypt(
            body, private_key=self.key, auth_secret=self.secret, version="aes128gcm"
        )
        return json.loads(plain)


class FakePushService:
    """httpx.MockTransport handler; `statuses` are answered in order, then 201."""

    def __init__(self, receivers: list[PushReceiver]) -> None:
        self.receivers = {r.endpoint: r for r in receivers}
        self.statuses: list[int] = []
        self.delivered: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        auth = request.headers["authorization"]
        assert Vapid.verify(auth), "bad VAPID signature"
        assert auth.split("k=", 1)[1] == VAPID_PUBLIC
        status = self.statuses.pop(0) if self.statuses else 201
        if status == 201:
            receiver = self.receivers.get(str(request.url))
            self.delivered.append(
                {
                    "endpoint": str(request.url),
                    "ttl": request.headers["ttl"],
                    "encoding": request.headers["content-encoding"],
                    "payload": receiver.decrypt(request.content) if receiver else None,
                }
            )
        return httpx.Response(status)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
```

`switchboard/tests/test_webpush.py` (new file):

```python
"""Web Push notifications (optional channel next to Telegram).

Failure modes pinned here:
1. A notification carries the question (tool input, command, decision text)
   instead of only its kind and the task title.
2. A push service outage blocks or fails the question flow: the listener
   sends inline, raises, or a 500 loses the notification without a retry.
3. A subscription the push service reports gone (404/410) is retried forever
   and makes every notification slower; a 400/403 (bad request, VAPID
   mismatch) is retried pointlessly.
4. The VAPID key in the config does not match the private key: every push is
   rejected (403) and nobody notices; caught at startup instead.
5. Subscriptions for internal or non-https URLs make the daemon POST into the
   tailnet or localhost (SSRF); malformed keys crash the sender later.
6. Subscribe/unsubscribe/test are reachable cross-site (CSRF) or without
   push configured; unbounded subscriptions.
"""

import asyncio

import anyio
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.channels.webpush import (
    MAX_SUBSCRIPTIONS,
    Notification,
    PushNotifier,
    generate_vapid_keys,
    validate_subscription,
    vapid_public_key,
)
from switchboard.cli import main
from switchboard.config import PushConfig
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from tests.push_fakes import (
    VAPID_PRIVATE,
    VAPID_PUBLIC,
    FakePushService,
    PushReceiver,
)

H = {"Tailscale-User-Login": "me@example.com"}
PHONE = "https://fcm.googleapis.com/fcm/send/phone"
LAPTOP = "https://updates.push.services.mozilla.com/wpush/v2/laptop"


async def no_sleep(_seconds: float) -> None:
    pass


@pytest.fixture
def push(harness):
    receivers = [PushReceiver(PHONE), PushReceiver(LAPTOP)]
    service = FakePushService(receivers)
    notifier = PushNotifier(
        harness.core, private_key=VAPID_PRIVATE, public_key=VAPID_PUBLIC,
        subject="mailto:me@example.com", http=service.client(), sleep=no_sleep,
    )  # fmt: skip
    for r in receivers:
        sub = r.subscription()
        harness.core.save_push_subscription(
            sub["endpoint"], sub["keys"]["p256dh"], sub["keys"]["auth"]
        )
    harness.manager.listeners.append(notifier.listener)
    harness.service, harness.notifier = service, notifier
    return harness


def test_keys_generate_and_round_trip():
    private, public = generate_vapid_keys()
    assert vapid_public_key(private) == public and len(public) == 87
    assert vapid_public_key(VAPID_PRIVATE) == VAPID_PUBLIC
    with pytest.raises(ValueError):
        vapid_public_key("not-a-key")


def test_cli_prints_a_key_pair(capsys):
    assert main(["vapid-keys"]) == 0
    out = capsys.readouterr().out
    private = out.split("SWITCHBOARD_VAPID_PRIVATE_KEY=")[1].split()[0]
    public = out.split("vapid_public_key: ")[1].split()[0]
    assert vapid_public_key(private) == public


async def test_a_question_notifies_every_subscription_with_only_a_title(push):
    task = push.core.create_task("Fix the README", "app")
    run = await push.manager.start_task(task.id)
    waiting = push.fake.ask(
        run.id, "permission", {"tool": "Bash", "input": {"command": "rm -rf /tmp/x"}}
    )
    while not push.core.pending_question_for(run.id):
        await asyncio.sleep(0.01)
    assert push.service.requests == []  # the listener only enqueued
    await push.notifier.flush()
    q = push.core.pending_question_for(run.id)
    assert [d["payload"] for d in push.service.delivered] == [
        {"title": "Permission needed", "body": "Fix the README",
         "url": f"/app/questions/{q.id}", "tag": q.id},
    ] * 2  # fmt: skip
    assert "rm -rf" not in str(push.service.delivered)
    assert {d["encoding"] for d in push.service.delivered} == {"aes128gcm"}
    await push.manager.answer(q.id, {"allow": True}, via="api")
    assert (await waiting) == {"allow": True}


async def test_failures_retry_gone_subscriptions_are_dropped(push):
    # phone: 500, 503, then accepted (three attempts); laptop: gone
    push.service.statuses = [500, 503, 201, 410]
    result = await push.notifier.deliver(Notification("T", "B", "/app/", "x"))
    assert sorted(result.values()) == ["gone", "sent"]
    assert [s.endpoint for s in push.core.push_subscriptions()] == [PHONE]
    push.service.statuses = [400]
    result = await push.notifier.deliver(Notification("T", "B", "/app/", "x"))
    assert list(result.values()) == ["failed"]
    assert len(push.service.requests) == 5  # the 400 was not retried


async def test_an_unreachable_push_service_never_breaks_a_question(push):
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("push service down")

    push.notifier.http = httpx.AsyncClient(transport=httpx.MockTransport(down))
    sender = asyncio.create_task(push.notifier.send_loop())
    task = push.core.create_task("T", "app")
    run = await push.manager.start_task(task.id)
    waiting = push.fake.ask(run.id, "decision", {"questions": []})
    while not push.core.pending_question_for(run.id):
        await asyncio.sleep(0.01)
    q = push.core.pending_question_for(run.id)
    await push.manager.answer(q.id, {"answers": {}}, via="api")
    assert (await waiting) == {"answers": {}}
    await push.notifier.listener("question", {"question_id": "q_missing"})
    sender.cancel()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://localhost/x",
        "https://user:pw@fcm.googleapis.com/x",
        "file:///etc/passwd",
        "https://" + "a" * 2050,
    ],
)
def test_subscriptions_must_be_public_https(endpoint):
    keys = PushReceiver(PHONE).subscription()["keys"]
    with pytest.raises(ValueError):
        validate_subscription(endpoint, keys["p256dh"], keys["auth"])


def test_subscription_keys_are_checked():
    keys = PushReceiver(PHONE).subscription()["keys"]
    validate_subscription(PHONE, keys["p256dh"], keys["auth"])
    for p256dh, auth in ((keys["p256dh"][:20], keys["auth"]),
                         (keys["p256dh"], keys["auth"] + "AAAA"),
                         ("!!!", keys["auth"])):  # fmt: skip
        with pytest.raises(ValueError):
            validate_subscription(PHONE, p256dh, auth)
    validate_subscription(
        "http://127.0.0.1:9/x", keys["p256dh"], keys["auth"], allow_insecure=True
    )


def test_api_subscribe_unsubscribe_and_limits(push):
    app = FastAPI()
    app.include_router(
        api_router(push.manager, push=push.notifier), prefix="/api"
    )
    client = TestClient(app)
    assert client.get("/api/push", headers=H).json() == {
        "enabled": True, "public_key": VAPID_PUBLIC, "subscriptions": 2
    }  # fmt: skip
    sub = PushReceiver("https://fcm.googleapis.com/fcm/send/new").subscription()
    cross = {**H, "Sec-Fetch-Site": "cross-site"}
    url = "/api/push/subscriptions"
    assert client.post(url, headers=cross, json=sub).status_code == 403
    assert client.post(url, headers=H, json=sub).json()["subscriptions"] == 3
    assert client.post(url, headers=H, json=sub).json()["subscriptions"] == 3
    bad = {**sub, "endpoint": "https://10.0.0.1/x"}
    assert client.post(url, headers=H, json=bad).status_code == 422
    for i in range(MAX_SUBSCRIPTIONS - 3):
        extra = PushReceiver(f"https://fcm.googleapis.com/fcm/send/{i}")
        client.post(url, headers=H, json=extra.subscription())
    over = PushReceiver("https://fcm.googleapis.com/fcm/send/over").subscription()
    assert client.post(url, headers=H, json=over).status_code == 409
    gone = client.post(
        "/api/push/unsubscribe", headers=H, json={"endpoint": sub["endpoint"]}
    )
    assert gone.json()["subscriptions"] == MAX_SUBSCRIPTIONS - 1
    assert client.post("/api/push/test", headers=H).status_code == 202
    anyio.run(push.notifier.flush)
    known = [d["payload"]["tag"] for d in push.service.delivered if d["payload"]]
    assert known == ["test", "test"]  # phone and laptop (the rest: fake ids)


def test_api_without_push_is_off(harness):
    app = FastAPI()
    app.include_router(api_router(harness.manager), prefix="/api")
    client = TestClient(app)
    assert client.get("/api/push", headers=H).json() == {
        "enabled": False, "public_key": None, "subscriptions": 0
    }  # fmt: skip
    sub = PushReceiver(PHONE).subscription()
    off = client.post("/api/push/subscriptions", headers=H, json=sub)
    assert off.status_code == 409


def test_startup_checks_the_key_pair(config):
    config.settings.push = PushConfig(
        vapid_public_key=VAPID_PUBLIC, subject="mailto:me@example.com"
    )
    other, _ = generate_vapid_keys()
    for key, message in ((other, "does not match"), ("garbage", "not valid")):
        with pytest.raises(RuntimeError, match=message):
            build(
                config, runtimes={"claude": FakeRuntime()},
                environ={"SWITCHBOARD_VAPID_PRIVATE_KEY": key},
            )  # fmt: skip
    assert not config.settings.db_path.exists()
    app, manager = build(
        config, runtimes={"claude": FakeRuntime()},
        environ={"SWITCHBOARD_VAPID_PRIVATE_KEY": VAPID_PRIVATE},
    )  # fmt: skip
    assert app.state.push.listener in manager.listeners
    with TestClient(app):
        pass
    manager.core.conn.close()
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_webpush.py`
Expected: `ModuleNotFoundError: No module named 'switchboard.channels.webpush'`.

- [ ] **Step 4: Implement the notifier**

`switchboard/src/switchboard/channels/webpush.py` (new file):

```python
"""Web Push: an optional notification channel next to Telegram.

A notification says only that something needs me (the question kind and the
task title) and links to the dashboard; the question itself never leaves the
daemon this way. Payloads are encrypted for each browser subscription
(RFC 8291, aes128gcm, via http_ece) and signed with VAPID (RFC 8292, via
py_vapid); delivery uses the daemon's httpx client.

Delivery never affects the question flow: the RunManager listener only
enqueues, a background loop sends, transient failures (429, 5xx, network) are
retried, and a subscription the push service reports gone (404/410) is
deleted.
"""

import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import http_ece
import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid

from switchboard.core.models import PushSubscription
from switchboard.core.service import Core

log = logging.getLogger(__name__)

TTL_SECONDS = 3600
VAPID_EXPIRY_SECONDS = 12 * 3600
RETRY_DELAYS = (1.0, 4.0)  # three attempts in all
MAX_SUBSCRIPTIONS = 10
MAX_ENDPOINT_LENGTH = 2048
TITLE_MAX = 80
TITLES = {
    "permission": "Permission needed",
    "approval": "Approval needed",
    "decision": "Decision needed",
    "routine": "Question",
    "failure": "Run failed",
}


def _b64decode(value: str) -> bytes:
    return base64.b64decode(
        value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
    )


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def public_key_of(vapid: Vapid) -> str:
    """The applicationServerKey browsers subscribe with (base64url point)."""
    raw = vapid.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return _b64encode(raw)


def vapid_public_key(private_key: str) -> str:
    """The public key for a raw base64url private key; ValueError if invalid."""
    try:
        return public_key_of(Vapid.from_string(private_key))
    except Exception as exc:
        raise ValueError("not a VAPID private key") from exc


def generate_vapid_keys() -> tuple[str, str]:
    """(private, public): the private key as raw base64url (32 bytes)."""
    vapid = Vapid()
    vapid.generate_keys()
    number = vapid.private_key.private_numbers().private_value
    return _b64encode(number.to_bytes(32, "big")), public_key_of(vapid)


def validate_subscription(
    endpoint: str, p256dh: str, auth: str, *, allow_insecure: bool = False
) -> None:
    """ValueError unless this looks like a browser push subscription.

    The daemon POSTs to the endpoint, so only public https URLs are accepted
    (no credentials, no IP literals or localhost) unless `allow_insecure`
    (tests with a local fake push service).
    """
    if len(endpoint) > MAX_ENDPOINT_LENGTH:
        raise ValueError("endpoint is too long")
    parts = urlsplit(endpoint)
    if parts.scheme != "https" and not (allow_insecure and parts.scheme == "http"):
        raise ValueError("endpoint must be an https URL")
    if not parts.hostname or parts.username or parts.password:
        raise ValueError("endpoint must name a host and carry no credentials")
    if not allow_insecure:
        try:
            ipaddress.ip_address(parts.hostname)
        except ValueError:
            pass
        else:
            raise ValueError("endpoint must not be an IP address")
        if parts.hostname == "localhost" or parts.hostname.endswith(".localhost"):
            raise ValueError("endpoint must not be localhost")
    try:
        key, secret = _b64decode(p256dh), _b64decode(auth)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("keys must be base64url") from exc
    if len(key) != 65 or key[0] != 4:
        raise ValueError("p256dh is not an uncompressed P-256 key")
    if len(secret) != 16:
        raise ValueError("auth must be 16 bytes")


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    url: str
    tag: str

    def payload(self) -> bytes:
        return json.dumps(
            {"title": self.title, "body": self.body, "url": self.url, "tag": self.tag},
            sort_keys=True,
        ).encode()


class PushNotifier:
    def __init__(
        self,
        core: Core,
        *,
        private_key: str,
        public_key: str,
        subject: str,
        http: httpx.AsyncClient,
        allow_insecure: bool = False,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        retry_delays: tuple[float, ...] = RETRY_DELAYS,
    ) -> None:
        self.core = core
        self._vapid = Vapid.from_string(private_key)
        if public_key_of(self._vapid) != public_key:
            raise ValueError("vapid_public_key does not match the private key")
        self.public_key = public_key
        self.subject = subject
        self.http = http
        self.allow_insecure = allow_insecure
        self._sleep = sleep
        self.retry_delays = retry_delays
        self._queue: asyncio.Queue[Notification] = asyncio.Queue()

    # --- inputs ----------------------------------------------------------

    async def listener(self, kind: str, data: dict[str, Any]) -> None:
        """RunManager listener: never raises, never sends inline."""
        try:
            notification = self.describe(kind, data)
        except Exception:
            log.exception("could not describe a %s event for push", kind)
            return
        if notification is not None:
            self._queue.put_nowait(notification)

    def notify(self, notification: Notification) -> None:
        self._queue.put_nowait(notification)

    def describe(self, kind: str, data: dict[str, Any]) -> Notification | None:
        if kind == "question":
            q = self.core.get_question(data["question_id"])
            task = self.core.get_task(self.core.get_run(q.run_id).task_id)
            return Notification(
                title=TITLES.get(q.kind, "Question"),
                body=task.title[:TITLE_MAX],
                url=f"/app/questions/{q.id}",
                tag=q.id,
            )
        if kind == "task_start_failed":
            task = self.core.get_task(data["task_id"])
            return Notification(
                title="Task could not start",
                body=task.title[:TITLE_MAX],
                url=f"/app/tasks/{task.id}",
                tag=task.id,
            )
        return None

    # --- delivery ----------------------------------------------------------

    async def send_loop(self) -> None:
        while True:
            notification = await self._queue.get()
            try:
                await self.deliver(notification)
            except Exception:
                log.exception("push delivery failed")

    async def flush(self) -> None:
        """Deliver everything queued right now (tests)."""
        while not self._queue.empty():
            await self.deliver(self._queue.get_nowait())

    async def deliver(self, notification: Notification) -> dict[str, str]:
        """Send to every subscription; {subscription id: outcome}."""
        payload = notification.payload()
        return {
            sub.id: await self.send_one(sub, payload)
            for sub in self.core.push_subscriptions()
        }

    async def send_one(self, sub: PushSubscription, payload: bytes) -> str:
        """"sent", "gone" (subscription deleted) or "failed"."""
        delays = (0.0, *self.retry_delays)
        for attempt, delay in enumerate(delays, start=1):
            if delay:
                await self._sleep(delay)
            try:
                response = await self.http.post(
                    sub.endpoint,
                    content=self._encrypt(sub, payload),
                    headers=self._headers(sub.endpoint),
                    timeout=10.0,
                )
            except httpx.HTTPError as exc:
                log.warning("push to %s failed (attempt %d): %r", sub.id, attempt, exc)
                continue
            status = response.status_code
            if status in (200, 201, 202):
                return "sent"
            if status in (404, 410):
                self.core.delete_push_subscription(sub.endpoint, reason="gone")
                return "gone"
            if status != 429 and status < 500:
                log.error("push service refused %s with HTTP %d", sub.id, status)
                return "failed"
            log.warning("push to %s got HTTP %d (attempt %d)", sub.id, status, attempt)
        return "failed"

    def _encrypt(self, sub: PushSubscription, payload: bytes) -> bytes:
        return http_ece.encrypt(
            payload,
            private_key=ec.generate_private_key(ec.SECP256R1()),
            dh=_b64decode(sub.p256dh),
            auth_secret=_b64decode(sub.auth),
            version="aes128gcm",
        )

    def _headers(self, endpoint: str) -> dict[str, str]:
        parts = urlsplit(endpoint)
        claims = {
            "sub": self.subject,
            "aud": f"{parts.scheme}://{parts.netloc}",
            "exp": int(time.time()) + VAPID_EXPIRY_SECONDS,
        }
        return {
            **self._vapid.sign(claims),
            "TTL": str(TTL_SECONDS),
            "Urgency": "high",
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
        }
```

- [ ] **Step 5: Add the API, the wiring and the CLI command**

`switchboard/src/switchboard/web/models.py`:

```diff
--- a/src/switchboard/web/models.py
+++ b/src/switchboard/web/models.py
@@ -154,3 +154,9 @@ class RepoOut(BaseModel):
 
 class QueueOut(BaseModel):
     queue: list[TaskOut]
+
+
+class PushInfoOut(BaseModel):
+    enabled: bool
+    public_key: str | None  # applicationServerKey for PushManager.subscribe
+    subscriptions: int
```

`switchboard/src/switchboard/web/api.py`:

```diff
--- a/src/switchboard/web/api.py
+++ b/src/switchboard/web/api.py
@@ -8,6 +8,12 @@ from fastapi import APIRouter, Depends, Header, HTTPException, Query
 from fastapi.responses import StreamingResponse
 from pydantic import BaseModel, Field
 
+from switchboard.channels.webpush import (
+    MAX_SUBSCRIPTIONS,
+    Notification,
+    PushNotifier,
+    validate_subscription,
+)
 from switchboard.core import worktrees
 from switchboard.core.models import ACTIVE_RUN_STATUSES, Event
 from switchboard.core.runs import RunClosed, RunManager
@@ -27,6 +33,7 @@ from switchboard.web.models import (
     MeOut,
     MessageOut,
     OverviewOut,
+    PushInfoOut,
     QuestionOut,
     QueueOut,
     RepoOut,
@@ -72,6 +79,22 @@ class ReorderBody(BaseModel):
     task_ids: list[str] = Field(max_length=500)
 
 
+class PushKeys(BaseModel):
+    p256dh: str = Field(max_length=200)
+    auth: str = Field(max_length=100)
+
+
+class PushSubscriptionIn(BaseModel):
+    """PushSubscription.toJSON() from the browser."""
+
+    endpoint: str = Field(max_length=2048)
+    keys: PushKeys
+
+
+class PushEndpointIn(BaseModel):
+    endpoint: str = Field(max_length=2048)
+
+
 def event_out(event: Event) -> EventOut:
     return EventOut(**asdict(event))
 
@@ -82,11 +105,12 @@ def api_router(
     chat: Callable[[str], Awaitable[None]] | None = None,
     auth: Auth | None = None,
     streams: EventStreams | None = None,
+    push: PushNotifier | None = None,
 ) -> APIRouter:
     """`chat` records a user_to_orch message and wakes the orchestrator; None
     when the orchestrator is off. `auth`: Google sign-in sessions (None: the
     Tailscale header alone, laptop mode). `streams`: the live event stream's
-    limits (defaults when None)."""
+    limits (defaults when None). `push`: Web Push (None: not configured)."""
     core = manager.core
     settings = manager.config.settings
     session = require_session(auth)
@@ -342,6 +366,53 @@ def api_router(
             active_runs=len(core.list_runs(statuses=ACTIVE_RUN_STATUSES)),
         )
 
+    def push_info() -> PushInfoOut:
+        return PushInfoOut(
+            enabled=push is not None,
+            public_key=push.public_key if push else None,
+            subscriptions=len(core.push_subscriptions()),
+        )
+
+    def push_on() -> PushNotifier:
+        if push is None:
+            raise HTTPException(409, "push notifications are not configured")
+        return push
+
+    @router.get("/push")
+    async def push_status() -> PushInfoOut:
+        return push_info()
+
+    @router.post("/push/subscriptions", status_code=201)
+    async def push_subscribe(body: PushSubscriptionIn) -> PushInfoOut:
+        notifier = push_on()
+        try:
+            validate_subscription(
+                body.endpoint, body.keys.p256dh, body.keys.auth,
+                allow_insecure=notifier.allow_insecure,
+            )  # fmt: skip
+        except ValueError as exc:
+            raise HTTPException(422, str(exc)) from exc
+        known = {s.endpoint for s in core.push_subscriptions()}
+        if body.endpoint not in known and len(known) >= MAX_SUBSCRIPTIONS:
+            raise HTTPException(409, "too many push subscriptions; remove one")
+        core.save_push_subscription(body.endpoint, body.keys.p256dh, body.keys.auth)
+        return push_info()
+
+    @router.post("/push/unsubscribe")
+    async def push_unsubscribe(body: PushEndpointIn) -> PushInfoOut:
+        core.delete_push_subscription(body.endpoint, reason="user")
+        return push_info()
+
+    @router.post("/push/test", status_code=202)
+    async def push_test() -> SentOut:
+        push_on().notify(
+            Notification(
+                title="Switchboard", body="Notifications work.", url="/app/",
+                tag="test",
+            )
+        )  # fmt: skip
+        return SentOut(status="queued")
+
     @router.get("/repos")
     async def repos() -> list[RepoOut]:
         return [
```

`switchboard/src/switchboard/app.py`:

```diff
--- a/src/switchboard/app.py
+++ b/src/switchboard/app.py
@@ -10,6 +10,7 @@ from fastapi import FastAPI
 
 from switchboard.channels.telegram import TelegramChannel
 from switchboard.channels.telegram_api import TelegramApi
+from switchboard.channels.webpush import PushNotifier, vapid_public_key
 from switchboard.config import (
     GOOGLE_CLIENT_SECRET_ENV,
     TELEGRAM_TOKEN_ENV,
@@ -81,9 +82,13 @@ def build(
     oidc_provider: OidcProvider = GOOGLE,
     oidc_http: httpx.AsyncClient | None = None,
     streams: EventStreams | None = None,
+    push_http: httpx.AsyncClient | None = None,
+    push_allow_insecure: bool = False,
 ) -> tuple[FastAPI, RunManager]:
     """Wire the daemon. `oidc_provider`/`oidc_http` are the sign-in boundary
-    (Google and a fresh client by default; a fake identity provider in tests)."""
+    (Google and a fresh client by default; a fake identity provider in tests),
+    `push_http` the Web Push one (`push_allow_insecure`: a local fake push
+    service over http)."""
     settings = config.settings
     env = os.environ if environ is None else environ
     # Taken out of the environment before any runtime or orchestrator brain
@@ -91,8 +96,19 @@ def build(
     token = pop_telegram_token(env)
     google_secret = pop_secret(env, GOOGLE_CLIENT_SECRET_ENV)
     vapid_key = pop_secret(env, VAPID_PRIVATE_KEY_ENV)
-    if settings.push is not None and vapid_key is None:
-        raise RuntimeError(f"push is configured but {VAPID_PRIVATE_KEY_ENV} is empty")
+    if settings.push is not None:
+        if vapid_key is None:
+            raise RuntimeError(
+                f"push is configured but {VAPID_PRIVATE_KEY_ENV} is empty"
+            )
+        try:
+            derived = vapid_public_key(vapid_key)
+        except ValueError as exc:
+            raise RuntimeError(f"{VAPID_PRIVATE_KEY_ENV} is not valid") from exc
+        if derived != settings.push.vapid_public_key:
+            raise RuntimeError(
+                f"push.vapid_public_key does not match {VAPID_PRIVATE_KEY_ENV}"
+            )
     if settings.auth is None:
         if settings.bind_socket is not None:
             raise RuntimeError(
@@ -141,6 +157,20 @@ def build(
         auth = Auth(core, settings.auth, oidc)
     live = streams or EventStreams(core)
 
+    push: PushNotifier | None = None
+    own_push_http: httpx.AsyncClient | None = None
+    if settings.push is not None and vapid_key is not None:
+        if push_http is None:
+            push_http = own_push_http = httpx.AsyncClient()
+        push = PushNotifier(
+            core,
+            private_key=vapid_key,
+            public_key=settings.push.vapid_public_key,
+            subject=settings.push.subject,
+            http=push_http,
+            allow_insecure=push_allow_insecure,
+        )
+
     telegram: TelegramChannel | None = None
     if telegram_api is not None and settings.telegram_chat_id is not None:
         telegram = TelegramChannel(
@@ -151,6 +181,8 @@ def build(
             min_interval=telegram_min_interval,
         )
         manager.listeners.append(telegram.listener)
+    if push is not None:
+        manager.listeners.append(push.listener)
 
     async def send_to_user(text: str) -> None:
         if telegram is not None:
@@ -213,6 +245,8 @@ def build(
             background.append(asyncio.create_task(telegram.poll_loop()))
         if orchestrator is not None:
             background.append(asyncio.create_task(orchestrator.run_forever()))
+        if push is not None:
+            background.append(asyncio.create_task(push.send_loop()))
         try:
             yield
         finally:
@@ -227,12 +261,14 @@ def build(
                     await telegram_api.close()
                 except Exception:
                     log.exception("closing the Telegram client failed")
-            if own_http is not None:
-                await own_http.aclose()
+            for client in (own_http, own_push_http):
+                if client is not None:
+                    await client.aclose()
 
     app = FastAPI(title="Switchboard", lifespan=lifespan)
     app.include_router(
-        api_router(manager, chat=chat, auth=auth, streams=live), prefix="/api"
+        api_router(manager, chat=chat, auth=auth, streams=live, push=push),
+        prefix="/api",
     )
     app.include_router(auth_router(auth, settings))
     app.include_router(pages_router(manager, auth=auth))
@@ -240,4 +276,5 @@ def build(
     app.state.orchestrator = orchestrator
     app.state.auth = auth
     app.state.streams = live
+    app.state.push = push
     return app, manager
```

`switchboard/src/switchboard/cli.py`:

```diff
--- a/src/switchboard/cli.py
+++ b/src/switchboard/cli.py
@@ -32,7 +32,19 @@ def main(argv: list[str] | None = None) -> int:
     doctor_cmd.add_argument("--env-file", type=Path, default=None)
     doctor_cmd.add_argument("--daemon-user", default="switchboard")
     doctor_cmd.add_argument("--python", default="/usr/bin/python3")
+    sub.add_parser("vapid-keys", help="generate a Web Push (VAPID) key pair")
     args = parser.parse_args(argv)
+
+    if args.command == "vapid-keys":
+        from switchboard.channels.webpush import generate_vapid_keys
+
+        private, public = generate_vapid_keys()
+        print("# /etc/switchboard/env (keep secret):")
+        print(f"SWITCHBOARD_VAPID_PRIVATE_KEY={private}")
+        print("# switchboard.yaml, under push:")
+        print(f"vapid_public_key: {public}")
+        return 0
+
     config = load_config(args.config)
 
     if args.command == "serve":
```

- [ ] **Step 6: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_webpush.py`
Expected: `16 passed`.

Run: `uv run pytest -q && uv run ruff check . && uv run switchboard vapid-keys`
Expected: `588 passed, 2 skipped, 1 deselected`, `All checks passed!`, then four lines: `# /etc/switchboard/env (keep secret):`, `SWITCHBOARD_VAPID_PRIVATE_KEY=<43 characters>`, `# switchboard.yaml, under push:`, `vapid_public_key: <87 characters starting with B>`.

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/channels/webpush.py switchboard/src/switchboard/web/models.py \
  switchboard/src/switchboard/web/api.py switchboard/src/switchboard/app.py \
  switchboard/src/switchboard/cli.py switchboard/tests/push_fakes.py switchboard/tests/test_webpush.py
git commit -m "feat(switchboard): optional Web Push channel with VAPID, subscriptions API and vapid-keys

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 8: Serving the dashboard under `/app/`, the `/` redirect, and the committed OpenAPI schema

**Files:**
- Create: `switchboard/src/switchboard/web/dashboard.py`, `switchboard/src/switchboard/openapi.py`, `switchboard/web-ui/openapi.json` (generated)
- Modify: `switchboard/src/switchboard/web/pages.py` (`dashboard` flag, `/` redirect, `/inbox`), `switchboard/src/switchboard/app.py` (dashboard router when built, `app.state.dashboard`), `switchboard/src/switchboard/cli.py` (`openapi`), `switchboard/tests/conftest.py` (`dashboard_dir`), `switchboard/tests/test_pages.py` (route set)
- Test: `switchboard/tests/test_dashboard.py` (new), `switchboard/tests/test_openapi.py` (new)

**Interfaces:**
- Consumes: `Settings.dashboard_path` (Task 1); `require_login`; `require_session(auth, redirect=True)` and `Auth` (Task 4); `build(config, runtimes={}, environ={})`; every `/api` and `/auth` route of Tasks 4–7 (the schema snapshot must come after them).
- Produces (web/dashboard.py): `IMMUTABLE = "public, max-age=31536000, immutable"`, `REVALIDATE = "no-cache"`; `dashboard_built(dist: Path) -> bool` (`index.html` exists); `dashboard_router(dist: Path, settings: Settings, auth: Auth | None) -> APIRouter` (`GET /app` → 308 `/app/`; `GET /app/{path:path}`: a file inside dist (not `index.html`) with the Tailscale header only — `assets/*` immutable, the rest revalidated; a missing name with a dot → 404; anything else → `index.html` after the page session check). Not in the OpenAPI schema.
- Produces (pages.py): `pages_router(manager, *, auth=None, dashboard: bool = False)`; `GET /` → 303 `/app/` when `dashboard`, else the inbox; `GET /inbox` always the M1 inbox. `app.state.dashboard: bool`.
- Produces (openapi.py): `SCHEMA_PATH` (`<switchboard>/web-ui/openapi.json`), `export_schema() -> dict[str, Any]` (builds the app on a temp config; no server, no lifespan), `render_schema() -> str` (`json.dumps(indent=2, sort_keys=True) + "\n"`). CLI: `switchboard openapi [--out FILE]` (no `--config`).
- Produces (tests): `conftest.config` sets `dashboard_dir=tmp_path / "no-dashboard"` so a local `npm run build` never changes what tests see at `/`.

- [ ] **Step 1: Write down the failure modes**

They are the docstrings of `tests/test_dashboard.py` (five: shell served on one lock or build files needing a session; traversal and symlinks; a missing script answered with `index.html`; wrong cache headers; `/` not switching or the M1 pages disappearing) and `tests/test_openapi.py` (a backend change that does not regenerate the schema silently breaks the dashboard).

- [ ] **Step 2: Write the failing tests**

`switchboard/tests/test_dashboard.py` (new file):

```python
"""Serving the built dashboard on the daemon's origin.

Failure modes pinned here:
1. The app shell is served without a session when sign-in is configured
   (the dashboard behind one lock), or build files need a session (the
   browser fetches the PWA manifest without cookies: install breaks).
2. Path traversal or a symlink in dist serves files outside it.
3. A missing script is answered with index.html (the browser runs HTML as
   JavaScript and the page dies with a syntax error) instead of a 404.
4. Unhashed files (index.html, sw.js) are cached for a year, so updates never
   reach the phone; hashed assets are not cached at all.
5. `/` keeps showing the M1 inbox after the dashboard is built, or the M1
   pages disappear (the phone fallback).
"""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import AuthConfig
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.signin import SESSION_COOKIE, hash_token

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def dist(tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>shell</title>")
    (root / "assets" / "index-abc123.js").write_text("console.log(1)")
    (root / "sw.js").write_text("self.addEventListener('fetch', () => {})")
    (root / "manifest.webmanifest").write_text("{}")
    (tmp_path / "secret.txt").write_text("database password")
    (root / "leak.txt").symlink_to(tmp_path / "secret.txt")
    return root


def app_with(config, dist, *, auth: bool):
    config.settings.dashboard_dir = dist
    environ = {}
    if auth:
        config.settings.auth = AuthConfig(
            google_client_id="cid", allowed_emails=["me@example.com"]
        )
        environ = {"SWITCHBOARD_GOOGLE_CLIENT_SECRET": "s"}
    return build(config, runtimes={"claude": FakeRuntime()}, environ=environ)


def test_shell_needs_a_session_build_files_do_not(config, dist):
    app, manager = app_with(config, dist, auth=True)
    client = TestClient(app, base_url="https://box.ts.net")
    shell = client.get("/app/runs/r_1?tab=files", headers=H, follow_redirects=False)
    assert shell.status_code == 303
    assert shell.headers["location"] == (
        "/auth/login?next=%2Fapp%2Fruns%2Fr_1%3Ftab%3Dfiles"
    )
    for path in ("/app/assets/index-abc123.js", "/app/manifest.webmanifest",
                 "/app/sw.js"):  # fmt: skip
        assert client.get(path, headers=H).status_code == 200, path
        assert client.get(path).status_code == 403, path
    expires = manager.core.clock() + timedelta(days=1)
    manager.core.create_session(hash_token("tok"), "me@example.com", expires)
    client.cookies.set(SESSION_COOKIE, "tok", domain="box.ts.net")
    for path in ("/app/", "/app/runs/r_1", "/app/questions/q_1"):
        page = client.get(path, headers=H)
        assert page.status_code == 200 and "<title>shell</title>" in page.text
        assert page.headers["cache-control"] == "no-cache"
    manager.core.conn.close()


def test_files_outside_dist_and_missing_files_are_404(config, dist):
    app, manager = app_with(config, dist, auth=False)
    client = TestClient(app)
    for path in ("/app/leak.txt", "/app/%2e%2e/secret.txt",
                 "/app/assets/%2e%2e/%2e%2e/secret.txt", "/app/assets/missing.js",
                 "/app/favicon.ico"):  # fmt: skip
        r = client.get(path, headers=H)
        assert r.status_code == 404, path
        assert "database password" not in r.text
    manager.core.conn.close()


def test_cache_headers(config, dist):
    app, manager = app_with(config, dist, auth=False)
    client = TestClient(app)
    asset = client.get("/app/assets/index-abc123.js", headers=H)
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get("/app/sw.js", headers=H).headers["cache-control"] == "no-cache"
    assert client.get("/app", headers=H, follow_redirects=False).headers[
        "location"
    ] == "/app/"
    manager.core.conn.close()


def test_root_opens_the_dashboard_and_m1_pages_stay(config, dist):
    app, manager = app_with(config, dist, auth=False)
    client = TestClient(app)
    root = client.get("/", headers=H, follow_redirects=False)
    assert root.status_code == 303 and root.headers["location"] == "/app/"
    inbox = client.get("/inbox", headers=H)
    assert inbox.status_code == 200 and "Waiting on you" in inbox.text
    manager.core.conn.close()


def test_without_a_build_root_is_the_m1_inbox(config, tmp_path):
    app, manager = app_with(config, tmp_path / "missing", auth=False)
    client = TestClient(app)
    assert client.get("/", headers=H).status_code == 200
    assert client.get("/app/", headers=H).status_code == 404
    assert app.state.dashboard is False
    manager.core.conn.close()
```

`switchboard/tests/test_openapi.py` (new file):

```python
"""The committed OpenAPI schema (web-ui/openapi.json) matches the code.

The dashboard's TypeScript client is generated from that file. If an API
change does not regenerate it, this test fails, so a backend change cannot
silently break the UI. Fix: `uv run switchboard openapi --out
web-ui/openapi.json`, then `cd web-ui && npm run gen:api` and `npm run check`.
"""

from switchboard.cli import main
from switchboard.openapi import SCHEMA_PATH, export_schema, render_schema


def test_committed_schema_is_current() -> None:
    assert SCHEMA_PATH.is_file(), f"missing {SCHEMA_PATH}"
    assert SCHEMA_PATH.read_text() == render_schema(), (
        "web-ui/openapi.json is stale: run `uv run switchboard openapi --out "
        "web-ui/openapi.json` and `cd web-ui && npm run gen:api`"
    )


def test_schema_covers_the_dashboard_api_but_not_pages() -> None:
    paths = export_schema()["paths"]
    assert "/api/overview" in paths and "/api/events/stream" in paths
    assert "/auth/logout" in paths
    assert not [p for p in paths if p.startswith(("/q/", "/run/", "/app", "/new"))]
    assert "/" not in paths and "/auth/login" not in paths


def test_cli_writes_the_schema(tmp_path, capsys) -> None:
    out = tmp_path / "openapi.json"
    assert main(["openapi", "--out", str(out)]) == 0
    assert out.read_text() == render_schema()
    assert main(["openapi"]) == 0
    assert capsys.readouterr().out == render_schema()
```

`switchboard/tests/conftest.py`:

```diff
--- a/tests/conftest.py
+++ b/tests/conftest.py
@@ -20,6 +20,9 @@ def config(tmp_path: Path) -> Config:
             worktree_root=tmp_path / "worktrees",
             tailscale_login="me@example.com",
             max_concurrent_runs=2,
+            # Never the checkout's web-ui/dist: a local dashboard build must
+            # not change what `/` serves in tests.
+            dashboard_dir=tmp_path / "no-dashboard",
         ),
         accounts=[
             AccountConfig(
```

`switchboard/tests/test_pages.py`:

```diff
--- a/tests/test_pages.py
+++ b/tests/test_pages.py
@@ -114,6 +114,7 @@ def test_every_route_is_async_and_expected_routes_exist(env):
     seen = {(m, r.path) for r in routes for m in r.methods}
     assert seen == {
         ("GET", "/"),
+        ("GET", "/inbox"),
         ("GET", "/q/{question_id}"),
         ("POST", "/q/{question_id}"),
         ("GET", "/run/{run_id}"),
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_dashboard.py tests/test_openapi.py tests/test_pages.py`
Expected: `ModuleNotFoundError: No module named 'switchboard.openapi'`. Without `test_openapi.py`, `uv run pytest -q tests/test_dashboard.py tests/test_pages.py` shows `5 failed, 18 passed`: `assert 404 == 303` (no `/app/` route), `assert (200 == 303)` (`/` is still the inbox), `KeyError: 'cache-control'`, `'State' object has no attribute 'dashboard'`, and the route set missing `('GET', '/inbox')`.

- [ ] **Step 4: Implement the dashboard serving**

`switchboard/src/switchboard/web/dashboard.py` (new file):

```python
"""Serve the built dashboard (web-ui/dist) under /app/ on the API's origin.

Build artifacts (scripts, styles, icons, the manifest, the service worker)
need only the Tailscale header: they contain no data, and browsers fetch the
manifest without cookies. The app shell (index.html, the answer for any
/app/* route) needs a session too, like the API. Paths are resolved inside
dist; anything that escapes it (`..`, a symlink) is a 404.
"""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from switchboard.config import Settings
from switchboard.web.auth import require_login
from switchboard.web.signin import Auth, require_session

# Vite fingerprints everything under assets/: cache it for good. Everything
# else (index.html, sw.js, the manifest) must be revalidated, or an update
# never reaches the phone.
IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"


def dashboard_built(dist: Path) -> bool:
    return (dist / "index.html").is_file()


def _inside(root: Path, path: str) -> Path | None:
    candidate = (root / path).resolve()
    if candidate != root and root in candidate.parents and candidate.is_file():
        return candidate
    return None


def dashboard_router(dist: Path, settings: Settings, auth: Auth | None) -> APIRouter:
    root = dist.resolve()
    shell_session = require_session(auth, redirect=True)
    router = APIRouter(
        include_in_schema=False, dependencies=[Depends(require_login(settings))]
    )

    @router.get("/app")
    async def app_root() -> RedirectResponse:
        return RedirectResponse("/app/", status_code=308)

    @router.get("/app/{path:path}")
    async def app_file(path: str, request: Request) -> FileResponse:
        file = _inside(root, path) if path else None
        if file is not None and file.name != "index.html":
            cache = IMMUTABLE if path.startswith("assets/") else REVALIDATE
            return FileResponse(file, headers={"Cache-Control": cache})
        if file is None and "." in path.rsplit("/", 1)[-1]:
            raise HTTPException(404, "not found")  # a missing file, not a route
        await shell_session(request)
        return FileResponse(root / "index.html", headers={"Cache-Control": REVALIDATE})

    return router
```

`switchboard/src/switchboard/web/pages.py`:

```diff
--- a/src/switchboard/web/pages.py
+++ b/src/switchboard/web/pages.py
@@ -17,9 +17,12 @@ from switchboard.web.signin import Auth, require_session
 TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
 
 
-def pages_router(manager: RunManager, *, auth: Auth | None = None) -> APIRouter:
+def pages_router(
+    manager: RunManager, *, auth: Auth | None = None, dashboard: bool = False
+) -> APIRouter:
     """The M1 server-rendered pages (the phone fallback): both locks, like the
-    API; without a session they send the browser to sign in."""
+    API; without a session they send the browser to sign in. With the
+    dashboard built, `/` opens it and the M1 inbox stays at /inbox."""
     core = manager.core
     router = APIRouter(
         include_in_schema=False,
@@ -43,8 +46,7 @@ def pages_router(manager: RunManager, *, auth: Auth | None = None) -> APIRouter:
 
     # Every route is async so sqlite work stays on the event loop thread.
 
-    @router.get("/", response_class=HTMLResponse)
-    async def inbox(request: Request) -> HTMLResponse:
+    def inbox_page(request: Request) -> HTMLResponse:
         return render(
             request,
             "inbox.html",
@@ -53,6 +55,16 @@ def pages_router(manager: RunManager, *, auth: Auth | None = None) -> APIRouter:
             tasks=core.list_tasks()[:30],
         )
 
+    @router.get("/", response_model=None)
+    async def home(request: Request) -> HTMLResponse | RedirectResponse:
+        if dashboard:
+            return RedirectResponse("/app/", status_code=303)
+        return inbox_page(request)
+
+    @router.get("/inbox", response_class=HTMLResponse)
+    async def inbox(request: Request) -> HTMLResponse:
+        return inbox_page(request)
+
     def question_page(
         request: Request, q: Any, status: int = 200, error: str | None = None
     ) -> HTMLResponse:
```

`switchboard/src/switchboard/app.py`:

```diff
--- a/src/switchboard/app.py
+++ b/src/switchboard/app.py
@@ -30,6 +30,7 @@ from switchboard.orchestrator.tools import (
     build_server,
 )
 from switchboard.web.api import api_router
+from switchboard.web.dashboard import dashboard_built, dashboard_router
 from switchboard.web.oidc import GOOGLE, OidcClient, OidcProvider
 from switchboard.web.pages import pages_router
 from switchboard.web.signin import Auth, auth_router
@@ -271,10 +272,17 @@ def build(
         prefix="/api",
     )
     app.include_router(auth_router(auth, settings))
-    app.include_router(pages_router(manager, auth=auth))
+    dist = settings.dashboard_path
+    built = dashboard_built(dist)
+    if built:
+        app.include_router(dashboard_router(dist, settings, auth))
+    else:
+        log.info("no dashboard build at %s; / serves the M1 pages", dist)
+    app.include_router(pages_router(manager, auth=auth, dashboard=built))
     app.state.telegram = telegram
     app.state.orchestrator = orchestrator
     app.state.auth = auth
     app.state.streams = live
     app.state.push = push
+    app.state.dashboard = built
     return app, manager
```

- [ ] **Step 5: Implement the schema export and commit its output**

`switchboard/src/switchboard/openapi.py` (new file):

```python
"""The API's OpenAPI schema, exported without running a server.

The dashboard's TypeScript types are generated from the committed
web-ui/openapi.json (`npm run gen:api`); tests/test_openapi.py fails when
that file no longer matches the code, so an API change cannot silently break
the dashboard.
"""

import json
import logging
import tempfile
from pathlib import Path
from typing import Any

from switchboard.config import Config, Settings

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "web-ui" / "openapi.json"


def export_schema() -> dict[str, Any]:
    from switchboard.app import build

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = Config(
            settings=Settings(
                db_path=root / "schema.db",
                worktree_root=root / "worktrees",
                tailscale_login="schema@example.com",
                dashboard_dir=root / "no-dashboard",
            ),
            accounts=[],
            repos=[],
        )
        app_log = logging.getLogger("switchboard.app")
        level = app_log.level
        app_log.setLevel(logging.ERROR)  # no "auth is not configured" noise
        try:
            app, manager = build(config, runtimes={}, environ={})
        finally:
            app_log.setLevel(level)
        try:
            return app.openapi()
        finally:
            manager.core.conn.close()


def render_schema() -> str:
    return json.dumps(export_schema(), indent=2, sort_keys=True) + "\n"
```

`switchboard/src/switchboard/cli.py`:

```diff
--- a/src/switchboard/cli.py
+++ b/src/switchboard/cli.py
@@ -33,8 +33,20 @@ def main(argv: list[str] | None = None) -> int:
     doctor_cmd.add_argument("--daemon-user", default="switchboard")
     doctor_cmd.add_argument("--python", default="/usr/bin/python3")
     sub.add_parser("vapid-keys", help="generate a Web Push (VAPID) key pair")
+    openapi_cmd = sub.add_parser("openapi", help="print the API's OpenAPI schema")
+    openapi_cmd.add_argument("--out", type=Path, default=None)
     args = parser.parse_args(argv)
 
+    if args.command == "openapi":
+        from switchboard.openapi import render_schema
+
+        text = render_schema()
+        if args.out is None:
+            print(text, end="")
+        else:
+            args.out.write_text(text)
+        return 0
+
     if args.command == "vapid-keys":
         from switchboard.channels.webpush import generate_vapid_keys
```

Run: `cd switchboard && mkdir -p web-ui && uv run switchboard openapi --out web-ui/openapi.json && uv run switchboard openapi | diff - web-ui/openapi.json && echo deterministic`
Expected: `deterministic`; `web-ui/openapi.json` is about 68 KB, and `python3 -c "import json; print(sorted(json.load(open('web-ui/openapi.json'))['paths']))"` lists exactly: `/api/accounts, /api/chat, /api/conversation, /api/events/stream, /api/inbox, /api/me, /api/overview, /api/push, /api/push/subscriptions, /api/push/test, /api/push/unsubscribe, /api/questions/{question_id}, /api/questions/{question_id}/answer, /api/queue/reorder, /api/repos, /api/runs/{run_id}, /api/runs/{run_id}/activity, /api/runs/{run_id}/files, /api/runs/{run_id}/interrupt, /api/runs/{run_id}/send, /api/runs/{run_id}/stop, /api/tasks, /api/tasks/{task_id}, /api/tasks/{task_id}/close, /api/tasks/{task_id}/queue, /auth/logout`.

- [ ] **Step 6: Run the tests to see them pass**

Run: `cd switchboard && uv run pytest -q tests/test_dashboard.py tests/test_openapi.py tests/test_pages.py`
Expected: `26 passed`.

Run: `uv run pytest -q && uv run ruff check .`
Expected: `596 passed, 2 skipped, 1 deselected` and `All checks passed!`

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/web/dashboard.py switchboard/src/switchboard/openapi.py \
  switchboard/src/switchboard/web/pages.py switchboard/src/switchboard/app.py \
  switchboard/src/switchboard/cli.py switchboard/web-ui/openapi.json switchboard/tests/conftest.py \
  switchboard/tests/test_pages.py switchboard/tests/test_dashboard.py switchboard/tests/test_openapi.py
git commit -m "feat(switchboard): serve the dashboard under /app/, export the OpenAPI schema it is built from

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 9: web-ui foundation — toolchain, generated client, live events, app shell

**Files:**
- Create: `switchboard/web-ui/package.json`, `package-lock.json` (by `npm install`), `.nvmrc`, `.gitignore`, `tsconfig.json`, `vite.config.ts`, `index.html`, `src/api/schema.d.ts` (generated), `src/api/client.ts`, `src/api/types.ts`, `src/api/queries.ts`, `src/live/LiveEvents.tsx`, `src/lib/hotkeys.ts`, `src/lib/format.ts`, `src/App.tsx`, `src/main.tsx`, `src/styles.css`, `src/test/setup.ts`, `src/test/utils.tsx`, `src/test/fixtures.ts` (all under `switchboard/web-ui/`)
- Test: `src/api/schema.test.ts`, `src/lib/lib.test.ts`, `src/live/LiveEvents.test.tsx`, `src/security.test.ts`

**Interfaces:**
- Consumes: `switchboard/web-ui/openapi.json` (Task 8); the stream format of Task 6 (`retry`, `event: reset`, default events carrying `EventOut` JSON); the routes and models of Tasks 4–7.
- Produces (`src/api/client.ts`): `class ApiError extends Error { status: number; detail: unknown }` (message from FastAPI's `detail`: string, validation list, or the 409 `{answered_by, answered_via, status}` → "Already answered by user via telegram."); `signInUrl(): string`; `api` = `createClient<paths>({ baseUrl: window.location.origin, credentials: "same-origin", fetch: (request) => globalThis.fetch(request) })` with a middleware that sends a 401 to `/auth/login?next=<current path>`; `unwrap<T>(call): Promise<T>`.
- Produces (`src/api/types.ts`): aliases `Task`, `Run`, `ActiveRun`, `Question`, `ApiEvent`, `Message`, `Overview`, `ActivityPage`, `ConversationPage`, `Files`, `Capacity`, `Repo`, `TaskDetail`, `RunDetail`, `PushInfo`, `Me`, `NewTask` (= `components["schemas"][...]`).
- Produces (`src/api/queries.ts`): `keys` (`me`, `overview`, `inbox`, `run(id)`, `activity(id)`, `files(id)`, `question(id)`, `task(id)`, `conversation`, `accounts`, `repos`, `push`) and hooks `useMe`, `useOverview`, `useInbox`, `useRun(runId)`, `useActivity(runId)` (latest 100), `useFiles(runId)`, `useQuestion(questionId)`, `useTask(taskId)` (disabled for `""`), `useConversation()` (latest 50), `useAccounts`, `useRepos`, `usePush`.
- Produces (`src/live/LiveEvents.tsx`): `type LiveStatus = "connecting" | "live" | "offline"`; `keysFor(event: ApiEvent): QueryKey[]`; `appendActivity(client: QueryClient, event: ApiEvent): void`; `<LiveEventsProvider url? flushMs=300 retryMs=5000>` (one `EventSource("/api/events/stream")`, batched invalidation, `reset` → invalidate all, reconnect after an HTTP error); `useLiveStatus(): LiveStatus`; `useLiveEvents(listener: (event: ApiEvent) => void): void`.
- Produces (`src/lib`): `isTyping(target): boolean`, `useHotkeys(handlers: Record<string, (e: KeyboardEvent) => void>, enabled = true)` (ignores modifier keys, typing targets, and `Enter` on a focused link or button), `step(index, delta, count): number`; `ago(iso, now?)`, `describeEvent(event: ApiEvent): string`.
- Produces (`src/test`): `json(body, status?)`, `mockApi(routes: Record<"METHOD /path", (body, url) => Response>) : Call[]`, `FakeEventSource` (`open()`, `emit(event)`, `dispatch(type)`, `fail(closed)`, static `instances`), `latestSource()`, `renderPage(ui, { path?, route? })` (QueryClient without retries, `LiveEventsProvider flushMs=0`, `MemoryRouter`, and a `data-testid="location"` probe); fixtures `task`, `run`, `event`, `activeRun`, `question`, `message`, `overview`.
- Produces (`src/App.tsx`): `App` with the navigation (Overview, Questions with the pending count, Chat, New task, Settings, live badge) and a `<Routes>` that later tasks add one `<Route>` each to, above the catch-all.

- [ ] **Step 1: Write down the failure modes**

1. The committed `schema.d.ts` drifts from `openapi.json` (the UI compiles against an API that no longer exists): `schema.test.ts` regenerates it in memory and compares byte for byte.
2. A burst of tool calls makes one refetch per event (refetch storm): invalidations are batched per `flushMs`, one per distinct key.
3. After a long sleep the server sends `reset`: every view must refetch; after an HTTP error (503 too many streams, 401) the browser gives up, so the provider must reconnect.
4. A run event that arrives twice (reconnect) appears twice in the feed: `appendActivity` dedupes by id and only touches a loaded feed.
5. Shortcuts fire while typing, with modifier keys, or steal `Enter` from a focused button.
6. Raw HTML anywhere in the UI (agent text is untrusted): `security.test.ts` fails if a source file contains `dangerouslySetInnerHTML`, `innerHTML`, `outerHTML`, `insertAdjacentHTML` or `document.write`.
7. A 409/422 shows "[object Object]" instead of the server's reason.

- [ ] **Step 2: Create the toolchain**

`switchboard/web-ui/package.json` (Task 14 adds the `icons` script and the service-worker check to `build`; Task 15 adds `e2e`):

```json
{
  "name": "switchboard-web-ui",
  "private": true,
  "version": "0.1.0",
  "type": "module",
  "engines": {
    "node": ">=22.12.0"
  },
  "scripts": {
    "dev": "vite",
    "build": "tsc --noEmit && vite build",
    "typecheck": "tsc --noEmit",
    "test": "vitest run",
    "check": "tsc --noEmit && vitest run",
    "gen:api": "openapi-typescript openapi.json -o src/api/schema.d.ts"
  },
  "dependencies": {
    "@tanstack/react-query": "5.104.0",
    "openapi-fetch": "0.17.0",
    "react": "19.3.0",
    "react-dom": "19.3.0",
    "react-router": "8.4.0"
  },
  "devDependencies": {
    "@playwright/test": "1.63.0",
    "@testing-library/dom": "10.4.2",
    "@testing-library/jest-dom": "7.0.1",
    "@testing-library/react": "16.3.3",
    "@testing-library/user-event": "14.6.7",
    "@types/node": "26.6.3",
    "@types/react": "19.3.0",
    "@types/react-dom": "19.3.0",
    "@vitejs/plugin-react": "6.1.1",
    "jsdom": "30.1.1",
    "openapi-typescript": "7.13.0",
    "typescript": "5.9.3",
    "vite": "8.3.2",
    "vite-plugin-pwa": "1.3.0",
    "vitest": "5.0.3"
  }
}
```

`switchboard/web-ui/.nvmrc`:

```text
26
```

`switchboard/web-ui/.gitignore` (new file):

```text
node_modules/
dist/
test-results/
playwright-report/
```

`tsconfig.json`: strict, `noUncheckedIndexedAccess`, `verbatimModuleSyntax`; `e2e` and `playwright.config.ts` are listed now so Task 15's files type-check with the rest.

`switchboard/web-ui/tsconfig.json` (new file):

```json
{
  "compilerOptions": {
    "target": "ES2023",
    "lib": [
      "ES2023",
      "DOM",
      "DOM.Iterable"
    ],
    "module": "ESNext",
    "moduleResolution": "bundler",
    "jsx": "react-jsx",
    "strict": true,
    "noUncheckedIndexedAccess": true,
    "noUnusedLocals": true,
    "noUnusedParameters": true,
    "noFallthroughCasesInSwitch": true,
    "isolatedModules": true,
    "verbatimModuleSyntax": true,
    "skipLibCheck": true,
    "noEmit": true,
    "types": [
      "vite/client",
      "node"
    ]
  },
  "include": [
    "src",
    "e2e",
    "vite.config.ts",
    "playwright.config.ts"
  ]
}
```

`switchboard/web-ui/vite.config.ts` (Task 14 adds the PWA plugin):

```ts
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The daemon serves the build under /app/ on its own origin. In `npm run dev`
// the API is proxied to a local daemon; VITE_DEV_LOGIN is sent as the
// Tailscale login header that `tailscale serve` adds in production.
const daemon = process.env.SWITCHBOARD_URL ?? "http://127.0.0.1:8700";
const devHeaders = { "Tailscale-User-Login": process.env.VITE_DEV_LOGIN ?? "" };

export default defineConfig({
  base: "/app/",
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: daemon, headers: devHeaders },
      "/auth": { target: daemon, headers: devHeaders },
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    restoreMocks: true,
  },
});
```

`switchboard/web-ui/index.html` (new file):

```html
<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
    <meta name="theme-color" content="#0f1115" />
    <link rel="icon" type="image/png" href="/app/icons/icon-192.png" />
    <link rel="apple-touch-icon" href="/app/icons/icon-192.png" />
    <title>Switchboard</title>
  </head>
  <body>
    <div id="root"></div>
    <script type="module" src="/src/main.tsx"></script>
  </body>
</html>
```

Run (Node 26 per `.nvmrc`; any Node ≥ 22.12 works): `cd switchboard/web-ui && npm install && npm run gen:api`
Expected: `added 448 packages` (npm also installs the peers `workbox-build`/`workbox-window` of vite-plugin-pwa), a new `package-lock.json` (lockfileVersion 3), and `✨ openapi-typescript 7.13.0` / `🚀 openapi.json → src/api/schema.d.ts`. `src/api/schema.d.ts` starts with the `This file was auto-generated by openapi-typescript.` header and is committed as generated; never edit it by hand. (`npm` warns that `glob@11.1.0` is deprecated: a transitive dependency of workbox-build, harmless.)

- [ ] **Step 3: Write the test helpers and the failing tests**

`switchboard/web-ui/src/test/setup.ts` (new file):

```ts
import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});
```

`switchboard/web-ui/src/test/utils.tsx` (new file):

```tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, vi } from "vitest";
import type { ApiEvent } from "../api/types";
import { LiveEventsProvider } from "../live/LiveEvents";

export function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

export interface Call {
  method: string;
  path: string;
  body: unknown;
}

type RouteHandler = (body: unknown, url: URL) => Response | Promise<Response>;

/** Stub fetch with "METHOD /path" handlers (query strings ignored); every
 * request is recorded. Unknown routes answer 404. */
export function mockApi(routes: Record<string, RouteHandler>): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", async (request: Request) => {
    const url = new URL(request.url);
    const text = request.method === "GET" ? "" : await request.text();
    const body: unknown = text ? JSON.parse(text) : undefined;
    calls.push({ method: request.method, path: url.pathname + url.search, body });
    const handler = routes[`${request.method} ${url.pathname}`];
    return handler ? handler(body, url) : json({ detail: "not found" }, 404);
  });
  return calls;
}

/** A controllable EventSource (jsdom has none). */
export class FakeEventSource {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 2;
  static instances: FakeEventSource[] = [];

  readonly url: string;
  readyState = FakeEventSource.CONNECTING;
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  private listeners = new Map<string, ((event: Event) => void)[]>();

  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: Event) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close(): void {
    this.readyState = FakeEventSource.CLOSED;
  }

  open(): void {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.(new Event("open"));
  }

  emit(event: ApiEvent): void {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(event) }));
  }

  dispatch(type: string): void {
    for (const listener of this.listeners.get(type) ?? []) listener(new MessageEvent(type));
  }

  fail(closed: boolean): void {
    this.readyState = closed ? FakeEventSource.CLOSED : FakeEventSource.CONNECTING;
    this.onerror?.(new Event("error"));
  }
}

afterEach(() => {
  FakeEventSource.instances = [];
});

export function latestSource(): FakeEventSource {
  const source = FakeEventSource.instances.at(-1);
  if (!source) throw new Error("no EventSource was opened");
  return source;
}

function Where() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname}</div>;
}

/** Render `ui` at `path` (matched by `route`) with query client, live
 * events (a FakeEventSource) and a router that reports navigations. */
export function renderPage(
  ui: ReactElement,
  { path = "/", route = "/" }: { path?: string; route?: string } = {},
) {
  vi.stubGlobal("EventSource", FakeEventSource);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const result = render(
    <QueryClientProvider client={client}>
      <LiveEventsProvider flushMs={0} retryMs={10}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path={route} element={ui} />
            <Route path="*" element={<p>elsewhere</p>} />
          </Routes>
          <Where />
        </MemoryRouter>
      </LiveEventsProvider>
    </QueryClientProvider>,
  );
  return { client, ...result };
}
```

`switchboard/web-ui/src/test/fixtures.ts` (new file):

```ts
import type {
  ActiveRun,
  ApiEvent,
  Message,
  Overview,
  Question,
  Run,
  Task,
} from "../api/types";

const AT = "2026-10-01T12:00:00+00:00";

export function task(overrides: Partial<Task> = {}): Task {
  return {
    id: "t_1",
    title: "Fix the README",
    body: "",
    repo: "app",
    linear_id: null,
    parent_id: null,
    status: "queued",
    queue_pos: 1,
    phase: "brainstorm",
    default_runtime: "claude",
    worktree: null,
    branch: null,
    created_at: AT,
    ...overrides,
  };
}

export function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "r_1",
    task_id: "t_1",
    runtime: "claude",
    role: "build",
    account: "claude-a",
    worktree: "/wt/app/t_1",
    branch: "sb/t_1",
    session_id: "s-1",
    status: "running",
    last_activity_at: AT,
    created_at: AT,
    ...overrides,
  };
}

export function event(overrides: Partial<ApiEvent> = {}): ApiEvent {
  return {
    id: 1,
    at: AT,
    subject_type: "run",
    subject_id: "r_1",
    kind: "run.message",
    data: { text: "Reading the code" },
    ...overrides,
  };
}

export function activeRun(overrides: Partial<ActiveRun> = {}): ActiveRun {
  return { ...run(), title: "Fix the README", latest: null, pending_question_id: null, ...overrides };
}

export function question(overrides: Partial<Question> = {}): Question {
  return {
    id: "q_1",
    run_id: "r_1",
    kind: "permission",
    body: { tool: "Bash", input: { command: "git push" }, title: "Claude wants to push" },
    status: "pending",
    answer: null,
    answered_by: null,
    answered_via: null,
    answered_at: null,
    created_at: AT,
    ...overrides,
  };
}

export function message(overrides: Partial<Message> = {}): Message {
  return {
    id: "m_1",
    direction: "user_to_orch",
    channel: "api",
    text: "hello",
    question_id: null,
    created_at: AT,
    ...overrides,
  };
}

export function overview(overrides: Partial<Overview> = {}): Overview {
  return {
    queue: [],
    drafts: [],
    runs: [],
    pending_questions: 0,
    last_event_id: 10,
    ...overrides,
  };
}
```

`switchboard/web-ui/src/api/schema.test.ts` (new file):

```ts
// @vitest-environment node
import { readFileSync } from "node:fs";
import openapiTS, { COMMENT_HEADER, astToString } from "openapi-typescript";
import { expect, test } from "vitest";

// The committed types must be what `npm run gen:api` makes from the
// committed openapi.json (which tests/test_openapi.py keeps equal to the
// backend). A stale file fails here instead of at runtime in the browser.
test("src/api/schema.d.ts is generated from openapi.json", async () => {
  const spec = JSON.parse(readFileSync(new URL("../../openapi.json", import.meta.url), "utf8"));
  const expected = COMMENT_HEADER + astToString(await openapiTS(spec));
  const actual = readFileSync(new URL("./schema.d.ts", import.meta.url), "utf8");
  expect(actual, "run `npm run gen:api`").toBe(expected);
});
```

`switchboard/web-ui/src/lib/lib.test.ts` (new file):

```ts
import { describe, expect, test } from "vitest";
import { ApiError } from "../api/client";
import { event } from "../test/fixtures";
import { ago, describeEvent } from "./format";
import { isTyping, step } from "./hotkeys";

describe("describeEvent", () => {
  test("names what the agent does in one line", () => {
    expect(describeEvent(event())).toBe("Reading the code");
    expect(
      describeEvent(event({ kind: "run.tool", data: { tool: "Bash", summary: "npm test" } })),
    ).toBe("Bash: npm test");
    expect(describeEvent(event({ kind: "run.status", data: { status: "waiting" } }))).toBe(
      "status → waiting",
    );
    expect(describeEvent(event({ kind: "run.tool", data: { tool: 42 } }))).toBe("");
  });
});

test("ago is relative and never negative", () => {
  const now = new Date("2026-10-01T12:10:00Z");
  expect(ago("2026-10-01T12:09:30+00:00", now)).toBe("30s ago");
  expect(ago("2026-10-01T12:00:00+00:00", now)).toBe("10m ago");
  expect(ago("2026-10-01T12:20:00+00:00", now)).toBe("0s ago");
});

test("step keeps the selection in range", () => {
  expect(step(0, -1, 3)).toBe(0);
  expect(step(2, 1, 3)).toBe(2);
  expect(step(1, 1, 3)).toBe(2);
  expect(step(5, 1, 0)).toBe(0);
});

test("typing targets suppress shortcuts", () => {
  expect(isTyping(document.createElement("input"))).toBe(true);
  expect(isTyping(document.createElement("textarea"))).toBe(true);
  expect(isTyping(document.createElement("button"))).toBe(false);
  expect(isTyping(null)).toBe(false);
});

test("API errors read like the server's detail", () => {
  expect(new ApiError(409, { answered_by: "user", answered_via: "telegram", status: "answered" }).message).toBe(
    "Already answered by user via telegram.",
  );
  expect(new ApiError(422, [{ msg: "field required" }, { msg: "too long" }]).message).toBe(
    "field required; too long",
  );
  expect(new ApiError(409, "run is closed").message).toBe("run is closed");
  expect(new ApiError(500, null).message).toBe("Request failed (HTTP 500)");
});
```

`switchboard/web-ui/src/live/LiveEvents.test.tsx` (new file):

```tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import { keys } from "../api/queries";
import type { ActivityPage, ApiEvent } from "../api/types";
import { event } from "../test/fixtures";
import { FakeEventSource, latestSource } from "../test/utils";
import { LiveEventsProvider, appendActivity, keysFor, useLiveEvents, useLiveStatus } from "./LiveEvents";

describe("keysFor", () => {
  test("maps each event to the views it changes", () => {
    expect(keysFor(event({ kind: "run.tool" }))).toEqual([
      keys.overview,
      keys.run("r_1"),
      keys.files("r_1"),
    ]);
    expect(keysFor(event({ kind: "run.status" }))).toContainEqual(keys.inbox);
    expect(keysFor(event({ subject_type: "question", subject_id: "q_1" }))).toEqual([
      keys.inbox,
      keys.overview,
      keys.question("q_1"),
    ]);
    expect(keysFor(event({ subject_type: "message", subject_id: "m_1" }))).toEqual([
      keys.conversation,
    ]);
    expect(keysFor(event({ subject_type: "auth", subject_id: "me@example.com" }))).toEqual([]);
  });
});

test("appendActivity adds a run event once, only to a loaded feed", () => {
  const client = new QueryClient();
  appendActivity(client, event({ id: 5 }));
  expect(client.getQueryData(keys.activity("r_1"))).toBeUndefined();
  client.setQueryData<ActivityPage>(keys.activity("r_1"), { events: [], next_before: null });
  appendActivity(client, event({ id: 5 }));
  appendActivity(client, event({ id: 5 }));
  appendActivity(client, event({ id: 6, subject_type: "question", subject_id: "q_1" }));
  expect(client.getQueryData<ActivityPage>(keys.activity("r_1"))?.events.map((e) => e.id)).toEqual([
    5,
  ]);
});

function Probe({ seen }: { seen: ApiEvent[] }) {
  useLiveEvents((e) => seen.push(e));
  return <p>{useLiveStatus()}</p>;
}

function mount(client: QueryClient, seen: ApiEvent[] = []) {
  vi.stubGlobal("EventSource", FakeEventSource);
  return render(
    <QueryClientProvider client={client}>
      <LiveEventsProvider flushMs={50} retryMs={1000}>
        <Probe seen={seen} />
      </LiveEventsProvider>
    </QueryClientProvider>,
  );
}

test("events reach listeners and invalidations are batched", async () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const seen: ApiEvent[] = [];
  mount(client, seen);
  const source = latestSource();
  expect(source.url).toBe("/api/events/stream");
  act(() => source.open());
  expect(screen.getByText("live")).toBeInTheDocument();
  act(() => {
    for (let id = 1; id <= 20; id++) source.emit(event({ id, kind: "run.tool" }));
  });
  expect(seen).toHaveLength(20);
  expect(invalidate).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTime(60));
  // One refetch per distinct view, not one per tool call.
  expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([
    keys.overview,
    keys.run("r_1"),
    keys.files("r_1"),
  ]);
});

test("a reset refetches everything; a closed stream reconnects", async () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  mount(client);
  const first = latestSource();
  act(() => first.dispatch("reset"));
  expect(invalidate).toHaveBeenCalledWith();
  act(() => first.fail(false));
  expect(screen.getByText("connecting")).toBeInTheDocument();
  act(() => first.fail(true)); // e.g. HTTP 503: the browser gives up
  expect(screen.getByText("offline")).toBeInTheDocument();
  await act(async () => vi.advanceTimersByTime(1000));
  expect(FakeEventSource.instances).toHaveLength(2);
});

test("unmounting closes the stream", () => {
  const view = mount(new QueryClient());
  const source = latestSource();
  view.unmount();
  expect(source.readyState).toBe(FakeEventSource.CLOSED);
});
```

`switchboard/web-ui/src/security.test.ts` (new file):

```ts
// @vitest-environment node
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { expect, test } from "vitest";

// Agent output, tool inputs and chat text are untrusted. React escapes text;
// nothing may bypass that by writing HTML.
test("no source file writes raw HTML", () => {
  const root = new URL(".", import.meta.url).pathname;
  const files = readdirSync(root, { recursive: true, encoding: "utf8" }).filter(
    (f) => /\.(ts|tsx)$/.test(f) && !f.endsWith(".test.ts") && !f.endsWith(".test.tsx"),
  );
  expect(files.length).toBeGreaterThan(10);
  for (const file of files) {
    const source = readFileSync(join(root, file), "utf8");
    for (const sink of ["dangerouslySetInnerHTML", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"]) {
      expect(source.includes(sink), `${file} uses ${sink}`).toBe(false);
    }
  }
});
```

- [ ] **Step 4: Run the tests to see them fail**

Run: `cd switchboard/web-ui && npx vitest run`
Expected: `Test Files  3 failed | 1 passed (4)` — `Failed to resolve import "../api/client" from "src/lib/lib.test.ts"`, `Failed to resolve import "../api/queries" from "src/live/LiveEvents.test.tsx"`, and `security.test.ts`: `expected 4 to be greater than 10` (there is no source yet); `schema.test.ts` already passes (it checks the generated file).

- [ ] **Step 5: Implement the API client and query hooks**

`switchboard/web-ui/src/api/client.ts` (new file):

```ts
import createClient, { type Middleware } from "openapi-fetch";
import type { paths } from "./schema";

/** An API error with the server's `detail`, readable as a message. */
export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown) {
    super(describe(status, detail));
    this.status = status;
    this.detail = detail;
  }
}

function describe(status: number, detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc, msg, type}, ...]
    const messages = detail
      .map((d) => (d && typeof d === "object" && "msg" in d ? String(d.msg) : ""))
      .filter(Boolean);
    if (messages.length) return messages.join("; ");
  }
  if (detail && typeof detail === "object" && "answered_by" in detail) {
    const d = detail as { answered_by?: unknown; answered_via?: unknown; status?: unknown };
    if (d.status === "cancelled") return "This question was cancelled.";
    return `Already answered by ${String(d.answered_by)} via ${String(d.answered_via)}.`;
  }
  return `Request failed (HTTP ${status})`;
}

export function signInUrl(): string {
  const next = window.location.pathname + window.location.search;
  return `/auth/login?next=${encodeURIComponent(next)}`;
}

/** A 401 means the sign-in session ended: sign in again, then come back. */
const signInOn401: Middleware = {
  onResponse({ response }) {
    if (response.status === 401) window.location.assign(signInUrl());
    return undefined;
  },
};

export const api = createClient<paths>({
  baseUrl: window.location.origin,
  credentials: "same-origin",
  // Looked up per call, so tests can stub globalThis.fetch.
  fetch: (request: Request) => globalThis.fetch(request),
});
api.use(signInOn401);

type Result<T> = { data?: T; error?: unknown; response: Response };

/** The response body, or an ApiError carrying the server's detail. */
export async function unwrap<T>(call: Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await call;
  if (!response.ok) {
    const detail =
      error && typeof error === "object" && "detail" in error
        ? (error as { detail: unknown }).detail
        : error;
    throw new ApiError(response.status, detail);
  }
  return data as T;
}
```

`switchboard/web-ui/src/api/types.ts` (new file):

```ts
import type { components } from "./schema";

type Schemas = components["schemas"];

export type Task = Schemas["TaskOut"];
export type Run = Schemas["RunOut"];
export type ActiveRun = Schemas["ActiveRunOut"];
export type Question = Schemas["QuestionOut"];
export type ApiEvent = Schemas["EventOut"];
export type Message = Schemas["MessageOut"];
export type Overview = Schemas["OverviewOut"];
export type ActivityPage = Schemas["ActivityPage"];
export type ConversationPage = Schemas["ConversationPage"];
export type Files = Schemas["FilesOut"];
export type Capacity = Schemas["CapacityOut"];
export type Repo = Schemas["RepoOut"];
export type TaskDetail = Schemas["TaskDetailOut"];
export type RunDetail = Schemas["RunDetailOut"];
export type PushInfo = Schemas["PushInfoOut"];
export type Me = Schemas["MeOut"];
export type NewTask = Schemas["NewTask"];
```

`switchboard/web-ui/src/api/queries.ts` (new file):

```ts
import { useQuery } from "@tanstack/react-query";
import { api, unwrap } from "./client";

/** Query keys; LiveEvents invalidates them as events arrive. */
export const keys = {
  me: ["me"] as const,
  overview: ["overview"] as const,
  inbox: ["inbox"] as const,
  run: (id: string) => ["run", id] as const,
  activity: (id: string) => ["activity", id] as const,
  files: (id: string) => ["files", id] as const,
  question: (id: string) => ["question", id] as const,
  task: (id: string) => ["task", id] as const,
  conversation: ["conversation"] as const,
  accounts: ["accounts"] as const,
  repos: ["repos"] as const,
  push: ["push"] as const,
};

export const useMe = () =>
  useQuery({ queryKey: keys.me, queryFn: () => unwrap(api.GET("/api/me")) });

export const useOverview = () =>
  useQuery({ queryKey: keys.overview, queryFn: () => unwrap(api.GET("/api/overview")) });

export const useInbox = () =>
  useQuery({ queryKey: keys.inbox, queryFn: () => unwrap(api.GET("/api/inbox")) });

export const useRun = (runId: string) =>
  useQuery({
    queryKey: keys.run(runId),
    queryFn: () => unwrap(api.GET("/api/runs/{run_id}", { params: { path: { run_id: runId } } })),
  });

export const useActivity = (runId: string) =>
  useQuery({
    queryKey: keys.activity(runId),
    queryFn: () =>
      unwrap(
        api.GET("/api/runs/{run_id}/activity", {
          params: { path: { run_id: runId }, query: { limit: 100 } },
        }),
      ),
  });

export const useFiles = (runId: string) =>
  useQuery({
    queryKey: keys.files(runId),
    queryFn: () =>
      unwrap(api.GET("/api/runs/{run_id}/files", { params: { path: { run_id: runId } } })),
  });

export const useQuestion = (questionId: string) =>
  useQuery({
    queryKey: keys.question(questionId),
    queryFn: () =>
      unwrap(
        api.GET("/api/questions/{question_id}", {
          params: { path: { question_id: questionId } },
        }),
      ),
  });

export const useTask = (taskId: string) =>
  useQuery({
    queryKey: keys.task(taskId),
    queryFn: () =>
      unwrap(api.GET("/api/tasks/{task_id}", { params: { path: { task_id: taskId } } })),
    enabled: taskId !== "",
  });

export const useConversation = () =>
  useQuery({
    queryKey: keys.conversation,
    queryFn: () => unwrap(api.GET("/api/conversation", { params: { query: { limit: 50 } } })),
  });

export const useAccounts = () =>
  useQuery({ queryKey: keys.accounts, queryFn: () => unwrap(api.GET("/api/accounts")) });

export const useRepos = () =>
  useQuery({
    queryKey: keys.repos,
    queryFn: () => unwrap(api.GET("/api/repos")),
    staleTime: Infinity,
  });

export const usePush = () =>
  useQuery({ queryKey: keys.push, queryFn: () => unwrap(api.GET("/api/push")) });
```

- [ ] **Step 6: Implement the live events provider and the helpers**

`EventSource` sends the session cookie on same-origin requests by itself (no `withCredentials`). The `reset` listener and the reconnect after `CLOSED` implement the stream contract of Task 6.

`switchboard/web-ui/src/live/LiveEvents.tsx` (new file):

```tsx
import { type QueryClient, type QueryKey, useQueryClient } from "@tanstack/react-query";
import {
  type ReactNode,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { keys } from "../api/queries";
import type { ActivityPage, ApiEvent } from "../api/types";

export type LiveStatus = "connecting" | "live" | "offline";
type Listener = (event: ApiEvent) => void;

interface Live {
  status: LiveStatus;
  subscribe: (listener: Listener) => () => void;
}

const LiveContext = createContext<Live>({ status: "offline", subscribe: () => () => {} });

/** Which cached queries an event makes stale. */
export function keysFor(event: ApiEvent): QueryKey[] {
  const id = event.subject_id;
  switch (event.subject_type) {
    case "run": {
      const stale: QueryKey[] = [keys.overview, keys.run(id)];
      if (event.kind === "run.status") stale.push(keys.inbox, keys.files(id));
      if (event.kind === "run.tool") stale.push(keys.files(id));
      return stale;
    }
    case "question":
      return [keys.inbox, keys.overview, keys.question(id)];
    case "task":
      return [keys.overview, keys.task(id)];
    case "queue":
      return [keys.overview];
    case "message":
      return [keys.conversation];
    case "account":
      return [keys.accounts, keys.overview];
    case "push":
      return [keys.push];
    default:
      return [];
  }
}

/** Live run events go straight into that run's activity feed (no refetch). */
export function appendActivity(client: QueryClient, event: ApiEvent): void {
  if (event.subject_type !== "run") return;
  client.setQueryData<ActivityPage>(keys.activity(event.subject_id), (page) => {
    if (!page || page.events.some((e) => e.id === event.id)) return page;
    return { ...page, events: [...page.events, event] };
  });
}

interface Props {
  children: ReactNode;
  url?: string;
  /** Invalidations are batched: a burst of tool calls refetches once. */
  flushMs?: number;
  /** Delay before reconnecting after the server closed the stream for good. */
  retryMs?: number;
}

export function LiveEventsProvider({
  children,
  url = "/api/events/stream",
  flushMs = 300,
  retryMs = 5000,
}: Props) {
  const client = useQueryClient();
  const [status, setStatus] = useState<LiveStatus>("connecting");
  const listeners = useRef(new Set<Listener>());

  useEffect(() => {
    let source: EventSource | undefined;
    let flushTimer: ReturnType<typeof setTimeout> | undefined;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let closed = false;
    const stale = new Map<string, QueryKey>();

    const flush = () => {
      flushTimer = undefined;
      for (const key of stale.values()) void client.invalidateQueries({ queryKey: key });
      stale.clear();
    };

    const connect = () => {
      source = new EventSource(url);
      source.onopen = () => setStatus("live");
      source.onmessage = (message: MessageEvent<string>) => {
        let event: ApiEvent;
        try {
          event = JSON.parse(message.data) as ApiEvent;
        } catch {
          return;
        }
        appendActivity(client, event);
        for (const key of keysFor(event)) stale.set(JSON.stringify(key), key);
        flushTimer ??= setTimeout(flush, flushMs);
        for (const listener of listeners.current) listener(event);
      };
      // The server has no cursor for us (first connect, or we were away too
      // long): refetch everything instead of replaying the backlog.
      source.addEventListener("reset", () => void client.invalidateQueries());
      source.onerror = () => {
        if (source?.readyState === EventSource.CLOSED) {
          // HTTP error (503: too many streams, 401: signed out): the browser
          // gives up, so we retry; a 401 also redirects via the API client.
          setStatus("offline");
          if (!closed) retryTimer = setTimeout(connect, retryMs);
        } else {
          setStatus("connecting"); // the browser reconnects by itself
        }
      };
    };

    connect();
    return () => {
      closed = true;
      source?.close();
      clearTimeout(flushTimer);
      clearTimeout(retryTimer);
    };
  }, [client, url, flushMs, retryMs]);

  const subscribe = useCallback((listener: Listener) => {
    listeners.current.add(listener);
    return () => {
      listeners.current.delete(listener);
    };
  }, []);

  return <LiveContext.Provider value={{ status, subscribe }}>{children}</LiveContext.Provider>;
}

export function useLiveStatus(): LiveStatus {
  return useContext(LiveContext).status;
}

/** Call `listener` for every live event while the component is mounted. */
export function useLiveEvents(listener: Listener): void {
  const { subscribe } = useContext(LiveContext);
  const latest = useRef(listener);
  latest.current = listener;
  useEffect(() => subscribe((event) => latest.current(event)), [subscribe]);
}
```

`switchboard/web-ui/src/lib/hotkeys.ts` (new file):

```ts
import { useEffect, useRef } from "react";

/** True while the user is typing: single-key shortcuts must not fire. */
export function isTyping(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return target.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName);
}

type Handlers = Record<string, (event: KeyboardEvent) => void>;

/** Single-key shortcuts (`j`, `k`, `a`, `d`, `/`, `Enter`) for this page. */
export function useHotkeys(handlers: Handlers, enabled = true): void {
  const latest = useRef(handlers);
  useEffect(() => {
    latest.current = handlers;
  });
  useEffect(() => {
    if (!enabled) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey || isTyping(event.target)) return;
      // Enter on a focused button or link must activate it, not the shortcut.
      if (event.key === "Enter" && event.target instanceof Element && event.target.closest("a, button")) {
        return;
      }
      const handler = latest.current[event.key];
      if (!handler) return;
      event.preventDefault();
      handler(event);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [enabled]);
}

/** j/k selection over a list of `count` items; the index stays in range. */
export function step(index: number, delta: number, count: number): number {
  if (count === 0) return 0;
  return Math.min(Math.max(index + delta, 0), count - 1);
}
```

`switchboard/web-ui/src/lib/format.ts` (new file):

```ts
import type { ApiEvent } from "../api/types";

/** "3m ago" from an ISO timestamp (seconds precision from the server). */
export function ago(iso: string, now: Date = new Date()): string {
  const seconds = Math.max(0, Math.round((now.getTime() - new Date(iso).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** One line describing a run event for feeds and the overview. */
export function describeEvent(event: ApiEvent): string {
  const d = event.data;
  switch (event.kind) {
    case "run.message":
      return text(d.text);
    case "run.tool":
      return `${text(d.tool)}${d.summary ? `: ${text(d.summary)}` : ""}`;
    case "run.status":
      return `status → ${text(d.status)}${d.error_kind ? ` (${text(d.error_kind)})` : ""}`;
    case "run.created":
      return `run created (${text(d.runtime)}, ${text(d.account)})`;
    case "run.interrupted":
      return "interrupted";
    case "run.session":
      return "session started";
    case "orchestrator.tool":
      return `${text(d.tool)} ${text(d.summary)}`.trim();
    default:
      return event.kind;
  }
}
```

- [ ] **Step 7: Implement the app shell**

`switchboard/web-ui/src/App.tsx`:

```tsx
import { NavLink, Route, Routes } from "react-router";
import { useOverview } from "./api/queries";
import { useLiveStatus } from "./live/LiveEvents";

const LIVE_LABEL = { live: "live", connecting: "reconnecting…", offline: "offline" };

function Nav() {
  const overview = useOverview();
  const status = useLiveStatus();
  const pending = overview.data?.pending_questions ?? 0;
  return (
    <header className="top">
      <nav aria-label="Main">
        <NavLink to="/" end>
          Overview
        </NavLink>
        <NavLink to="/questions">
          Questions{pending > 0 && <span className="count">{pending}</span>}
        </NavLink>
        <NavLink to="/chat">Chat</NavLink>
        <NavLink to="/tasks/new">New task</NavLink>
        <NavLink to="/settings">Settings</NavLink>
      </nav>
      <span className={`live live-${status}`} role="status" aria-label="Live updates">
        {LIVE_LABEL[status]}
      </span>
    </header>
  );
}

// Tasks 10-14 add one <Route> per page above the catch-all.
export function App() {
  return (
    <>
      <Nav />
      <main>
        <Routes>
          <Route path="*" element={<p className="muted">Not found.</p>} />
        </Routes>
      </main>
    </>
  );
}
```

`switchboard/web-ui/src/main.tsx` (new file):

```tsx
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import { App } from "./App";
import { LiveEventsProvider } from "./live/LiveEvents";
import "./styles.css";

const client = new QueryClient({
  defaultOptions: {
    queries: {
      // Live events invalidate what changed; no polling, no refetch storms.
      staleTime: 30_000,
      refetchOnWindowFocus: true,
      retry: (count, error) => count < 2 && !("status" in error && error.status === 404),
    },
  },
});

createRoot(document.getElementById("root") as HTMLElement).render(
  <StrictMode>
    <QueryClientProvider client={client}>
      <LiveEventsProvider>
        <BrowserRouter basename="/app">
          <App />
        </BrowserRouter>
      </LiveEventsProvider>
    </QueryClientProvider>
  </StrictMode>,
);
```

`styles.css`: tokens on `:root`, dark values under `prefers-color-scheme: dark`, three panes from 900 px (`.panes`, `.panes.two`), stacked below; touch targets of at least 40 px; keyboard hints hidden on touch-only devices (`hover: none`).

`switchboard/web-ui/src/styles.css` (new file):

```css
:root {
  --bg: #f7f7f8;
  --panel: #ffffff;
  --text: #16181d;
  --muted: #61656f;
  --border: #dcdde1;
  --accent: #2459d6;
  --danger: #c0352b;
  --ok: #1d7f45;
  --warn: #a35f00;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  color-scheme: light dark;
  font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
  font-size: 16px;
  line-height: 1.45;
}

@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0f1115;
    --panel: #171a21;
    --text: #e7e9ee;
    --muted: #9aa0ab;
    --border: #2b2f39;
    --accent: #7aa2ff;
    --danger: #ff7a6e;
    --ok: #5cd08d;
    --warn: #f0b45a;
  }
}

* {
  box-sizing: border-box;
}

body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
}

a {
  color: var(--accent);
}

main {
  padding: 12px;
  max-width: 1400px;
  margin: 0 auto;
}

.top {
  position: sticky;
  top: 0;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  padding-top: max(8px, env(safe-area-inset-top));
  background: var(--panel);
  border-bottom: 1px solid var(--border);
}

.top nav {
  display: flex;
  gap: 4px;
  overflow-x: auto;
  flex: 1;
}

.top nav a {
  padding: 8px 10px;
  border-radius: 8px;
  text-decoration: none;
  color: var(--text);
  white-space: nowrap;
}

.top nav a.active {
  background: var(--bg);
  font-weight: 600;
}

.count {
  margin-left: 6px;
  padding: 0 7px;
  border-radius: 999px;
  background: var(--danger);
  color: #fff;
  font-size: 0.8rem;
}

.live {
  font-size: 0.8rem;
  color: var(--muted);
  white-space: nowrap;
}

.live-live::before {
  content: "● ";
  color: var(--ok);
}

.live-offline::before {
  content: "● ";
  color: var(--danger);
}

.panes {
  display: grid;
  gap: 12px;
}

@media (min-width: 900px) {
  .panes {
    grid-template-columns: 2fr 1.3fr 1fr;
    align-items: start;
  }

  .panes.two {
    grid-template-columns: 3fr 2fr;
  }
}

section,
.card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 12px;
  min-width: 0;
}

.card {
  margin: 8px 0;
}

.card.focused {
  outline: 2px solid var(--accent);
}

h2 {
  font-size: 1.1rem;
  margin: 0 0 8px;
}

h3 {
  font-size: 1rem;
}

.row {
  display: flex;
  align-items: center;
  gap: 8px;
  justify-content: space-between;
}

.spacer {
  flex: 1;
}

.muted {
  color: var(--muted);
}

.small {
  font-size: 0.85rem;
}

.error,
[role="alert"] {
  color: var(--danger);
}

ul,
ol {
  padding: 0;
  margin: 0;
  list-style: none;
}

.runs li,
.queue li,
.drafts li {
  padding: 8px;
  border-radius: 8px;
}

.runs li.selected {
  background: var(--bg);
  outline: 1px solid var(--accent);
}

.latest {
  font-family: var(--mono);
  font-size: 0.85rem;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.queue li {
  display: flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--border);
  margin-bottom: 6px;
  background: var(--panel);
}

.queue li.dragging {
  opacity: 0.5;
}

.handle {
  cursor: grab;
  color: var(--muted);
}

.badge {
  font-size: 0.75rem;
  padding: 1px 8px;
  border-radius: 999px;
  border: 1px solid var(--border);
}

.status-running {
  color: var(--ok);
}

.status-waiting,
.status-failed {
  color: var(--warn);
}

.feed li {
  display: grid;
  grid-template-columns: 5.5em 1fr;
  gap: 8px;
  padding: 4px 0;
  border-bottom: 1px solid var(--border);
}

.feed time {
  color: var(--muted);
  font-family: var(--mono);
  font-size: 0.8rem;
}

.feed code,
pre.input {
  font-family: var(--mono);
  font-size: 0.85rem;
  white-space: pre-wrap;
  word-break: break-word;
}

.feed .message {
  margin: 0;
  white-space: pre-wrap;
}

pre.input {
  background: var(--bg);
  padding: 8px;
  border-radius: 8px;
  max-height: 20em;
  overflow: auto;
}

.messages li {
  max-width: 85%;
  margin: 6px 0;
  padding: 8px 10px;
  border-radius: 12px;
  border: 1px solid var(--border);
}

.messages li p {
  margin: 0 0 4px;
  white-space: pre-wrap;
}

.messages li.mine {
  margin-left: auto;
  background: var(--bg);
}

button,
.button,
input,
select,
textarea {
  font: inherit;
  color: inherit;
}

button,
.button {
  min-height: 40px;
  padding: 6px 14px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--panel);
  cursor: pointer;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

button.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #fff;
}

button.danger {
  border-color: var(--danger);
  color: var(--danger);
}

button:disabled {
  opacity: 0.5;
  cursor: default;
}

input,
select,
textarea {
  width: 100%;
  padding: 8px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--bg);
}

label {
  display: block;
  margin: 8px 0;
}

label.option {
  display: flex;
  gap: 8px;
  align-items: center;
}

label.option input {
  width: auto;
}

fieldset {
  border: 1px solid var(--border);
  border-radius: 8px;
  margin: 8px 0;
}

.actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 8px 0;
}

kbd {
  font-family: var(--mono);
  font-size: 0.75rem;
  padding: 0 5px;
  border: 1px solid currentColor;
  border-radius: 4px;
  opacity: 0.8;
}

table {
  width: 100%;
  border-collapse: collapse;
}

th,
td {
  text-align: left;
  padding: 6px 4px;
  border-bottom: 1px solid var(--border);
}

.search {
  margin-bottom: 8px;
}

@media (hover: none) {
  .hint,
  kbd {
    display: none;
  }
}
```

- [ ] **Step 8: Run the checks to see them pass**

Run: `cd switchboard/web-ui && npx tsc --noEmit && npx vitest run && npx vite build`
Expected: no TypeScript output, `Test Files  4 passed (4)`, `Tests  12 passed (12)`, and `✓ built in …ms` with `dist/index.html` and `dist/assets/index-<hash>.js`.

Run (backend unchanged): `cd .. && uv run pytest -q`
Expected: `596 passed, 2 skipped, 1 deselected`.

- [ ] **Step 9: Commit**

```bash
cd switchboard/web-ui
git add package.json package-lock.json .nvmrc .gitignore tsconfig.json vite.config.ts index.html src
git commit -m "feat(switchboard): web-ui foundation: typed API client, live events, app shell

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 10: Overview — agents with their latest activity, the queue, drafts, shortcuts

**Files:**
- Create: `switchboard/web-ui/src/components/QueueList.tsx`, `switchboard/web-ui/src/pages/Overview.tsx`
- Modify: `switchboard/web-ui/src/App.tsx` (route `/`)
- Test: `switchboard/web-ui/src/components/QueueList.test.tsx`, `switchboard/web-ui/src/pages/Overview.test.tsx`

**Interfaces:**
- Consumes: `useOverview`, `keys`, `api`, `unwrap`, `Overview`/`Task` types, `useHotkeys`, `step`, `ago`, `describeEvent` (Task 9); `GET /api/overview`, `POST /api/queue/reorder {task_ids}`, `POST /api/tasks/{task_id}/queue` (Task 5).
- Produces: `move(ids: string[], from: number, to: number): string[]` (returns the same array for a no-op or out-of-range move); `QueueList({ tasks: Task[]; onReorder: (taskIds: string[]) => void; busy?: boolean })` — an `<ol aria-label="Queue">` with draggable rows (HTML5 drag and drop) and `Move <title> up/down` buttons; `Overview()` — three panes (Agents with filter, Queue + Drafts + New task, Waiting on you), optimistic reorder (rolled back by a refetch on error), `Queue` button on drafts, keys `/` (filter), `j`/`k` (select), `Enter` (open the selected run; not when a button or link has focus).

- [ ] **Step 1: Write down the failure modes**

1. The latest activity line is missing or shows raw JSON; a waiting run does not link its question.
2. A live event does not refresh the overview.
3. Reorder: the list waits for the round trip (feels broken on a phone), sends a partial or wrong order, or lets a second move start while one is in flight.
4. Drag and drop moves the wrong item, or a no-op drop posts anyway.
5. `/` does not focus the filter, `j`/`k` leave the list, `Enter` on a focused button opens a run instead of pressing the button.

- [ ] **Step 2: Write the failing tests**

`switchboard/web-ui/src/components/QueueList.test.tsx` (new file):

```tsx
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { expect, test, vi } from "vitest";
import { task } from "../test/fixtures";
import { QueueList, move } from "./QueueList";

const tasks = [
  task({ id: "t_a", title: "A" }),
  task({ id: "t_b", title: "B" }),
  task({ id: "t_c", title: "C" }),
];

function renderQueue(onReorder = vi.fn(), busy = false) {
  render(
    <MemoryRouter>
      <QueueList tasks={tasks} onReorder={onReorder} busy={busy} />
    </MemoryRouter>,
  );
  return onReorder;
}

test("move returns a new order and ignores no-op or out-of-range moves", () => {
  const ids = ["a", "b", "c"];
  expect(move(ids, 2, 0)).toEqual(["c", "a", "b"]);
  expect(move(ids, 0, 2)).toEqual(["b", "c", "a"]);
  expect(move(ids, 1, 1)).toBe(ids);
  expect(move(ids, 0, -1)).toBe(ids);
  expect(move(ids, 2, 3)).toBe(ids);
});

test("up and down buttons reorder (phone)", async () => {
  const onReorder = renderQueue();
  await userEvent.click(screen.getByRole("button", { name: "Move C up" }));
  expect(onReorder).toHaveBeenLastCalledWith(["t_a", "t_c", "t_b"]);
  await userEvent.click(screen.getByRole("button", { name: "Move A down" }));
  expect(onReorder).toHaveBeenLastCalledWith(["t_b", "t_a", "t_c"]);
  expect(screen.getByRole("button", { name: "Move A up" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Move C down" })).toBeDisabled();
});

test("drag and drop reorders (laptop)", () => {
  const onReorder = renderQueue();
  const rows = screen.getAllByRole("listitem");
  const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
  fireEvent.dragStart(rows[0]!, { dataTransfer });
  fireEvent.dragOver(rows[2]!, { dataTransfer });
  fireEvent.drop(rows[2]!, { dataTransfer });
  expect(onReorder).toHaveBeenCalledWith(["t_b", "t_c", "t_a"]);
});

test("nothing moves while a reorder is in flight", () => {
  renderQueue(vi.fn(), true);
  for (const button of screen.getAllByRole("button")) expect(button).toBeDisabled();
  expect(screen.getAllByRole("listitem")[0]).toHaveAttribute("draggable", "false");
});
```

`switchboard/web-ui/src/pages/Overview.test.tsx` (new file):

```tsx
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { activeRun, event, overview, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Overview } from "./Overview";

const data = overview({
  runs: [
    activeRun({
      id: "r_1",
      title: "Fix the README",
      latest: event({ kind: "run.tool", data: { tool: "Bash", summary: "npm test" } }),
    }),
    activeRun({ id: "r_2", title: "Add a changelog", status: "waiting", pending_question_id: "q_9" }),
  ],
  queue: [task({ id: "t_a", title: "First" }), task({ id: "t_b", title: "Second" })],
  drafts: [task({ id: "t_d", title: "Someday", status: "draft" })],
  pending_questions: 1,
});

test("shows every agent with its latest activity and waiting questions", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />);
  expect(await screen.findByText("Fix the README")).toBeInTheDocument();
  expect(screen.getByLabelText("Latest activity of Fix the README")).toHaveTextContent(
    "Bash: npm test",
  );
  expect(screen.getByRole("link", { name: "question waiting" })).toHaveAttribute(
    "href",
    "/questions/q_9",
  );
  expect(screen.getByRole("link", { name: "1 pending question" })).toBeInTheDocument();
});

test("live events refresh the overview", async () => {
  const calls = mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />);
  await screen.findByText("Fix the README");
  act(() => latestSource().emit(event({ id: 11, kind: "run.message" })));
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/overview")).toHaveLength(2),
  );
});

test("/ focuses the filter, j/k select, Enter opens the run", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />, { path: "/", route: "/" });
  await screen.findByText("Fix the README");
  await userEvent.keyboard("/");
  expect(screen.getByLabelText("Filter runs")).toHaveFocus();
  await userEvent.keyboard("changelog");
  expect(screen.queryByText("Fix the README")).toBeNull();
  await userEvent.keyboard("{Escape}");
  await userEvent.clear(screen.getByLabelText("Filter runs"));
  screen.getByLabelText("Filter runs").blur();
  await userEvent.keyboard("jk");
  screen.getByRole("button", { name: "Queue" }).focus();
  await userEvent.keyboard("{Enter}"); // activates the focused button instead
  expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  screen.getByRole("button", { name: "Queue" }).blur();
  await userEvent.keyboard("j{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent("/runs/r_2");
});

test("reordering the queue posts the new order and shows it at once", async () => {
  let release: () => void = () => {};
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/queue/reorder": () =>
      new Promise((resolve) => {
        release = () => resolve(json({ queue: [data.queue[1], data.queue[0]] }));
      }),
  });
  renderPage(<Overview />);
  await screen.findByText("First");
  await userEvent.click(screen.getByRole("button", { name: "Move Second up" }));
  const queue = screen.getByRole("list", { name: "Queue" });
  expect(queue.textContent?.indexOf("Second")).toBeLessThan(queue.textContent?.indexOf("First") ?? 0);
  expect(calls.find((c) => c.path === "/api/queue/reorder")?.body).toEqual({
    task_ids: ["t_b", "t_a"],
  });
  release();
});

test("a draft can be queued", async () => {
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/tasks/t_d/queue": () => json(task({ id: "t_d", status: "queued" })),
  });
  renderPage(<Overview />);
  await userEvent.click(await screen.findByRole("button", { name: "Queue" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/tasks/t_d/queue")).toBe(true));
});
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard/web-ui && npx vitest run src/components/QueueList.test.tsx src/pages/Overview.test.tsx`
Expected: both files fail with `Failed to resolve import "./QueueList"` / `"./Overview"`.

- [ ] **Step 4: Implement**

`switchboard/web-ui/src/components/QueueList.tsx` (new file):

```tsx
import { useState } from "react";
import { Link } from "react-router";
import type { Task } from "../api/types";

/** The new order after moving the task at `from` to `to`. */
export function move(ids: string[], from: number, to: number): string[] {
  if (from === to || from < 0 || to < 0 || from >= ids.length || to >= ids.length) return ids;
  const next = [...ids];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item as string);
  return next;
}

interface Props {
  tasks: Task[];
  onReorder: (taskIds: string[]) => void;
  busy?: boolean;
}

/** Queued tasks: drag to reorder (laptop) or the up/down buttons (phone). */
export function QueueList({ tasks, onReorder, busy = false }: Props) {
  const [dragging, setDragging] = useState<number | null>(null);
  const ids = tasks.map((t) => t.id);
  const reorder = (from: number, to: number) => {
    const next = move(ids, from, to);
    if (next !== ids) onReorder(next);
  };

  if (!tasks.length) return <p className="muted">Queue is empty.</p>;
  return (
    <ol className="queue" aria-label="Queue">
      {tasks.map((task, index) => (
        <li
          key={task.id}
          draggable={!busy}
          className={dragging === index ? "dragging" : undefined}
          onDragStart={(event) => {
            setDragging(index);
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("text/plain", task.id);
          }}
          onDragOver={(event) => event.preventDefault()}
          onDrop={(event) => {
            event.preventDefault();
            if (dragging !== null) reorder(dragging, index);
            setDragging(null);
          }}
          onDragEnd={() => setDragging(null)}
        >
          <span className="handle" aria-hidden="true">
            ⋮⋮
          </span>
          <Link to={`/tasks/${task.id}`}>{task.title}</Link>
          <span className="spacer" />
          <button
            type="button"
            aria-label={`Move ${task.title} up`}
            disabled={busy || index === 0}
            onClick={() => reorder(index, index - 1)}
          >
            ↑
          </button>
          <button
            type="button"
            aria-label={`Move ${task.title} down`}
            disabled={busy || index === tasks.length - 1}
            onClick={() => reorder(index, index + 1)}
          >
            ↓
          </button>
        </li>
      ))}
    </ol>
  );
}
```

`switchboard/web-ui/src/pages/Overview.tsx` (new file):

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { keys, useOverview } from "../api/queries";
import type { Overview as OverviewData } from "../api/types";
import { QueueList } from "../components/QueueList";
import { ago, describeEvent } from "../lib/format";
import { step, useHotkeys } from "../lib/hotkeys";

export function Overview() {
  const overview = useOverview();
  const client = useQueryClient();
  const navigate = useNavigate();
  const search = useRef<HTMLInputElement>(null);
  const [filter, setFilter] = useState("");
  const [selected, setSelected] = useState(0);

  const reorder = useMutation({
    mutationFn: (taskIds: string[]) =>
      unwrap(api.POST("/api/queue/reorder", { body: { task_ids: taskIds } })),
    onMutate: (taskIds) => {
      // Optimistic: the list moves at once; a failure refetches the truth.
      client.setQueryData<OverviewData>(keys.overview, (data) => {
        if (!data) return data;
        const byId = new Map(data.queue.map((t) => [t.id, t]));
        const queue = taskIds.flatMap((id) => (byId.has(id) ? [byId.get(id)!] : []));
        return { ...data, queue };
      });
    },
    onSettled: () => void client.invalidateQueries({ queryKey: keys.overview }),
  });

  const queueDraft = useMutation({
    mutationFn: (taskId: string) =>
      unwrap(api.POST("/api/tasks/{task_id}/queue", { params: { path: { task_id: taskId } } })),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.overview }),
  });

  const needle = filter.trim().toLowerCase();
  const runs = (overview.data?.runs ?? []).filter(
    (run) => !needle || `${run.title} ${run.id} ${run.status}`.toLowerCase().includes(needle),
  );
  const index = Math.min(selected, Math.max(runs.length - 1, 0));

  useHotkeys({
    "/": () => search.current?.focus(),
    j: () => setSelected(step(index, 1, runs.length)),
    k: () => setSelected(step(index, -1, runs.length)),
    Enter: () => {
      const run = runs[index];
      if (run) void navigate(`/runs/${run.id}`);
    },
  });

  if (overview.isPending) return <p className="muted">Loading…</p>;
  if (overview.isError) return <p role="alert">{overview.error.message}</p>;
  const data = overview.data;

  return (
    <div className="panes">
      <section aria-labelledby="runs-heading">
        <h2 id="runs-heading">Agents</h2>
        <input
          ref={search}
          type="search"
          className="search"
          placeholder="Filter runs  ( / )"
          aria-label="Filter runs"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Escape") event.currentTarget.blur();
          }}
        />
        {runs.length === 0 && <p className="muted">No agents running.</p>}
        <ul className="runs">
          {runs.map((run, i) => (
            <li key={run.id} className={i === index ? "selected" : undefined}>
              <div className="row">
                <Link to={`/runs/${run.id}`}>{run.title || run.id}</Link>
                <span className={`badge status-${run.status}`}>{run.status}</span>
              </div>
              <div className="latest" aria-label={`Latest activity of ${run.title}`}>
                {run.latest ? describeEvent(run.latest) : "—"}
              </div>
              <div className="muted small">
                {run.runtime} · {run.account} · {ago(run.last_activity_at)}
                {run.pending_question_id && (
                  <>
                    {" · "}
                    <Link to={`/questions/${run.pending_question_id}`}>question waiting</Link>
                  </>
                )}
              </div>
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby="queue-heading">
        <h2 id="queue-heading">Queue</h2>
        <QueueList
          tasks={data.queue}
          busy={reorder.isPending}
          onReorder={(ids) => reorder.mutate(ids)}
        />
        {reorder.error && <p role="alert">{reorder.error.message}</p>}
        <h3>Drafts</h3>
        {data.drafts.length === 0 && <p className="muted">No drafts.</p>}
        <ul className="drafts">
          {data.drafts.map((task) => (
            <li key={task.id} className="row">
              <Link to={`/tasks/${task.id}`}>{task.title}</Link>
              <button type="button" onClick={() => queueDraft.mutate(task.id)}>
                Queue
              </button>
            </li>
          ))}
        </ul>
        <Link className="button" to="/tasks/new">
          New task
        </Link>
      </section>

      <section aria-labelledby="inbox-heading">
        <h2 id="inbox-heading">Waiting on you</h2>
        <p>
          <Link to="/questions">
            {data.pending_questions} pending question{data.pending_questions === 1 ? "" : "s"}
          </Link>
        </p>
        <p>
          <Link to="/chat">Chat with the orchestrator</Link>
        </p>
      </section>
    </div>
  );
}
```

`switchboard/web-ui/src/App.tsx`:

```diff
 import { useLiveStatus } from "./live/LiveEvents";
+import { Overview } from "./pages/Overview";
@@
         <Routes>
+          <Route path="/" element={<Overview />} />
           <Route path="*" element={<p className="muted">Not found.</p>} />
```

- [ ] **Step 5: Run the checks to see them pass**

Run: `cd switchboard/web-ui && npx tsc --noEmit && npx vitest run`
Expected: no TypeScript output; `Test Files  6 passed (6)`, `Tests  21 passed (21)`.

- [ ] **Step 6: Commit**

```bash
cd switchboard/web-ui
git add src/components/QueueList.tsx src/components/QueueList.test.tsx src/pages/Overview.tsx \
  src/pages/Overview.test.tsx src/App.tsx
git commit -m "feat(switchboard): dashboard overview: live agents, queue reorder, drafts, shortcuts

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 11: Questions — answer cards with keyboard shortcuts, the questions page, a single question page

**Files:**
- Create: `switchboard/web-ui/src/components/QuestionCard.tsx`, `switchboard/web-ui/src/pages/Questions.tsx`
- Modify: `switchboard/web-ui/src/App.tsx` (routes `/questions`, `/questions/:questionId`)
- Test: `switchboard/web-ui/src/components/QuestionCard.test.tsx`, `switchboard/web-ui/src/pages/Questions.test.tsx`

**Interfaces:**
- Consumes: `api`, `unwrap`, `keys`, `useInbox`, `useQuestion`, `Question` type, `useHotkeys`, `step` (Task 9); `POST /api/questions/{id}/answer {answer}` with the M1 answer shapes (`RunManager.validate_answer`): permission/approval `{allow: bool}`, decision `{answers: {<question text>: <label or "a, b" or other text>}}`, failure `{action: <one of body.actions>}`.
- Produces: `useAnswer(questionId: string)` (mutation; invalidates inbox, overview and the question); `QuestionCard({ question: Question; focused?: boolean; showRunLink?: boolean })` — an `<article>` per kind (permission: title, tool, input as `<pre>` text; approval; decision form with radio/checkbox options and an "Other…" field per question; failure with one button per offered action; routine read-only), shows who answered, and the server's error (409 "Already answered by user via telegram."); on the focused card `a`/`d` allow/deny a permission or approval. `Questions()` (all pending, `j`/`k`) and `QuestionPage()` (`/questions/:questionId`, the push notification target).

- [ ] **Step 1: Write down the failure modes**

1. Agent text (a title or command containing HTML) is rendered as HTML (XSS).
2. `a`/`d` answer the wrong question: an unfocused card, or while typing in a field.
3. A question answered on Telegram first is reported as a generic error instead of who answered.
4. Decision answers in the wrong shape: multi-select not joined, "other" text ignored, submit possible before every question has an answer.
5. A failure question offers actions it did not list, or posts a non-listed one.
6. An answered question still shows buttons.

- [ ] **Step 2: Write the failing tests**

`switchboard/web-ui/src/components/QuestionCard.test.tsx` (new file):

```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionCard } from "./QuestionCard";

const ANSWER = "POST /api/questions/q_1/answer";

test("agent text is shown as text, never as HTML", () => {
  const evil = "<img src=x onerror=alert(1)>";
  renderPage(
    <QuestionCard question={question({ body: { tool: "Bash", input: { command: evil }, title: evil } })} />,
  );
  expect(screen.getAllByText(evil, { exact: false }).length).toBeGreaterThan(0);
  expect(document.querySelector("img")).toBeNull();
});

test("permission: buttons and a/d shortcuts on the focused card", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  renderPage(<QuestionCard question={question()} focused />);
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]).toMatchObject({ method: "POST", body: { answer: { allow: true } } });
  await userEvent.click(screen.getByRole("button", { name: /Deny/ }));
  await waitFor(() => expect(calls).toHaveLength(2));
  expect(calls[1]?.body).toEqual({ answer: { allow: false } });
});

test("shortcuts do nothing on an unfocused card or while typing", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  renderPage(
    <>
      <QuestionCard question={question()} />
      <input aria-label="elsewhere" />
    </>,
  );
  await userEvent.keyboard("a");
  await userEvent.type(screen.getByLabelText("elsewhere"), "ad");
  expect(calls).toHaveLength(0);
});

test("an answer from another channel first is reported", async () => {
  mockApi({
    [ANSWER]: () =>
      json(
        { detail: { answered_by: "user", answered_via: "telegram", status: "answered" } },
        409,
      ),
  });
  renderPage(<QuestionCard question={question()} />);
  await userEvent.click(screen.getByRole("button", { name: /Allow/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Already answered by user via telegram.",
  );
});

test("decision: options, other text and multi-select", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  const body = {
    questions: [
      { question: "Which section?", header: "Section", options: [{ label: "Install" }, { label: "Usage" }] },
      { question: "Which files?", multiSelect: true, options: [{ label: "a.py" }, { label: "b.py" }] },
      { question: "Name?", options: [{ label: "x" }] },
    ],
  };
  renderPage(<QuestionCard question={question({ kind: "decision", body })} />);
  const submit = screen.getByRole("button", { name: "Answer" });
  expect(submit).toBeDisabled();
  await userEvent.click(screen.getByLabelText("Usage"));
  await userEvent.click(screen.getByLabelText("a.py"));
  await userEvent.click(screen.getByLabelText("b.py"));
  await userEvent.type(screen.getByLabelText("Other answer to: Name?"), "Custom");
  await userEvent.click(submit);
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({
    answer: { answers: { "Which section?": "Usage", "Which files?": "a.py, b.py", "Name?": "Custom" } },
  });
});

test("failure: one button per offered action", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  const body = { error_kind: "crash", detail: "boom", actions: ["retry", "requeue", "stop"] };
  renderPage(<QuestionCard question={question({ kind: "failure", body })} />);
  expect(screen.getByText("boom")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "requeue" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { action: "requeue" } }));
});

test("an answered question shows who answered and offers no buttons", () => {
  renderPage(
    <QuestionCard
      question={question({ status: "answered", answered_by: "user", answered_via: "web" })}
    />,
  );
  expect(screen.getByText("Answered by user via web.")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
});
```

`switchboard/web-ui/src/pages/Questions.test.tsx` (new file):

```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { question, run } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionPage, Questions } from "./Questions";

const inbox = {
  questions: [
    question({ id: "q_1" }),
    question({ id: "q_2", body: { tool: "Write", input: { file_path: "x.py" } } }),
  ],
  runs: [run()],
};

test("j/k move the selection and a/d answer the selected question", async () => {
  const calls = mockApi({
    "GET /api/inbox": () => json(inbox),
    "POST /api/questions/q_2/answer": () => json(question({ id: "q_2" })),
  });
  renderPage(<Questions />);
  const cards = await screen.findAllByRole("article");
  expect(cards[0]).toHaveClass("focused");
  await userEvent.keyboard("j");
  expect(cards[1]).toHaveClass("focused");
  await userEvent.keyboard("d");
  await waitFor(() =>
    expect(calls.find((c) => c.method === "POST")).toMatchObject({
      path: "/api/questions/q_2/answer",
      body: { answer: { allow: false } },
    }),
  );
});

test("a single question page (the push notification link)", async () => {
  mockApi({ "GET /api/questions/q_7": () => json(question({ id: "q_7" })) });
  renderPage(<QuestionPage />, { path: "/questions/q_7", route: "/questions/:questionId" });
  expect(await screen.findByText("Claude wants to push")).toBeInTheDocument();
});
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard/web-ui && npx vitest run src/components/QuestionCard.test.tsx src/pages/Questions.test.tsx`
Expected: both files fail with `Failed to resolve import "./QuestionCard"` / `"./Questions"`.

- [ ] **Step 4: Implement**

`switchboard/web-ui/src/components/QuestionCard.tsx` (new file):

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router";
import { api, unwrap } from "../api/client";
import { keys } from "../api/queries";
import type { Question } from "../api/types";
import { useHotkeys } from "../lib/hotkeys";

type Answer = Record<string, unknown>;

interface DecisionOption {
  label: string;
  description?: string;
}

interface DecisionQuestion {
  question: string;
  header?: string;
  options?: DecisionOption[];
  multiSelect?: boolean;
}

const TITLES: Record<string, string> = {
  permission: "Permission",
  approval: "Approval",
  decision: "Decision",
  routine: "Question",
  failure: "Run failed",
};

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

export function useAnswer(questionId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (answer: Answer) =>
      unwrap(
        api.POST("/api/questions/{question_id}/answer", {
          params: { path: { question_id: questionId } },
          body: { answer },
        }),
      ),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: keys.inbox });
      void client.invalidateQueries({ queryKey: keys.overview });
      void client.invalidateQueries({ queryKey: keys.question(questionId) });
    },
  });
}

interface Props {
  question: Question;
  /** The keyboard-selected card: `a` / `d` answer it (permission, approval). */
  focused?: boolean;
  showRunLink?: boolean;
}

export function QuestionCard({ question, focused = false, showRunLink = true }: Props) {
  const answer = useAnswer(question.id);
  const body = question.body;
  const pending = question.status === "pending";
  const yesNo = question.kind === "permission" || question.kind === "approval";
  const send = (value: Answer) => {
    if (pending && !answer.isPending) answer.mutate(value);
  };
  useHotkeys(
    { a: () => send({ allow: true }), d: () => send({ allow: false }) },
    focused && yesNo && pending,
  );

  return (
    <article
      className={`card question${focused ? " focused" : ""}`}
      aria-label={`${TITLES[question.kind] ?? question.kind} question`}
      data-question-id={question.id}
    >
      <header className="row">
        <strong>{TITLES[question.kind] ?? question.kind}</strong>
        {showRunLink && (
          <Link className="muted" to={`/runs/${question.run_id}`}>
            run {question.run_id}
          </Link>
        )}
      </header>
      {question.kind === "permission" && <Permission body={body} />}
      {question.kind === "approval" && <Approval body={body} />}
      {question.kind === "failure" && <Failure body={body} />}
      {question.kind === "routine" && <p>{str(body.question) || str(body.text)}</p>}

      {!pending && (
        <p className="muted">
          {question.status === "cancelled"
            ? "Cancelled."
            : `Answered by ${question.answered_by} via ${question.answered_via}.`}
        </p>
      )}
      {pending && yesNo && (
        <div className="actions">
          <button type="button" className="primary" onClick={() => send({ allow: true })}>
            Allow{focused && <kbd>a</kbd>}
          </button>
          <button type="button" className="danger" onClick={() => send({ allow: false })}>
            Deny{focused && <kbd>d</kbd>}
          </button>
        </div>
      )}
      {pending && question.kind === "failure" && (
        <div className="actions">
          {(Array.isArray(body.actions) ? body.actions : []).map((action) => (
            <button key={String(action)} type="button" onClick={() => send({ action })}>
              {String(action)}
            </button>
          ))}
        </div>
      )}
      {pending && question.kind === "decision" && (
        <DecisionForm body={body} disabled={answer.isPending} onSubmit={send} />
      )}
      {question.kind === "routine" && pending && (
        <p className="muted">The orchestrator answers routine questions.</p>
      )}
      {answer.error && (
        <p role="alert" className="error">
          {answer.error.message}
        </p>
      )}
    </article>
  );
}

function Permission({ body }: { body: Record<string, unknown> }) {
  return (
    <>
      {str(body.title) && <p>{str(body.title)}</p>}
      <p>
        Tool: <code>{str(body.tool)}</code>
      </p>
      <pre className="input">{JSON.stringify(body.input ?? {}, null, 2)}</pre>
    </>
  );
}

function Approval({ body }: { body: Record<string, unknown> }) {
  return (
    <>
      <p>{str(body.title) || "Approve?"}</p>
      {str(body.text) && <pre className="input">{str(body.text)}</pre>}
    </>
  );
}

function Failure({ body }: { body: Record<string, unknown> }) {
  return (
    <>
      <p>
        <code>{str(body.error_kind)}</code>
      </p>
      {str(body.detail) && <pre className="input">{str(body.detail)}</pre>}
    </>
  );
}

function DecisionForm({
  body,
  disabled,
  onSubmit,
}: {
  body: Record<string, unknown>;
  disabled: boolean;
  onSubmit: (answer: Answer) => void;
}) {
  const questions = (Array.isArray(body.questions) ? body.questions : []) as DecisionQuestion[];
  const [chosen, setChosen] = useState<string[][]>(() => questions.map(() => []));
  const [other, setOther] = useState<string[]>(() => questions.map(() => ""));

  const toggle = (index: number, label: string, multi: boolean) =>
    setChosen((all) =>
      all.map((labels, i) => {
        if (i !== index) return labels;
        if (!multi) return [label];
        return labels.includes(label) ? labels.filter((l) => l !== label) : [...labels, label];
      }),
    );

  const submit = () => {
    const answers: Record<string, string> = {};
    questions.forEach((q, i) => {
      answers[q.question] = other[i]?.trim() || (chosen[i] ?? []).join(", ");
    });
    onSubmit({ answers });
  };

  const complete = questions.every((_, i) => (chosen[i] ?? []).length > 0 || other[i]?.trim());

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      {questions.map((q, i) => (
        <fieldset key={q.question}>
          <legend>
            {q.header && <span className="muted">{q.header}: </span>}
            {q.question}
          </legend>
          {(q.options ?? []).map((option) => (
            <label key={option.label} className="option">
              <input
                type={q.multiSelect ? "checkbox" : "radio"}
                name={`q${i}`}
                checked={(chosen[i] ?? []).includes(option.label)}
                onChange={() => toggle(i, option.label, Boolean(q.multiSelect))}
              />
              {option.label}
              {option.description && <span className="muted"> — {option.description}</span>}
            </label>
          ))}
          <input
            type="text"
            aria-label={`Other answer to: ${q.question}`}
            placeholder="Other…"
            value={other[i] ?? ""}
            onChange={(event) =>
              setOther((all) => all.map((v, j) => (j === i ? event.target.value : v)))
            }
          />
        </fieldset>
      ))}
      <button type="submit" className="primary" disabled={disabled || !complete}>
        Answer
      </button>
    </form>
  );
}
```

`switchboard/web-ui/src/pages/Questions.tsx` (new file):

```tsx
import { useState } from "react";
import { useParams } from "react-router";
import { useInbox, useQuestion } from "../api/queries";
import { QuestionCard } from "../components/QuestionCard";
import { step, useHotkeys } from "../lib/hotkeys";

/** Every pending question; j/k select, a/d allow or deny the selected one. */
export function Questions() {
  const inbox = useInbox();
  const [selected, setSelected] = useState(0);
  const questions = inbox.data?.questions ?? [];
  const index = Math.min(selected, Math.max(questions.length - 1, 0));
  useHotkeys({
    j: () => setSelected(step(index, 1, questions.length)),
    k: () => setSelected(step(index, -1, questions.length)),
  });

  if (inbox.isPending) return <p className="muted">Loading…</p>;
  if (inbox.isError) return <p role="alert">{inbox.error.message}</p>;
  return (
    <section aria-labelledby="questions-heading">
      <h2 id="questions-heading">Waiting on you ({questions.length})</h2>
      {questions.length === 0 && <p className="muted">Nothing waiting.</p>}
      <p className="muted small hint">
        <kbd>j</kbd>/<kbd>k</kbd> select · <kbd>a</kbd> allow · <kbd>d</kbd> deny
      </p>
      {questions.map((question, i) => (
        <QuestionCard key={question.id} question={question} focused={i === index} />
      ))}
    </section>
  );
}

/** One question (the push notification's link). */
export function QuestionPage() {
  const { questionId = "" } = useParams();
  const question = useQuestion(questionId);
  if (question.isPending) return <p className="muted">Loading…</p>;
  if (question.isError) return <p role="alert">{question.error.message}</p>;
  return <QuestionCard question={question.data} focused />;
}
```

`switchboard/web-ui/src/App.tsx`:

```diff
 import { Overview } from "./pages/Overview";
+import { QuestionPage, Questions } from "./pages/Questions";
@@
           <Route path="/" element={<Overview />} />
+          <Route path="/questions" element={<Questions />} />
+          <Route path="/questions/:questionId" element={<QuestionPage />} />
```

- [ ] **Step 5: Run the checks to see them pass**

Run: `cd switchboard/web-ui && npx tsc --noEmit && npx vitest run`
Expected: no TypeScript output; `Test Files  8 passed (8)`, `Tests  30 passed (30)`.

- [ ] **Step 6: Commit**

```bash
cd switchboard/web-ui
git add src/components/QuestionCard.tsx src/components/QuestionCard.test.tsx src/pages/Questions.tsx \
  src/pages/Questions.test.tsx src/App.tsx
git commit -m "feat(switchboard): dashboard questions with keyboard answers

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 12: Run detail — live activity feed, files changed, steering

**Files:**
- Create: `switchboard/web-ui/src/components/ActivityFeed.tsx`, `switchboard/web-ui/src/pages/RunDetail.tsx`
- Modify: `switchboard/web-ui/src/App.tsx` (route `/runs/:runId`)
- Test: `switchboard/web-ui/src/pages/RunDetail.test.tsx`

**Interfaces:**
- Consumes: `useRun`, `useTask`, `useActivity`, `useFiles`, `useInbox`, `keys`, `api`, `unwrap`, `describeEvent`, `appendActivity` (through `LiveEventsProvider`) (Task 9); `QuestionCard` (Task 11); `GET /api/runs/{id}`, `GET /api/runs/{id}/activity?before=&limit=`, `GET /api/runs/{id}/files`, `POST /api/runs/{id}/send {text, mode}`, `POST /api/runs/{id}/interrupt`, `POST /api/runs/{id}/stop` (Task 5).
- Produces: `ActivityFeed({ events: ApiEvent[] })` (`<ol aria-label="Activity">`, assistant text as pre-wrapped text, tool calls and status lines as code, `run.session` hidden); `RunDetail()` — header (task link, ids, branch, status), the run's pending question (focused: `a`/`d` work here), "Load older" paging, the feed (live: new run events are appended by `LiveEventsProvider` without a refetch), a steering form (Send, Interrupt and send), Interrupt, Stop (with `window.confirm`), "Files changed" (`+added −deleted`, `binary`, `new`, "and N more").

- [ ] **Step 1: Write down the failure modes**

1. Live events are missing until a reload, or a resent event appears twice, or every event refetches the whole page.
2. "Load older" loses or repeats lines, or stays visible at the beginning.
3. Files: binary or untracked files shown as `+null`, truncation hidden.
4. Send clears the box on failure, or interrupt mode is lost; Stop without confirmation.
5. The run's pending question is only answerable on another page.

- [ ] **Step 2: Write the failing tests**

`switchboard/web-ui/src/pages/RunDetail.test.tsx` (new file):

```tsx
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { event, question, run, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { RunDetail } from "./RunDetail";

function api(overrides = {}) {
  return mockApi({
    "GET /api/runs/r_1": () => json({ ...run(), events: [] }),
    "GET /api/tasks/t_1": () => json({ ...task({ status: "active" }), runs: [run()], events: [] }),
    "GET /api/runs/r_1/activity": (_body, url) =>
      url.searchParams.get("before")
        ? json({ events: [event({ id: 1, data: { text: "very first" } })], next_before: null })
        : json({ events: [event({ id: 2 })], next_before: 2 }),
    "GET /api/runs/r_1/files": () =>
      json({
        base: "abc",
        total: 2,
        error: null,
        files: [
          { path: "README.md", added: 3, deleted: 1, untracked: false },
          { path: "notes.md", added: null, deleted: null, untracked: true },
        ],
      }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    ...overrides,
  });
}

function open() {
  return renderPage(<RunDetail />, { path: "/runs/r_1", route: "/runs/:runId" });
}

test("shows the activity, then appends live events once without refetching", async () => {
  const calls = api();
  open();
  expect(await screen.findByText("Reading the code")).toBeInTheDocument();
  expect(await screen.findByRole("link", { name: "Fix the README" })).toBeInTheDocument();
  const tool = event({ id: 3, kind: "run.tool", data: { tool: "Bash", summary: "uv run pytest" } });
  act(() => {
    latestSource().emit(tool);
    latestSource().emit(tool); // a reconnect may resend it
  });
  expect(await screen.findAllByText("Bash: uv run pytest")).toHaveLength(1);
  const activityFetches = calls.filter((c) => c.path.startsWith("/api/runs/r_1/activity"));
  expect(activityFetches).toHaveLength(1);
});

test("older activity loads on demand", async () => {
  api();
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  expect(await screen.findByText("very first")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
});

test("files changed are listed", async () => {
  api();
  open();
  const files = await screen.findByRole("list", { name: "Files changed" });
  await waitFor(() => expect(files).toHaveTextContent("README.md +3 −1"));
  expect(files).toHaveTextContent("notes.md new");
});

test("send, interrupt-and-send and stop (with confirmation)", async () => {
  const calls = api({
    "POST /api/runs/r_1/send": () => json({ status: "sent" }),
    "POST /api/runs/r_1/stop": () => json(run({ status: "stopped" })),
  });
  open();
  const box = await screen.findByLabelText("Message to the agent");
  await userEvent.type(box, "Also update the docs");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.find((c) => c.path === "/api/runs/r_1/send")?.body).toEqual({
    text: "Also update the docs",
    mode: "queue",
  });
  await userEvent.type(box, "Stop that");
  await userEvent.click(screen.getByRole("button", { name: "Interrupt and send" }));
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/runs/r_1/send").at(-1)?.body).toEqual({
      text: "Stop that",
      mode: "interrupt",
    }),
  );
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false);
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  expect(calls.some((c) => c.path === "/api/runs/r_1/stop")).toBe(false);
  confirm.mockReturnValueOnce(true);
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/runs/r_1/stop")).toBe(true));
});

test("a pending question for this run is answerable here", async () => {
  api({
    "GET /api/inbox": () => json({ questions: [question({ run_id: "r_1" })], runs: [] }),
  });
  open();
  expect(await screen.findByRole("button", { name: /Allow/ })).toBeInTheDocument();
});
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard/web-ui && npx vitest run src/pages/RunDetail.test.tsx`
Expected: `Failed to resolve import "./RunDetail"`.

- [ ] **Step 4: Implement**

`switchboard/web-ui/src/components/ActivityFeed.tsx` (new file):

```tsx
import type { ApiEvent } from "../api/types";
import { describeEvent } from "../lib/format";

const HIDDEN = new Set(["run.session"]);

/** A run's activity: assistant text and tool calls as they happen. */
export function ActivityFeed({ events }: { events: ApiEvent[] }) {
  const shown = events.filter((e) => !HIDDEN.has(e.kind));
  if (!shown.length) return <p className="muted">No activity yet.</p>;
  return (
    <ol className="feed" aria-label="Activity">
      {shown.map((event) => (
        <li key={event.id} className={`feed-${event.kind.replace(".", "-")}`}>
          <time dateTime={event.at}>{event.at.slice(11, 19)}</time>
          {event.kind === "run.message" ? (
            <p className="message">{describeEvent(event)}</p>
          ) : (
            <code>{describeEvent(event)}</code>
          )}
        </li>
      ))}
    </ol>
  );
}
```

`switchboard/web-ui/src/pages/RunDetail.tsx` (new file):

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router";
import { api, unwrap } from "../api/client";
import { keys, useActivity, useFiles, useInbox, useRun, useTask } from "../api/queries";
import type { ApiEvent } from "../api/types";
import { ActivityFeed } from "../components/ActivityFeed";
import { QuestionCard } from "../components/QuestionCard";

export function RunDetail() {
  const { runId = "" } = useParams();
  const client = useQueryClient();
  const run = useRun(runId);
  const task = useTask(run.data?.task_id ?? "");
  const activity = useActivity(runId);
  const files = useFiles(runId);
  const inbox = useInbox();
  const [older, setOlder] = useState<ApiEvent[]>([]);
  const [olderCursor, setOlderCursor] = useState<number | null | undefined>(undefined);
  const [text, setText] = useState("");

  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.run(runId) });
    void client.invalidateQueries({ queryKey: keys.overview });
  };
  const send = useMutation({
    mutationFn: (mode: "queue" | "interrupt") =>
      unwrap(
        api.POST("/api/runs/{run_id}/send", {
          params: { path: { run_id: runId } },
          body: { text, mode },
        }),
      ),
    onSuccess: () => setText(""),
    onSettled: refresh,
  });
  const interrupt = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/runs/{run_id}/interrupt", { params: { path: { run_id: runId } } })),
    onSettled: refresh,
  });
  const stop = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/runs/{run_id}/stop", { params: { path: { run_id: runId } } })),
    onSettled: refresh,
  });
  const loadOlder = useMutation({
    mutationFn: (before: number) =>
      unwrap(
        api.GET("/api/runs/{run_id}/activity", {
          params: { path: { run_id: runId }, query: { before, limit: 100 } },
        }),
      ),
    onSuccess: (page) => {
      setOlder((events) => [...page.events, ...events]);
      setOlderCursor(page.next_before ?? null);
    },
  });

  if (run.isPending) return <p className="muted">Loading…</p>;
  if (run.isError) return <p role="alert">{run.error.message}</p>;
  const r = run.data;
  const closed = r.status === "done" || r.status === "stopped";
  const pending = inbox.data?.questions.find((q) => q.run_id === runId);
  const cursor = olderCursor === undefined ? activity.data?.next_before : olderCursor;
  const error = send.error ?? interrupt.error ?? stop.error;

  return (
    <div className="panes two">
      <section aria-labelledby="run-heading">
        <h2 id="run-heading">
          {task.data ? <Link to={`/tasks/${task.data.id}`}>{task.data.title}</Link> : r.task_id}
        </h2>
        <p className="muted">
          {r.id} · {r.runtime} · {r.account} · branch <code>{r.branch}</code> ·{" "}
          <span className={`badge status-${r.status}`}>{r.status}</span>
        </p>
        {pending && <QuestionCard question={pending} focused showRunLink={false} />}
        {cursor != null && (
          <button type="button" onClick={() => loadOlder.mutate(cursor)}>
            Load older
          </button>
        )}
        <ActivityFeed events={[...older, ...(activity.data?.events ?? [])]} />
      </section>

      <section aria-labelledby="steer-heading">
        <h2 id="steer-heading">Steer</h2>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (text.trim()) send.mutate("queue");
          }}
        >
          <textarea
            aria-label="Message to the agent"
            value={text}
            rows={4}
            disabled={closed}
            onChange={(event) => setText(event.target.value)}
          />
          <div className="actions">
            <button type="submit" className="primary" disabled={closed || !text.trim()}>
              Send
            </button>
            <button
              type="button"
              disabled={closed || !text.trim()}
              onClick={() => send.mutate("interrupt")}
            >
              Interrupt and send
            </button>
          </div>
        </form>
        <div className="actions">
          <button
            type="button"
            disabled={r.status !== "running"}
            onClick={() => interrupt.mutate()}
          >
            Interrupt
          </button>
          <button
            type="button"
            className="danger"
            disabled={closed}
            onClick={() => {
              if (window.confirm("Stop this run for good?")) stop.mutate();
            }}
          >
            Stop
          </button>
        </div>
        {error && <p role="alert">{error.message}</p>}

        <h2>Files changed</h2>
        {files.data?.error && <p className="muted">{files.data.error}</p>}
        {files.data && !files.data.error && files.data.files.length === 0 && (
          <p className="muted">No changes yet.</p>
        )}
        <ul className="files" aria-label="Files changed">
          {files.data?.files.map((file) => (
            <li key={file.path}>
              <code>{file.path}</code>{" "}
              <span className="muted">
                {file.untracked
                  ? "new"
                  : file.added === null
                    ? "binary"
                    : `+${file.added} −${file.deleted}`}
              </span>
            </li>
          ))}
        </ul>
        {files.data && files.data.total > files.data.files.length && (
          <p className="muted">and {files.data.total - files.data.files.length} more</p>
        )}
      </section>
    </div>
  );
}
```

`switchboard/web-ui/src/App.tsx`:

```diff
 import { QuestionPage, Questions } from "./pages/Questions";
+import { RunDetail } from "./pages/RunDetail";
@@
           <Route path="/questions/:questionId" element={<QuestionPage />} />
+          <Route path="/runs/:runId" element={<RunDetail />} />
```

- [ ] **Step 5: Run the checks to see them pass**

Run: `cd switchboard/web-ui && npx tsc --noEmit && npx vitest run`
Expected: no TypeScript output; `Test Files  9 passed (9)`, `Tests  35 passed (35)`.

- [ ] **Step 6: Commit**

```bash
cd switchboard/web-ui
git add src/components/ActivityFeed.tsx src/pages/RunDetail.tsx src/pages/RunDetail.test.tsx src/App.tsx
git commit -m "feat(switchboard): dashboard run detail: live activity, files changed, steering

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

### Task 13: Orchestrator chat, new task form, task detail

**Files:**
- Create: `switchboard/web-ui/src/pages/Chat.tsx`, `switchboard/web-ui/src/pages/NewTask.tsx`, `switchboard/web-ui/src/pages/TaskDetail.tsx`
- Modify: `switchboard/web-ui/src/App.tsx` (routes `/tasks/new`, `/tasks/:taskId`, `/chat`)
- Test: `switchboard/web-ui/src/pages/Chat.test.tsx`, `switchboard/web-ui/src/pages/NewTask.test.tsx`, `switchboard/web-ui/src/pages/TaskDetail.test.tsx`

**Interfaces:**
- Consumes: `useConversation`, `useRepos`, `useTask`, `keys`, `api`, `unwrap`, `useLiveEvents`, `describeEvent` (Task 9); `GET /api/conversation?before=&limit=`, `POST /api/chat {text}` (202; 409 when the orchestrator is off), `GET /api/repos`, `POST /api/tasks {title, repo, body, runtime, start, queue}`, `GET /api/tasks/{id}`, `POST /api/tasks/{id}/queue`, `POST /api/tasks/{id}/close {status}` (Tasks 4–5); `message.recorded` and `orchestrator.tool` events (Tasks 2–3).
- Produces: `Chat()` — the conversation (Telegram and dashboard messages, mine on the right), "Load older", a composer (`Ctrl`/`Cmd`+`Enter` sends), a disabled composer with a notice when `orchestrator_on` is false, and "Working: <tool> <summary>" while the orchestrator acts (cleared by its reply, by its `reply_to_user` tool event, or after 60 s); `NewTask()` — title, repository, body, and Start now / Add to queue / Save as draft, then opens the task; `TaskDetail()` — task, runs, timeline, Queue (draft), Done / Cancel task (with confirmation).

- [ ] **Step 1: Write down the failure modes**

1. The orchestrator's reply only shows after a reload (`message.recorded` not refetching the conversation).
2. **"Working: reply_to_user …" stays under the answer**: Core records the reply's message inside the `reply_to_user` tool and the tool's `orchestrator.tool` event only after it returns, so the indicator would be set again after the reply cleared it (Review Focus 5; the Playwright flow failed 4 of 8 runs on it before this was pinned).
3. With the orchestrator off the composer accepts text that goes nowhere.
4. New task: the wrong mode is sent (`start` and `queue` both true), a server reason (`no account configured`) is hidden, or the form does not open the new task.
5. Closing a task without confirmation.

- [ ] **Step 2: Write the failing tests**

`switchboard/web-ui/src/pages/Chat.test.tsx` (new file):

```tsx
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { event, message } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Chat } from "./Chat";

const page = {
  messages: [
    message({ id: "m_1", text: "what is running?" }),
    message({ id: "m_2", direction: "orch_to_user", channel: "telegram", text: "Two runs." }),
  ],
  next_before: null,
  orchestrator_on: true,
};

test("history, sending, and replies arriving live", async () => {
  let replies = page.messages;
  const calls = mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  expect(await screen.findByText("Two runs.")).toBeInTheDocument();
  const box = screen.getByLabelText("Message to the orchestrator");
  await userEvent.type(box, "start the changelog task{Control>}{Enter}{/Control}");
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    text: "start the changelog task",
  });
  act(() =>
    latestSource().emit(
      event({
        id: 20,
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "start_run", summary: "task_id=t_2", ok: true },
      }),
    ),
  );
  expect(await screen.findByRole("status")).toHaveTextContent("Working: start_run task_id=t_2");
  replies = [...page.messages, message({ id: "m_3", direction: "orch_to_user", text: "Started." })];
  act(() =>
    latestSource().emit(
      event({
        id: 21,
        subject_type: "message",
        subject_id: "m_3",
        kind: "message.recorded",
        data: { direction: "orch_to_user", channel: "web" },
      }),
    ),
  );
  expect(await screen.findByText("Started.")).toBeInTheDocument();
  expect(screen.queryByText(/Working:/)).toBeNull();
  // The reply tool's own event arrives after the reply: it must not bring
  // back "Working: reply_to_user ..." under the answer.
  act(() =>
    latestSource().emit(
      event({
        id: 22,
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "reply_to_user", summary: "text=Started.", ok: true },
      }),
    ),
  );
  expect(screen.queryByText(/Working:/)).toBeNull();
});

test("with the orchestrator off the composer is disabled", async () => {
  mockApi({ "GET /api/conversation": () => json({ ...page, orchestrator_on: false }) });
  renderPage(<Chat />);
  expect(await screen.findByText(/The orchestrator is off/)).toBeInTheDocument();
  expect(screen.getByLabelText("Message to the orchestrator")).toBeDisabled();
});
```

`switchboard/web-ui/src/pages/NewTask.test.tsx` (new file):

```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { NewTask } from "./NewTask";

test("creates a task in the chosen mode and opens it", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "POST /api/tasks": () => json(task({ id: "t_new", status: "queued" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Add a changelog");
  await userEvent.type(screen.getByLabelText("What should the agent do?"), "Keep a Changelog");
  await userEvent.click(screen.getByRole("button", { name: "Add to queue" }));
  await waitFor(() =>
    expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_new"),
  );
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    title: "Add a changelog",
    repo: "app",
    body: "Keep a Changelog",
    runtime: "claude",
    start: false,
    queue: true,
  });
});

test("server validation errors are shown", async () => {
  mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "POST /api/tasks": () => json({ detail: "no account configured for runtime 'claude'" }, 422),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "X");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("no account configured");
});
```

`switchboard/web-ui/src/pages/TaskDetail.test.tsx` (new file):

```tsx
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { run, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { TaskDetail } from "./TaskDetail";

test("runs, timeline and closing with confirmation", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...task({ status: "active", branch: "sb/t_1" }),
        runs: [run({ status: "idle" })],
        events: [{ at: "2026-10-01T12:00:00+00:00", kind: "task.status", status: "active" }],
      }),
    "POST /api/tasks/t_1/close": () => json(task({ status: "done" })),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  expect(await screen.findByRole("link", { name: "r_1" })).toHaveAttribute("href", "/runs/r_1");
  expect(screen.getByText("task.status → active")).toBeInTheDocument();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  await userEvent.click(screen.getByRole("button", { name: "Done" }));
  await waitFor(() =>
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({ status: "done" }),
  );
});
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard/web-ui && npx vitest run src/pages/Chat.test.tsx src/pages/NewTask.test.tsx src/pages/TaskDetail.test.tsx`
Expected: three files fail with `Failed to resolve import "./Chat"`, `"./NewTask"`, `"./TaskDetail"`.

- [ ] **Step 4: Implement**

`switchboard/web-ui/src/pages/Chat.tsx` (new file):

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, useConversation } from "../api/queries";
import type { Message } from "../api/types";
import { describeEvent } from "../lib/format";
import { useLiveEvents } from "../live/LiveEvents";

/** The orchestrator conversation (Telegram and dashboard messages alike). */
export function Chat() {
  const client = useQueryClient();
  const conversation = useConversation();
  const [text, setText] = useState("");
  const [older, setOlder] = useState<Message[]>([]);
  const [olderCursor, setOlderCursor] = useState<string | null | undefined>(undefined);
  const [working, setWorking] = useState<string | null>(null);

  // "Working: <tool>" while the orchestrator acts. Its reply ends the turn;
  // the reply_to_user tool event lands after the reply's message, so it must
  // clear the line too, and a silent turn clears it after a minute.
  useLiveEvents((event) => {
    if (event.kind === "orchestrator.tool") {
      setWorking(event.data.tool === "reply_to_user" ? null : describeEvent(event));
    }
    if (event.kind === "message.recorded" && event.data.direction === "orch_to_user") {
      setWorking(null);
    }
  });
  useEffect(() => {
    if (working === null) return;
    const timer = setTimeout(() => setWorking(null), 60_000);
    return () => clearTimeout(timer);
  }, [working]);

  const post = useMutation({
    mutationFn: (message: string) => unwrap(api.POST("/api/chat", { body: { text: message } })),
    onSuccess: () => setText(""),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.conversation }),
  });
  const loadOlder = useMutation({
    mutationFn: (before: string) =>
      unwrap(api.GET("/api/conversation", { params: { query: { before, limit: 50 } } })),
    onSuccess: (page) => {
      setOlder((messages) => [...page.messages, ...messages]);
      setOlderCursor(page.next_before ?? null);
    },
  });

  if (conversation.isPending) return <p className="muted">Loading…</p>;
  if (conversation.isError) return <p role="alert">{conversation.error.message}</p>;
  const page = conversation.data;
  const cursor = olderCursor === undefined ? page.next_before : olderCursor;
  const submit = () => {
    if (text.trim() && !post.isPending) post.mutate(text.trim());
  };

  return (
    <section className="chat" aria-labelledby="chat-heading">
      <h2 id="chat-heading">Orchestrator</h2>
      {!page.orchestrator_on && (
        <p role="status" className="muted">
          The orchestrator is off. Questions and runs still work here.
        </p>
      )}
      {cursor != null && (
        <button type="button" onClick={() => loadOlder.mutate(cursor)}>
          Load older
        </button>
      )}
      <ol className="messages" aria-label="Conversation">
        {uniqueById([...older, ...page.messages]).map((m) => (
          <li key={m.id} className={m.direction === "user_to_orch" ? "mine" : "theirs"}>
            <p>{m.text}</p>
            <span className="muted small">
              {m.channel} · {m.created_at.slice(11, 16)}
            </span>
          </li>
        ))}
      </ol>
      {working && (
        <p className="muted small" role="status">
          Working: {working}
        </p>
      )}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        <textarea
          aria-label="Message to the orchestrator"
          rows={3}
          value={text}
          disabled={!page.orchestrator_on}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
              event.preventDefault();
              submit();
            }
          }}
        />
        <button type="submit" className="primary" disabled={!page.orchestrator_on || !text.trim()}>
          Send
        </button>
      </form>
      {post.error && <p role="alert">{post.error.message}</p>}
    </section>
  );
}

function uniqueById(messages: Message[]): Message[] {
  const seen = new Set<string>();
  return messages.filter((m) => !seen.has(m.id) && Boolean(seen.add(m.id)));
}
```

`switchboard/web-ui/src/pages/NewTask.tsx` (new file):

```tsx
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import { useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { useRepos } from "../api/queries";

type Then = "start" | "queue" | "draft";

export function NewTask() {
  const navigate = useNavigate();
  const repos = useRepos();
  const [title, setTitle] = useState("");
  const [repo, setRepo] = useState("");
  const [body, setBody] = useState("");
  const create = useMutation({
    mutationFn: (then: Then) =>
      unwrap(
        api.POST("/api/tasks", {
          body: {
            title: title.trim(),
            repo: repo || repos.data?.[0]?.alias || "",
            body,
            runtime: "claude",
            start: then === "start",
            queue: then === "queue",
          },
        }),
      ),
    onSuccess: (task) => void navigate(`/tasks/${task.id}`),
  });
  const ready = title.trim() !== "" && (repo !== "" || Boolean(repos.data?.length));

  return (
    <section aria-labelledby="new-heading">
      <h2 id="new-heading">New task</h2>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (ready) create.mutate("start");
        }}
      >
        <label>
          Title
          <input
            value={title}
            maxLength={200}
            required
            onChange={(event) => setTitle(event.target.value)}
          />
        </label>
        <label>
          Repository
          <select value={repo} onChange={(event) => setRepo(event.target.value)}>
            {(repos.data ?? []).map((r) => (
              <option key={r.alias} value={r.alias}>
                {r.alias} ({r.default_branch})
              </option>
            ))}
          </select>
        </label>
        <label>
          What should the agent do?
          <textarea rows={8} value={body} onChange={(event) => setBody(event.target.value)} />
        </label>
        <div className="actions">
          <button type="submit" className="primary" disabled={!ready || create.isPending}>
            Start now
          </button>
          <button
            type="button"
            disabled={!ready || create.isPending}
            onClick={() => create.mutate("queue")}
          >
            Add to queue
          </button>
          <button
            type="button"
            disabled={!ready || create.isPending}
            onClick={() => create.mutate("draft")}
          >
            Save as draft
          </button>
        </div>
        {create.error && <p role="alert">{create.error.message}</p>}
      </form>
    </section>
  );
}
```

`switchboard/web-ui/src/pages/TaskDetail.tsx` (new file):

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useParams } from "react-router";
import { api, unwrap } from "../api/client";
import { keys, useTask } from "../api/queries";

export function TaskDetail() {
  const { taskId = "" } = useParams();
  const client = useQueryClient();
  const task = useTask(taskId);
  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.task(taskId) });
    void client.invalidateQueries({ queryKey: keys.overview });
  };
  const queue = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/tasks/{task_id}/queue", { params: { path: { task_id: taskId } } })),
    onSettled: refresh,
  });
  const close = useMutation({
    mutationFn: (status: "done" | "cancelled") =>
      unwrap(
        api.POST("/api/tasks/{task_id}/close", {
          params: { path: { task_id: taskId } },
          body: { status },
        }),
      ),
    onSettled: refresh,
  });

  if (task.isPending) return <p className="muted">Loading…</p>;
  if (task.isError) return <p role="alert">{task.error.message}</p>;
  const t = task.data;
  const open = t.status !== "done" && t.status !== "cancelled";
  const error = queue.error ?? close.error;

  return (
    <div className="panes two">
      <section aria-labelledby="task-heading">
        <h2 id="task-heading">{t.title}</h2>
        <p className="muted">
          {t.id} · {t.repo} · <span className={`badge status-${t.status}`}>{t.status}</span>
          {t.branch && (
            <>
              {" · branch "}
              <code>{t.branch}</code>
            </>
          )}
        </p>
        {t.body && <pre className="input">{t.body}</pre>}
        <div className="actions">
          {t.status === "draft" && (
            <button type="button" className="primary" onClick={() => queue.mutate()}>
              Queue
            </button>
          )}
          {open && (
            <>
              <button
                type="button"
                onClick={() => {
                  if (window.confirm("Close this task as done?")) close.mutate("done");
                }}
              >
                Done
              </button>
              <button
                type="button"
                className="danger"
                onClick={() => {
                  if (window.confirm("Cancel this task?")) close.mutate("cancelled");
                }}
              >
                Cancel task
              </button>
            </>
          )}
        </div>
        {error && <p role="alert">{error.message}</p>}
        <h3>Runs</h3>
        {t.runs.length === 0 && <p className="muted">No runs yet.</p>}
        <ul>
          {t.runs.map((run) => (
            <li key={run.id}>
              <Link to={`/runs/${run.id}`}>{run.id}</Link>{" "}
              <span className={`badge status-${run.status}`}>{run.status}</span>{" "}
              <span className="muted">
                {run.role} · {run.runtime}
              </span>
            </li>
          ))}
        </ul>
      </section>
      <section aria-labelledby="timeline-heading">
        <h2 id="timeline-heading">Timeline</h2>
        <ol className="feed">
          {t.events.map((event, i) => (
            <li key={i}>
              <time>{String(event.at).slice(0, 19).replace("T", " ")}</time>
              <code>
                {String(event.kind)}
                {event.status ? ` → ${String(event.status)}` : ""}
                {event.error ? `: ${String(event.error)}` : ""}
              </code>
            </li>
          ))}
        </ol>
      </section>
    </div>
  );
}
```

`switchboard/web-ui/src/App.tsx`:

```diff
 import { useLiveStatus } from "./live/LiveEvents";
+import { Chat } from "./pages/Chat";
+import { NewTask } from "./pages/NewTask";
 import { Overview } from "./pages/Overview";
 import { QuestionPage, Questions } from "./pages/Questions";
 import { RunDetail } from "./pages/RunDetail";
+import { TaskDetail } from "./pages/TaskDetail";
@@
           <Route path="/runs/:runId" element={<RunDetail />} />
+          <Route path="/tasks/new" element={<NewTask />} />
+          <Route path="/tasks/:taskId" element={<TaskDetail />} />
+          <Route path="/chat" element={<Chat />} />
```

- [ ] **Step 5: Run the checks to see them pass**

Run: `cd switchboard/web-ui && npx tsc --noEmit && npx vitest run`
Expected: no TypeScript output; `Test Files  12 passed (12)`, `Tests  40 passed (40)`.

- [ ] **Step 6: Commit**

```bash
cd switchboard/web-ui
git add src/pages/Chat.tsx src/pages/Chat.test.tsx src/pages/NewTask.tsx src/pages/NewTask.test.tsx \
  src/pages/TaskDetail.tsx src/pages/TaskDetail.test.tsx src/App.tsx
git commit -m "feat(switchboard): dashboard orchestrator chat, new task form, task detail

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 14: PWA and Web Push in the browser — manifest, service worker, icons, Settings

**Files:**
- Create: `switchboard/web-ui/scripts/check-sw.mjs`, `switchboard/web-ui/scripts/make-icons.mjs`, `switchboard/web-ui/public/icons/icon-192.png` and `icon-512.png` (generated), `switchboard/web-ui/public/push-sw.js`, `switchboard/web-ui/src/push.ts`, `switchboard/web-ui/src/pages/Settings.tsx`
- Modify: `switchboard/web-ui/vite.config.ts` (PWA plugin), `switchboard/web-ui/package.json` (`build` runs the service-worker check; `icons` script), `switchboard/web-ui/src/App.tsx` (route `/settings`)
- Test: `switchboard/web-ui/src/pages/Settings.test.tsx`, `scripts/check-sw.mjs` (run by every `npm run build`)

**Interfaces:**
- Consumes: `useMe`, `usePush`, `useAccounts`, `keys`, `api`, `unwrap` (Task 9); `GET /api/me`, `GET /api/push` (`PushInfoOut`), `POST /api/push/subscriptions` (`PushSubscription.toJSON()`), `POST /api/push/unsubscribe {endpoint}`, `POST /api/push/test`, `GET /api/accounts`, `POST /auth/logout` (Tasks 4–7); the notification payload `{title, body, url, tag}` of `Notification.payload()` (Task 7); the static serving rules of Task 8 (`/app/sw.js`, `/app/manifest.webmanifest`, `/app/icons/*` need only the Tailscale header and are revalidated).
- Produces: `dist/sw.js` (workbox `generateSW`: precache `**/*.{js,css,html,png,webmanifest}`, one `NavigationRoute` to `/app/index.html` for `/app/*` that denies `/api/` and `/auth/`, no runtime routes, `importScripts("push-sw.js")`, registered by `dist/registerSW.js` with scope `/app/`); `dist/manifest.webmanifest` (name, `start_url`/`scope` `/app/`, `standalone`, 192 and 512 PNG icons); `public/push-sw.js` (`push` → `showNotification(title, {body, tag, icon, data: {url}})`, only `/app/` URLs; `notificationclick` → focus a window and navigate, else open one); `src/push.ts`: `pushSupported(): boolean`, `currentSubscription(): Promise<PushSubscription | null>`, `subscribe(publicKey: string): Promise<PushSubscriptionJSON>`; `Settings()` — signed-in email and Sign out, push on/off/test for this device (or why it cannot), accounts and run slots.

- [ ] **Step 1: Write down the failure modes**

1. The service worker answers `/api` or `/auth` (stale data, a cached 401, a sign-in that never reaches the server) or controls more than `/app/`.
2. The push handler opens an arbitrary URL from the payload.
3. The PWA cannot be installed (no 192/512 icons, wrong `start_url`/`scope`).
4. Settings offers "Notify this device" where the browser has no Push API (iPhone outside the home screen) instead of explaining.
5. An account shown as "cooling down" after its cooldown passed; a needs-re-login account shown as ready.

- [ ] **Step 2: Write the failing checks**

The service-worker rules are checked on the built file, by the build itself:

`switchboard/web-ui/scripts/check-sw.mjs` (new file):

```js
// Run after `vite build`: the generated service worker must never answer
// /api or /auth requests (no runtime caching, navigation fallback excludes
// them), must stay scoped to /app/, and must load the push handler.
import { readFileSync } from "node:fs";

const sw = readFileSync(new URL("../dist/sw.js", import.meta.url), "utf8");
const register = readFileSync(new URL("../dist/registerSW.js", import.meta.url), "utf8");
const problems = [];
const routes = sw.match(/registerRoute\(/g) ?? [];
if (routes.length !== 1 || !sw.includes("NavigationRoute")) {
  problems.push(`expected exactly one (navigation) route, found ${routes.length}`);
}
for (const strategy of ["NetworkFirst", "CacheFirst", "StaleWhileRevalidate", "NetworkOnly"]) {
  if (sw.includes(strategy)) problems.push(`unexpected runtime strategy ${strategy}`);
}
if (!sw.includes("denylist:[/^\\/api\\//,/^\\/auth\\//]")) {
  problems.push("navigation fallback must deny /api/ and /auth/");
}
if (!sw.includes('importScripts("push-sw.js")')) problems.push("push-sw.js is not imported");
if (!register.includes("scope: '/app/'")) problems.push("service worker scope is not /app/");
if (problems.length) {
  console.error(`dist/sw.js: ${problems.join("; ")}`);
  process.exit(1);
}
console.log("dist/sw.js: shell-only precache, /api and /auth untouched, scope /app/");
```

`switchboard/web-ui/src/pages/Settings.test.tsx` (new file):

```tsx
import { screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { Settings } from "./Settings";

test("accounts, sign-in state and push availability", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: true }),
    "GET /api/push": () => json({ enabled: true, public_key: "BKey", subscriptions: 1 }),
    "GET /api/accounts": () =>
      json({
        max_concurrent_runs: 2,
        active_runs: 1,
        accounts: [
          { alias: "claude-a", provider: "claude", max_runs: 1, cooldown_until: null,
            usable: true, active_runs: 1 },
          { alias: "claude-b", provider: "claude", max_runs: 1, cooldown_until: null,
            usable: false, active_runs: 0 },
        ],
      }),
  });
  renderPage(<Settings />);
  expect(await screen.findByText(/Signed in as me@example.com/)).toBeInTheDocument();
  expect(await screen.findByText("1 of 2 run slots in use")).toBeInTheDocument();
  expect(screen.getByText("needs re-login")).toBeInTheDocument();
  // jsdom has no PushManager: the page explains instead of offering buttons.
  expect(screen.getByText(/cannot receive push notifications/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Notify this device" })).toBeNull();
  expect(screen.getByText("1 device(s) subscribed.")).toBeInTheDocument();
});
```

In `switchboard/web-ui/package.json`, make every build run the check and add the icon script:

```diff
-    "build": "tsc --noEmit && vite build",
+    "build": "tsc --noEmit && vite build && node scripts/check-sw.mjs",
@@
-    "gen:api": "openapi-typescript openapi.json -o src/api/schema.d.ts"
+    "gen:api": "openapi-typescript openapi.json -o src/api/schema.d.ts",
+    "icons": "node scripts/make-icons.mjs"
```

- [ ] **Step 3: Run the checks to see them fail**

Run: `cd switchboard/web-ui && npx vitest run src/pages/Settings.test.tsx; npm run build`
Expected: `Failed to resolve import "./Settings"`; the build ends with `Error: ENOENT: no such file or directory, open '…/web-ui/dist/sw.js'` (no service worker yet).

- [ ] **Step 4: Generate the icons**

`switchboard/web-ui/scripts/make-icons.mjs` (new file):

```js
// Writes the PWA icons (public/icons/icon-192.png, icon-512.png): a dark
// square with three switch bars. Pure Node (zlib), no image tooling needed.
// Run once with `npm run icons` and commit the PNGs.
import { mkdirSync, writeFileSync } from "node:fs";
import { crc32, deflateSync } from "node:zlib";

const BG = [15, 17, 21];
const BAR = [122, 162, 255];
const KNOB = [231, 233, 238];

function pixel(x, y, size) {
  const u = x / size;
  const v = y / size;
  for (const [row, knob] of [[0.3, 0.68], [0.5, 0.32], [0.7, 0.6]]) {
    if (Math.abs(v - row) < 0.045 && u > 0.2 && u < 0.8) {
      return Math.hypot(u - knob, v - row) < 0.07 ? KNOB : BAR;
    }
    if (Math.hypot(u - knob, v - row) < 0.07) return KNOB;
  }
  return BG;
}

function chunk(type, data) {
  const head = Buffer.alloc(8);
  head.writeUInt32BE(data.length, 0);
  head.write(type, 4, "ascii");
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([head.subarray(4), data])), 0);
  return Buffer.concat([head, data, crc]);
}

function png(size) {
  const rows = [];
  for (let y = 0; y < size; y++) {
    const row = Buffer.alloc(1 + size * 3); // filter byte 0, then RGB
    for (let x = 0; x < size; x++) row.set(pixel(x, y, size), 1 + x * 3);
    rows.push(row);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr.set([8, 2, 0, 0, 0], 8); // 8-bit RGB, no interlace
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", deflateSync(Buffer.concat(rows))),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

const dir = new URL("../public/icons/", import.meta.url);
mkdirSync(dir, { recursive: true });
for (const size of [192, 512]) writeFileSync(new URL(`icon-${size}.png`, dir), png(size));
console.log("wrote public/icons/icon-192.png and icon-512.png");
```

Run: `cd switchboard/web-ui && npm run icons && file public/icons/*.png`
Expected: `wrote public/icons/icon-192.png and icon-512.png`, then `PNG image data, 192 x 192, 8-bit/color RGB, non-interlaced` and the same for 512 x 512. The PNGs are committed (they are inputs to the build, not build output). `zlib.crc32` needs Node ≥ 22.2.

- [ ] **Step 5: Implement the PWA**

Replace `switchboard/web-ui/vite.config.ts` with:

`switchboard/web-ui/vite.config.ts` (new file):

```ts
import react from "@vitejs/plugin-react";
import { VitePWA } from "vite-plugin-pwa";
import { defineConfig } from "vitest/config";

// The daemon serves the build under /app/ on its own origin. In `npm run dev`
// the API is proxied to a local daemon; VITE_DEV_LOGIN is sent as the
// Tailscale login header that `tailscale serve` adds in production.
const daemon = process.env.SWITCHBOARD_URL ?? "http://127.0.0.1:8700";
const devHeaders = { "Tailscale-User-Login": process.env.VITE_DEV_LOGIN ?? "" };

export default defineConfig({
  base: "/app/",
  plugins: [
    react(),
    VitePWA({
      registerType: "autoUpdate",
      injectRegister: "script-defer",
      includeManifestIcons: false, // the glob below already precaches them
      manifest: {
        name: "Switchboard",
        short_name: "Switchboard",
        description: "Watch and steer coding agents",
        start_url: "/app/",
        scope: "/app/",
        display: "standalone",
        background_color: "#0f1115",
        theme_color: "#0f1115",
        icons: [
          { src: "icons/icon-192.png", sizes: "192x192", type: "image/png" },
          {
            src: "icons/icon-512.png",
            sizes: "512x512",
            type: "image/png",
            purpose: "any",
          },
        ],
      },
      workbox: {
        // Precache the app shell only. No runtime caching: requests to /api
        // and /auth are never answered by the service worker (network only).
        globPatterns: ["**/*.{js,css,html,png,webmanifest}"],
        navigateFallback: "/app/index.html",
        navigateFallbackAllowlist: [/^\/app\//],
        navigateFallbackDenylist: [/^\/api\//, /^\/auth\//],
        runtimeCaching: [],
        importScripts: ["push-sw.js"],
        cleanupOutdatedCaches: true,
      },
    }),
  ],
  server: {
    proxy: {
      "/api": { target: daemon, headers: devHeaders },
      "/auth": { target: daemon, headers: devHeaders },
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    restoreMocks: true,
  },
});
```

`switchboard/web-ui/public/push-sw.js` (new file):

```js
/* Imported by the generated service worker (workbox importScripts).
   Shows a Web Push notification and opens its dashboard link on click.
   The payload is {title, body, url, tag}; only same-origin /app/ links open. */

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = {};
  }
  const url = typeof data.url === "string" && data.url.startsWith("/app/") ? data.url : "/app/";
  event.waitUntil(
    self.registration.showNotification(String(data.title || "Switchboard"), {
      body: String(data.body || ""),
      tag: String(data.tag || "switchboard"),
      icon: "/app/icons/icon-192.png",
      data: { url },
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL(event.notification.data?.url || "/app/", self.location.origin).href;
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windows) => {
      for (const client of windows) {
        if ("navigate" in client && client.url.startsWith(self.location.origin)) {
          return client.focus().then(() => client.navigate(url));
        }
      }
      return self.clients.openWindow(url);
    }),
  );
});
```

- [ ] **Step 6: Implement push subscription and the Settings page**

`switchboard/web-ui/src/push.ts` (new file):

```ts
/** Browser side of Web Push: subscribe this device with the daemon's key. */

export function pushSupported(): boolean {
  return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
}

function keyBytes(base64url: string): Uint8Array<ArrayBuffer> {
  const padded = base64url.replace(/-/g, "+").replace(/_/g, "/").padEnd(
    Math.ceil(base64url.length / 4) * 4,
    "=",
  );
  const raw = atob(padded);
  const bytes = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  return bytes;
}

export async function currentSubscription(): Promise<PushSubscription | null> {
  if (!pushSupported()) return null;
  const registration = await navigator.serviceWorker.ready;
  return registration.pushManager.getSubscription();
}

/** Ask for permission and subscribe; returns PushSubscription.toJSON(). */
export async function subscribe(publicKey: string): Promise<PushSubscriptionJSON> {
  if ((await Notification.requestPermission()) !== "granted") {
    throw new Error("Notifications are blocked for this site.");
  }
  const registration = await navigator.serviceWorker.ready;
  const subscription = await registration.pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: keyBytes(publicKey),
  });
  return subscription.toJSON();
}
```

`switchboard/web-ui/src/pages/Settings.tsx` (new file):

```tsx
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import { keys, useAccounts, useMe, usePush } from "../api/queries";
import { currentSubscription, pushSupported, subscribe } from "../push";

export function Settings() {
  const client = useQueryClient();
  const me = useMe();
  const push = usePush();
  const accounts = useAccounts();
  const [note, setNote] = useState<string | null>(null);

  const enable = useMutation({
    mutationFn: async () => {
      const key = push.data?.public_key;
      if (!key) throw new Error("Push is not configured on the server.");
      const sub = await subscribe(key);
      const { endpoint, keys: subKeys } = sub;
      if (!endpoint || !subKeys?.p256dh || !subKeys.auth) {
        throw new Error("The browser returned an incomplete subscription.");
      }
      return unwrap(
        api.POST("/api/push/subscriptions", {
          body: { endpoint, keys: { p256dh: subKeys.p256dh, auth: subKeys.auth } },
        }),
      );
    },
    onSuccess: () => setNote("Notifications are on for this device."),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.push }),
  });
  const disable = useMutation({
    mutationFn: async () => {
      const sub = await currentSubscription();
      if (!sub) return null;
      await sub.unsubscribe();
      return unwrap(api.POST("/api/push/unsubscribe", { body: { endpoint: sub.endpoint } }));
    },
    onSuccess: () => setNote("Notifications are off for this device."),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.push }),
  });
  const test = useMutation({
    mutationFn: () => unwrap(api.POST("/api/push/test")),
    onSuccess: () => setNote("Test notification sent."),
  });
  const signOut = useMutation({
    mutationFn: () => unwrap(api.POST("/auth/logout")),
    onSuccess: () => window.location.assign("/auth/login"),
  });
  const error = enable.error ?? disable.error ?? test.error ?? signOut.error;

  return (
    <div className="panes two">
      <section aria-labelledby="account-heading">
        <h2 id="account-heading">Sign-in</h2>
        {me.data?.auth_enabled ? (
          <p>
            Signed in as {me.data.email}{" "}
            <button type="button" onClick={() => signOut.mutate()}>
              Sign out
            </button>
          </p>
        ) : (
          <p className="muted">Google sign-in is not configured (Tailscale only).</p>
        )}
        <h2>Notifications</h2>
        {!push.data?.enabled && <p className="muted">Push is not configured on the server.</p>}
        {push.data?.enabled && !pushSupported() && (
          <p className="muted">
            This browser cannot receive push notifications. On iPhone, add Switchboard to the
            home screen first.
          </p>
        )}
        {push.data?.enabled && pushSupported() && (
          <div className="actions">
            <button type="button" className="primary" onClick={() => enable.mutate()}>
              Notify this device
            </button>
            <button type="button" onClick={() => disable.mutate()}>
              Stop notifying this device
            </button>
            <button type="button" onClick={() => test.mutate()}>
              Send a test
            </button>
          </div>
        )}
        {push.data?.enabled && (
          <p className="muted small">{push.data.subscriptions} device(s) subscribed.</p>
        )}
        {note && <p role="status">{note}</p>}
        {error && <p role="alert">{error.message}</p>}
      </section>
      <section aria-labelledby="capacity-heading">
        <h2 id="capacity-heading">Accounts</h2>
        {accounts.data && (
          <>
            <p className="muted">
              {accounts.data.active_runs} of {accounts.data.max_concurrent_runs} run slots in use
            </p>
            <table>
              <thead>
                <tr>
                  <th>Account</th>
                  <th>Provider</th>
                  <th>Runs</th>
                  <th>State</th>
                </tr>
              </thead>
              <tbody>
                {accounts.data.accounts.map((a) => (
                  <tr key={a.alias}>
                    <td>{a.alias}</td>
                    <td>{a.provider}</td>
                    <td>
                      {a.active_runs}/{a.max_runs}
                    </td>
                    <td>
                      {!a.usable
                        ? "needs re-login"
                        : a.cooldown_until && new Date(a.cooldown_until) > new Date()
                          ? `cooling down until ${a.cooldown_until.slice(11, 16)}`
                          : "ready"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}
      </section>
    </div>
  );
}
```

`switchboard/web-ui/src/App.tsx`:

```diff
 import { RunDetail } from "./pages/RunDetail";
+import { Settings } from "./pages/Settings";
 import { TaskDetail } from "./pages/TaskDetail";
@@
           <Route path="/chat" element={<Chat />} />
+          <Route path="/settings" element={<Settings />} />
```

`App.tsx` is now:

`switchboard/web-ui/src/App.tsx` (new file):

```tsx
import { NavLink, Route, Routes } from "react-router";
import { useOverview } from "./api/queries";
import { useLiveStatus } from "./live/LiveEvents";
import { Chat } from "./pages/Chat";
import { NewTask } from "./pages/NewTask";
import { Overview } from "./pages/Overview";
import { QuestionPage, Questions } from "./pages/Questions";
import { RunDetail } from "./pages/RunDetail";
import { Settings } from "./pages/Settings";
import { TaskDetail } from "./pages/TaskDetail";

const LIVE_LABEL = { live: "live", connecting: "reconnecting…", offline: "offline" };

function Nav() {
  const overview = useOverview();
  const status = useLiveStatus();
  const pending = overview.data?.pending_questions ?? 0;
  return (
    <header className="top">
      <nav aria-label="Main">
        <NavLink to="/" end>
          Overview
        </NavLink>
        <NavLink to="/questions">
          Questions{pending > 0 && <span className="count">{pending}</span>}
        </NavLink>
        <NavLink to="/chat">Chat</NavLink>
        <NavLink to="/tasks/new">New task</NavLink>
        <NavLink to="/settings">Settings</NavLink>
      </nav>
      <span className={`live live-${status}`} role="status" aria-label="Live updates">
        {LIVE_LABEL[status]}
      </span>
    </header>
  );
}

export function App() {
  return (
    <>
      <Nav />
      <main>
        <Routes>
          <Route path="/" element={<Overview />} />
          <Route path="/questions" element={<Questions />} />
          <Route path="/questions/:questionId" element={<QuestionPage />} />
          <Route path="/runs/:runId" element={<RunDetail />} />
          <Route path="/tasks/new" element={<NewTask />} />
          <Route path="/tasks/:taskId" element={<TaskDetail />} />
          <Route path="/chat" element={<Chat />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="*" element={<p className="muted">Not found.</p>} />
        </Routes>
      </main>
    </>
  );
}
```

- [ ] **Step 7: Run the checks to see them pass**

Run: `cd switchboard/web-ui && npx tsc --noEmit && npx vitest run && npm run build`
Expected: no TypeScript output; `Test Files  13 passed (13)`, `Tests  41 passed (41)`; the build lists `dist/manifest.webmanifest`, `PWA v1.3.0`, `mode      generateSW`, `precache  9 entries`, `dist/sw.js`, and ends with `dist/sw.js: shell-only precache, /api and /auth untouched, scope /app/`.

Run: `grep -o 'rel="manifest"[^>]*' dist/index.html; cat dist/registerSW.js`
Expected: `rel="manifest" href="/app/manifest.webmanifest"` and a registration of `/app/sw.js` with `scope: '/app/'`.

- [ ] **Step 8: Commit**

```bash
cd switchboard/web-ui
git add package.json vite.config.ts scripts public src/push.ts src/pages/Settings.tsx \
  src/pages/Settings.test.tsx src/App.tsx
git commit -m "feat(switchboard): installable dashboard (PWA) with Web Push and a settings page

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 15: The M2b browser flow (Playwright) and its deterministic artifact

**Files:**
- Create: `switchboard/tests/e2e/m2b_server.py`, `switchboard/web-ui/playwright.config.ts`, `switchboard/web-ui/e2e/m2b.spec.ts`, `switchboard/tests/e2e/artifacts/m2b_flow.e2e.json` (generated, then compared)
- Modify: `switchboard/web-ui/package.json` (`e2e` script)

**Interfaces:**
- Consumes: `build(config, runtimes, *, environ, brain_factory, oidc_provider, oidc_http, push_http)` (Tasks 4–7); `FakeIdP`, `CLIENT_ID`, `CLIENT_SECRET` (`tests/oidc_fakes.py`); `PushReceiver`, `VAPID_PRIVATE`, `VAPID_PUBLIC` (`tests/push_fakes.py`); `FakeRuntime.say/use_tool/ask` (Task 3); `Transcript` (`tests/e2e/test_m1_flow.py`); `make_repo`, `_ENV` (`tests/test_worktrees.py`); `BrainReply`, `OrchestratorTools.reply_to_user`; the built `web-ui/dist` (Task 14); every page of Tasks 10–14 by its accessible names.
- Produces: `uv run python -m tests.e2e.m2b_server --port 8765` — the real app (auth, push, orchestrator on, `max_concurrent_runs: 1`, the built dashboard) on `127.0.0.1:8765` in a temp state dir, with the fake Google at `/_idp` (the daemon calls its token/JWKS endpoints in process through `httpx.ASGITransport`), the fake push service behind `push_http`, and test controls (no auth, test server only): `GET /_test/health`, `POST /_test/agent/say {text}`, `POST /_test/agent/tool {tool, input}`, `POST /_test/agent/ask {kind, body}` → `{question_id}`, `GET /_test/agent/answer` (what the agent received), `GET /_test/push/subscription`, `GET /_test/push/delivered`, `POST /_test/finish {steps}` → `{match, rendered}` (replaces task, run and question ids with `<task …>`, `<run of …>`, `<question n>`, writes the artifact with `SWITCHBOARD_UPDATE_ARTIFACTS=1`, else compares). `npm run e2e` = `npm run build && playwright test`.

- [ ] **Step 1: Write down the failure modes**

The flow exposes, in order: sign-in not landing on the dashboard or cookie flags lost (1); the API answering without a session (1); the form not starting a run (2); live text and tool calls not appearing without a reload, or a secret in a command reaching the browser (3); the `a` key not answering the selected question, the agent not getting the answer, or no push (only a title, never the command) (4); the orchestrator's reply not streaming into the chat, or the "Working" line sticking under it (5); the phone layout lacking the reorder buttons, or the UI order disagreeing with the server (6); a signed-out session cookie still working (7).

- [ ] **Step 2: Write the browser test**

`extraHTTPHeaders` plays `tailscale serve` (Chromium sends it on navigations, fetches and the EventSource, checked). A headless browser has no push service, so the test subscribes the fake one through the real `POST /api/push/subscriptions` with the page's session.

`switchboard/web-ui/playwright.config.ts` (new file):

```ts
import { defineConfig, devices } from "@playwright/test";

const PORT = 8765;

// The M2b end-to-end flow against the real daemon (tests/e2e/m2b_server.py)
// serving the built dashboard. Run `npm run build` first (`npm run e2e` does).
export default defineConfig({
  testDir: "e2e",
  timeout: 90_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: `http://localhost:${PORT}`,
    // What `tailscale serve` adds to every request in production.
    extraHTTPHeaders: { "Tailscale-User-Login": "me@example.com" },
    // The service worker would serve the cached shell; the flow tests the
    // server. The worker's own rules are checked by scripts/check-sw.mjs.
    serviceWorkers: "block",
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: `uv run python -m tests.e2e.m2b_server --port ${PORT}`,
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});
```

`switchboard/web-ui/e2e/m2b.spec.ts` (new file):

```ts
import { type APIRequestContext, type Page, expect, test } from "@playwright/test";

// M2b end to end: sign in (fake Google), watch an agent work live, answer its
// question from the keyboard (and get a push), chat with the orchestrator,
// reorder the queue on a phone. Facts go to tests/e2e/artifacts/
// m2b_flow.e2e.json through the server (ids replaced by stable names).

type Step = { step: string } & Record<string, unknown>;

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response = data === undefined ? await request.get(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()}`).toBeTruthy();
  return response.json();
}

async function feedLines(page: Page): Promise<string[]> {
  return page.getByRole("list", { name: "Activity" }).locator("li > :not(time)").allInnerTexts();
}

test("M2b: sign in, watch, answer, chat, reorder", async ({ page, request, context }) => {
  const steps: Step[] = [];

  // 1. Sign in: /app/ -> /auth/login -> fake Google -> callback -> /app/
  await page.goto("/app/");
  await expect(page.getByRole("heading", { name: "Agents" })).toBeVisible();
  const session = (await context.cookies()).find((c) => c.name === "sb_session");
  const me = await (await page.request.get("/api/me")).json();
  const outsider = await request.get("/api/me", { headers: { Cookie: "" } });
  steps.push({
    step: "1 sign in with Google lands on the dashboard",
    path: new URL(page.url()).pathname,
    me,
    cookie: {
      httpOnly: session?.httpOnly,
      secure: session?.secure,
      sameSite: session?.sameSite,
      path: session?.path,
    },
    api_without_session: outsider.status(),
  });

  // 2. Push: this device subscribes (a headless browser has no push service,
  //    so the subscription comes from the fake one), then a task starts.
  const subscription = await control(page.request, "/_test/push/subscription");
  const subscribed = await page.request.post("/api/push/subscriptions", { data: subscription });
  await page.getByRole("link", { name: "New task" }).first().click();
  await page.getByLabel("Title").fill("Fix the README");
  await page.getByLabel("What should the agent do?").fill("Add a Usage section.");
  await page.getByRole("button", { name: "Start now" }).click();
  await expect(page.getByRole("heading", { name: "Fix the README" })).toBeVisible();
  await page.getByRole("link", { name: /^r_/ }).click();
  await expect(page.getByRole("list", { name: "Activity" })).toBeVisible();
  steps.push({
    step: "2 a task is created and started from the form",
    push_subscribe_status: subscribed.status(),
    run_status: await page.locator(".badge").first().innerText(),
  });

  // 3. The agent works; the run page updates live (no reload).
  await control(page.request, "/_test/agent/say", { text: "Reading README.md" });
  await control(page.request, "/_test/agent/tool", {
    tool: "Bash",
    input: { command: "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 uv run pytest -q" },
  });
  await expect(page.getByText("Bash: GITHUB_TOKEN=*** uv run pytest -q")).toBeVisible();
  await page.screenshot({ path: "test-results/m2b-run.png", fullPage: true });
  steps.push({
    step: "3 agent text and tool calls appear live, secrets redacted",
    feed: await feedLines(page),
  });

  // 4. The agent asks permission; I answer with the keyboard; a push arrives.
  const asked = await control(page.request, "/_test/agent/ask", {
    kind: "permission",
    body: { tool: "Bash", input: { command: "git push" }, title: "Claude wants to run git push" },
  });
  await page.getByRole("link", { name: /^Questions/ }).click();
  await expect(page.getByText("Claude wants to run git push")).toBeVisible();
  await page.keyboard.press("a");
  const received = await control(page.request, "/_test/agent/answer");
  await expect(page.getByText("Nothing waiting.")).toBeVisible();
  const question = await (await page.request.get(`/api/questions/${asked.question_id}`)).json();
  await expect.poll(async () => (await control(page.request, "/_test/push/delivered")).length).toBe(1);
  steps.push({
    step: "4 the question is answered with the a key; the phone got a push",
    agent_received: received,
    question: {
      id: question.id,
      status: question.status,
      answered_via: question.answered_via,
      answer: question.answer,
    },
    push: await control(page.request, "/_test/push/delivered"),
  });

  // 5. Chat with the orchestrator; its reply streams in.
  await page.getByRole("link", { name: "Chat" }).click();
  await page.getByLabel("Message to the orchestrator").fill("what is running?");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByText("Running now: Fix the README.", { exact: true })).toBeVisible();
  steps.push({
    step: "5 the orchestrator answers in the chat",
    conversation: await page.getByRole("list", { name: "Conversation" }).locator("li p").allInnerTexts(),
  });

  // 6. On a phone: queue two tasks, move the second one first with the buttons.
  await page.setViewportSize({ width: 390, height: 844 });
  for (const title of ["Write the changelog", "Bump the version"]) {
    const created = await page.request.post("/api/tasks", {
      data: { title, repo: "app", queue: true },
    });
    expect(created.status()).toBe(201);
  }
  await page.getByRole("link", { name: "Overview" }).click();
  const queue = page.getByRole("list", { name: "Queue" });
  await expect(queue.getByRole("link")).toHaveText(["Write the changelog", "Bump the version"]);
  await page.getByRole("button", { name: "Move Bump the version up" }).click();
  await expect(queue.getByRole("link")).toHaveText(["Bump the version", "Write the changelog"]);
  const overview = await (await page.request.get("/api/overview")).json();
  await page.screenshot({ path: "test-results/m2b-phone-overview.png", fullPage: true });
  steps.push({
    step: "6 on a phone the queue is reordered with the buttons",
    ui: await queue.getByRole("link").allInnerTexts(),
    api: overview.queue.map((t: { title: string }) => t.title),
    runs: overview.runs.map((r: { title: string; status: string }) => [r.title, r.status]),
  });

  // 7. Signing out deletes the session on the server (the old cookie is dead;
  //    the browser then signs in again through the fake Google at once).
  const old = (await context.cookies()).find((c) => c.name === "sb_session")?.value;
  await page.getByRole("link", { name: "Settings" }).click();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Agents" })).toBeVisible();
  const replayed = await request.get("/api/me", { headers: { Cookie: `sb_session=${old}` } });
  steps.push({ step: "7 signing out ends the session", old_cookie_status: replayed.status() });

  const result = await control(page.request, "/_test/finish", { steps });
  expect(result.match, `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`).toBe(true);
});
```

In `switchboard/web-ui/package.json`:

```diff
-    "icons": "node scripts/make-icons.mjs"
+    "icons": "node scripts/make-icons.mjs",
+    "e2e": "npm run build && playwright test"
```

- [ ] **Step 3: Run it to see it fail**

Run: `cd switchboard/web-ui && npx playwright install chromium && npm run e2e`
Expected: the build passes, then Playwright stops with `Error: Process from config.webServer was not able to start` (`No module named tests.e2e.m2b_server`).

- [ ] **Step 4: Implement the test server**

`switchboard/tests/e2e/m2b_server.py` (new file):

```python
"""The real daemon for the M2b browser end-to-end test (web-ui/e2e).

`uv run python -m tests.e2e.m2b_server --port 8765` (Playwright starts it):
the app from build() with the built dashboard, Google sign-in and Web Push
configured. Fakes sit only at the external boundaries:

- the agent runtime (FakeRuntime, driven through /_test/agent/*),
- the identity provider (FakeIdP: real RS256 ID tokens; the browser follows
  its /_idp/authorize redirect, the daemon calls its token and JWKS
  endpoints in process),
- the orchestrator's model (a scripted brain calling the real tools),
- the push service (records and decrypts what the daemon sends).

/_test/finish turns the browser's transcript into the deterministic artifact
tests/e2e/artifacts/m2b_flow.e2e.json (ids replaced by stable names; set
SWITCHBOARD_UPDATE_ARTIFACTS=1 to rewrite it) and reports whether it matched.
"""

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import Response

from switchboard.app import build
from switchboard.config import (
    AccountConfig,
    AuthConfig,
    Config,
    PushConfig,
    RepoConfig,
    Settings,
)
from switchboard.orchestrator.agent import BrainReply
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from tests.e2e.test_m1_flow import Transcript
from tests.oidc_fakes import CLIENT_ID, CLIENT_SECRET, FakeIdP
from tests.push_fakes import VAPID_PRIVATE, VAPID_PUBLIC, PushReceiver
from tests.test_worktrees import _ENV, make_repo

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"
ARTIFACT = Path(__file__).parent / "artifacts" / "m2b_flow.e2e.json"
PHONE = "https://push.example.test/phone"
LOGIN = "me@example.com"


class ScriptedBrain:
    """The orchestrator's model: answers "what is running?" from the snapshot."""

    def __init__(self, tools: OrchestratorTools) -> None:
        self.tools = tools

    async def open(self, session_id: str | None) -> None:
        pass

    async def ask(self, prompt: str) -> BrainReply:
        if prompt.startswith("[user_message]") and "what is running" in prompt:
            snapshot = json.loads(prompt.split("\n\nStatus snapshot:\n", 1)[1])
            titles = ", ".join(r["title"] for r in snapshot["runs"]) or "nothing"
            await self.tools.reply_to_user({"text": f"Running now: {titles}."})
        return BrainReply("orch-e2e", False, "ok")

    async def close(self) -> None:
        pass


class PushService:
    """The browser's push service: an ASGI app behind the daemon's client."""

    def __init__(self) -> None:
        self.receiver = PushReceiver(PHONE)
        self.delivered: list[dict[str, Any]] = []
        self.app = FastAPI()

        @self.app.post("/{device}")
        async def push(device: str, request: Request) -> Response:
            payload = self.receiver.decrypt(await request.body())
            self.delivered.append({"device": device, "payload": payload})
            return Response(status_code=201)


def make_app(port: int, state: Path) -> FastAPI:
    for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        os.environ[key] = _ENV[key]
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first: {DIST} is missing")
    make_repo(state / "repo")
    base = f"http://localhost:{port}"
    config = Config(
        settings=Settings(
            db_path=state / "sb.db",
            worktree_root=state / "worktrees",
            tailscale_login=LOGIN,
            max_concurrent_runs=1,  # later tasks queue behind the first
            web_base_url=base,
            orchestrator_enabled=True,
            dashboard_dir=DIST,
            auth=AuthConfig(google_client_id=CLIENT_ID, allowed_emails=[LOGIN]),
            push=PushConfig(vapid_public_key=VAPID_PUBLIC, subject=f"mailto:{LOGIN}"),
        ),
        accounts=[
            AccountConfig(alias="claude-a", provider="claude", config_dir=state / "ca")
        ],
        repos=[RepoConfig(alias="app", path=state / "repo")],
    )
    idp = FakeIdP(issuer=f"{base}/_idp")
    # The daemon reaches the token and JWKS endpoints in process, at the same
    # /_idp paths the browser uses for the authorization redirect.
    idp_site = FastAPI()
    idp_site.mount("/_idp", idp.app)
    pushes = PushService()
    fake = FakeRuntime()
    app, manager = build(
        config,
        runtimes={"claude": fake},
        environ={
            "SWITCHBOARD_GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
            "SWITCHBOARD_VAPID_PRIVATE_KEY": VAPID_PRIVATE,
        },
        brain_factory=ScriptedBrain,
        oidc_provider=idp.provider(),
        oidc_http=httpx.AsyncClient(transport=httpx.ASGITransport(app=idp_site)),
        push_http=httpx.AsyncClient(transport=httpx.ASGITransport(app=pushes.app)),
    )
    core = manager.core
    asked: list[asyncio.Task[dict[str, Any]]] = []
    control = APIRouter(prefix="/_test")

    def active_run() -> str:
        runs = core.list_runs(statuses=("running", "waiting"))
        if not runs:
            raise HTTPException(409, "no active run")
        return runs[0].id

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @control.post("/agent/say")
    async def say(body: dict[str, Any]) -> dict[str, str]:
        await fake.say(active_run(), body["text"])
        return {"status": "ok"}

    @control.post("/agent/tool")
    async def use_tool(body: dict[str, Any]) -> dict[str, str]:
        await fake.use_tool(active_run(), body["tool"], body["input"])
        return {"status": "ok"}

    @control.post("/agent/ask")
    async def ask(body: dict[str, Any]) -> dict[str, str]:
        run_id = active_run()
        asked.append(fake.ask(run_id, body["kind"], body["body"]))
        for _ in range(200):
            if (q := core.pending_question_for(run_id)) is not None:
                return {"question_id": q.id}
            await asyncio.sleep(0.01)
        raise HTTPException(500, "question never raised")

    @control.get("/agent/answer")
    async def agent_answer() -> dict[str, Any]:
        """What the agent received for its last question."""
        return await asyncio.wait_for(asked[-1], 10)

    @control.get("/push/subscription")
    async def push_subscription() -> dict[str, Any]:
        return pushes.receiver.subscription()

    @control.get("/push/delivered")
    async def push_delivered() -> list[dict[str, Any]]:
        return pushes.delivered

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        tr = Transcript(state)
        rows = core.conn.execute("SELECT id, title FROM tasks ORDER BY rowid")
        for row in rows:
            tr.alias(row["id"], f"<task {row['title']}>")
            for run in core.list_runs(task_id=row["id"]):
                tr.alias(run.id, f"<run of {row['title']}>")
        questions = core.conn.execute("SELECT id FROM questions ORDER BY rowid")
        for n, row in enumerate(questions, start=1):
            tr.alias(row["id"], f"<question {n}>")
        for step in body["steps"]:
            tr.add(step.pop("step"), **step)
        rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            ARTIFACT.write_text(rendered)
        expected = ARTIFACT.read_text() if ARTIFACT.exists() else ""
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    app.mount("/_idp", idp.app)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sb-m2b-") as tmp:
        app = make_app(args.port, Path(tmp))
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
```

pytest does not collect it (not `test_*.py`); `uv run ruff check .` covers it.

- [ ] **Step 5: Record the artifact, then compare against it**

Run: `cd switchboard/web-ui && SWITCHBOARD_UPDATE_ARTIFACTS=1 npx playwright test`
Expected: `✓ 1 [chromium] › e2e/m2b.spec.ts:20:1 › M2b: sign in, watch, answer, chat, reorder`, `1 passed`, and `switchboard/tests/e2e/artifacts/m2b_flow.e2e.json` equal to:

```json
[
  {
    "api_without_session": 401,
    "cookie": {
      "httpOnly": true,
      "path": "/",
      "sameSite": "Lax",
      "secure": true
    },
    "me": {
      "auth_enabled": true,
      "email": "me@example.com"
    },
    "path": "/app/",
    "step": "1 sign in with Google lands on the dashboard"
  },
  {
    "push_subscribe_status": 201,
    "run_status": "running",
    "step": "2 a task is created and started from the form"
  },
  {
    "feed": [
      "run created (claude, claude-a)",
      "status \u2192 running",
      "Reading README.md",
      "Bash: GITHUB_TOKEN=*** uv run pytest -q"
    ],
    "step": "3 agent text and tool calls appear live, secrets redacted"
  },
  {
    "agent_received": {
      "allow": true
    },
    "push": [
      {
        "device": "phone",
        "payload": {
          "body": "Fix the README",
          "tag": "<question 1>",
          "title": "Permission needed",
          "url": "/app/questions/<question 1>"
        }
      }
    ],
    "question": {
      "answer": {
        "allow": true
      },
      "answered_via": "api",
      "id": "<question 1>",
      "status": "answered"
    },
    "step": "4 the question is answered with the a key; the phone got a push"
  },
  {
    "conversation": [
      "what is running?",
      "Running now: Fix the README."
    ],
    "step": "5 the orchestrator answers in the chat"
  },
  {
    "api": [
      "Bump the version",
      "Write the changelog"
    ],
    "runs": [
      [
        "Fix the README",
        "running"
      ]
    ],
    "step": "6 on a phone the queue is reordered with the buttons",
    "ui": [
      "Bump the version",
      "Write the changelog"
    ]
  },
  {
    "old_cookie_status": 401,
    "step": "7 signing out ends the session"
  }
]
```

Run: `for i in 1 2 3 4 5; do npx playwright test || break; done`
Expected: `1 passed` five times (the flow waits on visible state only; no sleeps). Screenshots: `test-results/m2b-run.png`, `test-results/m2b-phone-overview.png` (ignored by git, never compared).

Run: `cd .. && uv run pytest -q && uv run ruff check .`
Expected: `596 passed, 2 skipped, 1 deselected` and `All checks passed!`

- [ ] **Step 6: Commit**

```bash
git add switchboard/tests/e2e/m2b_server.py switchboard/tests/e2e/artifacts/m2b_flow.e2e.json \
  switchboard/web-ui/playwright.config.ts switchboard/web-ui/e2e/m2b.spec.ts switchboard/web-ui/package.json
git commit -m "test(switchboard): M2b browser flow against the real daemon with a deterministic artifact

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---
### Task 16: Docs, deploy steps (Node build, Google OAuth client, VAPID) and doctor checks

**Files:**
- Modify: `switchboard/src/switchboard/doctor.py` (`_auth`, `_push`, `_dashboard`, `run_checks`), `switchboard/README.md`, `switchboard/deploy/README.md`
- Test: `switchboard/tests/test_doctor.py`, `switchboard/tests/test_deploy.py`

**Interfaces:**
- Consumes: `Settings.auth`, `Settings.push`, `Settings.base_url`, `Settings.redirect_uri`, `Settings.dashboard_path`, `GOOGLE_CLIENT_SECRET_ENV`, `VAPID_PRIVATE_KEY_ENV` (Task 1); `vapid_public_key(private_key)` (Task 7); `Check(name, ok, detail)`, `run_checks(config, environ, runner, *, daemon_user, python, uid_of, platform)` (doctor.py).
- Produces: three checks in `run_checks`, right after `telegram`: `sign-in` (FAIL: `bind_socket` without `auth`; `SWITCHBOARD_GOOGLE_CLIENT_SECRET` missing from the environment or `--env-file`; `web_base_url` not https. PASS detail names the redirect URI and the allowed emails; on a laptop without `bind_socket` and `auth`: PASS "not configured (laptop: Tailscale only)"), `web push` (PASS when disabled; FAIL when the key is missing, invalid or does not match), `dashboard` (FAIL unless `index.html` and `sw.js` exist in `dashboard_path`, with the `npm ci && npm run build` hint).
- Produces (docs): README sections "Dashboard" and dashboard tests, commands `vapid-keys` and `openapi`; deploy README: Node in packages, the build in step 3 and in Updating (`npm ci --ignore-scripts && npm run build`), the client secret prompt in step 7, new steps 8b (Google OAuth client: consent screen External + Testing with the allowed addresses as test users, or Internal on Workspace; Web application client; redirect URI `https://<host>.<tailnet>.ts.net/auth/callback`; where the id and the secret go; revoking sessions) and 8c (VAPID keys, devices, iPhone home screen), the two-lock note, the Serve check now expecting 401, checklist items 11–12.

- [ ] **Step 1: Write down the failure modes**

They head the new doctor tests (comment "M2b: the dashboard's locks and build"): server mode without Google sign-in; the client secret only in the EnvironmentFile; an http `web_base_url` (Google refuses the redirect URI; the cookie is `Secure`); a VAPID pair that does not match (every push 403s); a deploy that never ran `npm run build` (`/` keeps the old pages, `/app/` is 404). And for the deploy README: the build step missing from deploy or update, the OAuth steps or the secret prompt missing, install scripts running as root.

- [ ] **Step 2: Write the failing tests**

The `host` fixture now describes a full server: `auth`, an https `web_base_url`, a built dashboard; `TOKEN` (the environment) gains the client secret, and the env-file test writes it too.

`switchboard/tests/test_doctor.py`:

```diff
--- a/tests/test_doctor.py
+++ b/tests/test_doctor.py
@@ -57,6 +57,7 @@ import yaml
 
 from switchboard import doctor
 from switchboard.cli import main
+from switchboard.config import AuthConfig, PushConfig
 from switchboard.doctor import (
     LSATTR,
     PROBE,
@@ -68,7 +69,10 @@ from switchboard.doctor import (
 from switchboard.orchestrator import claude_brain
 from switchboard.runtimes import sandbox as sandbox_module
 
-TOKEN = {"SWITCHBOARD_TELEGRAM_TOKEN": "1:abc"}
+TOKEN = {
+    "SWITCHBOARD_TELEGRAM_TOKEN": "1:abc",
+    "SWITCHBOARD_GOOGLE_CLIENT_SECRET": "g-secret",
+}
 VERSION = CommandResult(0, "2.1.285 (Claude Code)\n", "")
 WORKER_UID = 1001
 OPEN = CommandResult(0, "OPEN 0\n", "")
@@ -145,6 +149,12 @@ def host(config, tmp_path):
     s.worker_user, s.worker_cli = "sbworker", cli
     s.bind_socket = Path("/run/switchboard/switchboard.sock")
     s.telegram_chat_id = 42
+    s.web_base_url = "https://box.tailnet.ts.net"
+    s.auth = AuthConfig(google_client_id="cid", allowed_emails=["me@example.com"])
+    s.dashboard_dir = tmp_path / "dist"
+    s.dashboard_dir.mkdir()
+    for name in ("index.html", "sw.js"):
+        (s.dashboard_dir / name).write_text("built")
     make_repo_layout(config.repos[0].path)
     return config
 
@@ -158,9 +168,9 @@ def test_isolated_host_passes(host) -> None:
     checks = run_checks(host, TOKEN, runner)
     assert all(c.ok for c in checks), format_report(checks)
     assert set(by_name(checks)) == {
-        "telegram", "sandbox", "sandbox exclusions", "sdk process", "worker user",
-        "worker cli", "probe python", "repo permissions", "database",
-        "state dir", "api socket",
+        "telegram", "sign-in", "web push", "dashboard", "sandbox",
+        "sandbox exclusions", "sdk process", "worker user", "worker cli",
+        "probe python", "repo permissions", "database", "state dir", "api socket",
     }  # fmt: skip
     for account in host.accounts:
         assert str(account.config_dir) in by_name(checks)["sandbox"].detail
@@ -378,7 +388,10 @@ def test_cli_doctor_reads_the_env_file_and_sets_the_exit_code(
         yaml.safe_dump({"repos": [r.model_dump(mode="json") for r in host.repos]})
     )
     env_file = tmp_path / "env"
-    env_file.write_text('# secrets\nSWITCHBOARD_TELEGRAM_TOKEN="1:abc"\n')
+    env_file.write_text(
+        '# secrets\nSWITCHBOARD_TELEGRAM_TOKEN="1:abc"\n'
+        "SWITCHBOARD_GOOGLE_CLIENT_SECRET=g-secret\n"
+    )
     monkeypatch.delenv("SWITCHBOARD_TELEGRAM_TOKEN", raising=False)
     monkeypatch.setattr(doctor, "run_command", FakeRunner())
     args = ["doctor", "--config", str(cfg)]
@@ -569,3 +582,48 @@ def test_missing_probe_python_fails(host, monkeypatch) -> None:
     monkeypatch.setattr(doctor, "stat_python", missing)
     check = by_name(run_checks(host, TOKEN, FakeRunner()))["probe python"]
     assert not check.ok and "No such file" in check.detail
+
+
+
+# M2b: the dashboard's locks and build. Failure modes: server mode without
+# Google sign-in (one lock); the client secret only in the EnvironmentFile;
+# an http web_base_url (Google refuses the redirect URI, cookies are Secure);
+# a VAPID key pair that does not match (every push 403s); a deploy that never
+# ran `npm run build` (/ shows the old pages, /app/ is 404).
+
+
+def test_server_mode_needs_sign_in_with_its_secret(host) -> None:
+    ok = by_name(run_checks(host, TOKEN, FakeRunner()))["sign-in"]
+    assert ok.ok and "https://box.tailnet.ts.net/auth/callback" in ok.detail
+    no_secret = {"SWITCHBOARD_TELEGRAM_TOKEN": "1:abc"}
+    missing = by_name(run_checks(host, no_secret, FakeRunner()))["sign-in"]
+    assert not missing.ok and "SWITCHBOARD_GOOGLE_CLIENT_SECRET" in missing.detail
+    host.settings.web_base_url = "http://box:8700"
+    http = by_name(run_checks(host, TOKEN, FakeRunner()))["sign-in"]
+    assert not http.ok and "https" in http.detail
+    host.settings.auth = None
+    off = by_name(run_checks(host, TOKEN, FakeRunner()))["sign-in"]
+    assert not off.ok and "bind_socket" in off.detail
+    host.settings.bind_socket = None
+    assert by_name(run_checks(host, TOKEN, FakeRunner()))["sign-in"].ok
+
+
+def test_push_key_pair_must_match(host) -> None:
+    from tests.push_fakes import VAPID_PRIVATE, VAPID_PUBLIC
+
+    assert by_name(run_checks(host, TOKEN, FakeRunner()))["web push"].ok
+    host.settings.push = PushConfig(
+        vapid_public_key=VAPID_PUBLIC, subject="mailto:me@example.com"
+    )
+    missing = by_name(run_checks(host, TOKEN, FakeRunner()))["web push"]
+    assert not missing.ok
+    env = {**TOKEN, "SWITCHBOARD_VAPID_PRIVATE_KEY": VAPID_PRIVATE}
+    assert by_name(run_checks(host, env, FakeRunner()))["web push"].ok
+    other = {**TOKEN, "SWITCHBOARD_VAPID_PRIVATE_KEY": "x" * 43}
+    assert not by_name(run_checks(host, other, FakeRunner()))["web push"].ok
+
+
+def test_dashboard_must_be_built(host) -> None:
+    (host.settings.dashboard_dir / "sw.js").unlink()
+    check = by_name(run_checks(host, TOKEN, FakeRunner()))["dashboard"]
+    assert not check.ok and "npm ci && npm run build" in check.detail
```

`switchboard/tests/test_deploy.py`:

```diff
--- a/tests/test_deploy.py
+++ b/tests/test_deploy.py
@@ -190,3 +190,18 @@ def test_readme_keeps_clone_roots_read_only_for_workers() -> None:
     ) in readme
     assert "| `/srv/switchboard/repos` | switchboard:sbwork | 2750 |" in readme
     assert "| `/srv/switchboard/repos/<alias>` | switchboard:sbwork | 2750 |" in readme
+
+
+def test_readme_builds_the_dashboard_and_sets_up_sign_in_and_push() -> None:
+    # M2b: a deploy that skips the build serves no dashboard; a missing OAuth
+    # step leaves server mode unable to start (auth is required with
+    # bind_socket); install scripts must not run as root.
+    readme = (DEPLOY / "README.md").read_text()
+    build = "npm ci --ignore-scripts && npm run build"
+    assert readme.count(build) == 2  # first deploy and every update
+    assert "https://<host>.<tailnet>.ts.net/auth/callback" in readme
+    assert "SWITCHBOARD_GOOGLE_CLIENT_SECRET" in readme
+    assert "test user" in readme and "**Testing**" in readme
+    assert "switchboard vapid-keys" in readme
+    assert "SWITCHBOARD_VAPID_PRIVATE_KEY" in readme
+    assert "read -rs -p 'Google OAuth client secret" in readme
```

- [ ] **Step 3: Run the tests to see them fail**

Run: `cd switchboard && uv run pytest -q tests/test_doctor.py tests/test_deploy.py`
Expected: `KeyError: 'sign-in'`, `KeyError: 'web push'`, `KeyError: 'dashboard'`, the check-name set assertion in `test_isolated_host_passes`, and `test_readme_builds_the_dashboard_and_sets_up_sign_in_and_push` (`assert 0 == 2`).

- [ ] **Step 4: Implement the doctor checks**

`switchboard/src/switchboard/doctor.py`:

```diff
--- a/src/switchboard/doctor.py
+++ b/src/switchboard/doctor.py
@@ -21,7 +21,13 @@ from collections.abc import Callable, Mapping
 from dataclasses import dataclass
 from pathlib import Path
 
-from switchboard.config import TELEGRAM_TOKEN_ENV, Config
+from switchboard.channels.webpush import vapid_public_key
+from switchboard.config import (
+    GOOGLE_CLIENT_SECRET_ENV,
+    TELEGRAM_TOKEN_ENV,
+    VAPID_PRIVATE_KEY_ENV,
+    Config,
+)
 from switchboard.orchestrator import claude_brain
 from switchboard.runtimes.claude import ClaudeRuntime
 
@@ -198,6 +204,62 @@ def _telegram(config: Config, environ: Mapping[str, str]) -> Check:
     return Check("telegram", False, missing)
 
 
+def _auth(config: Config, environ: Mapping[str, str]) -> Check:
+    """Server mode needs Google sign-in (the second lock) with its secret."""
+    s = config.settings
+    if s.auth is None:
+        if s.bind_socket is not None:
+            return Check(
+                "sign-in", False,
+                "bind_socket is set but auth is not configured (Google sign-in)",
+            )  # fmt: skip
+        return Check("sign-in", True, "not configured (laptop: Tailscale only)")
+    if not environ.get(GOOGLE_CLIENT_SECRET_ENV):
+        return Check(
+            "sign-in", False,
+            f"{GOOGLE_CLIENT_SECRET_ENV} is missing (pass the systemd "
+            "EnvironmentFile with --env-file)",
+        )  # fmt: skip
+    if not s.base_url.startswith("https://"):
+        return Check(
+            "sign-in", False,
+            f"web_base_url must be https (Google redirects to {s.redirect_uri})",
+        )  # fmt: skip
+    emails = ", ".join(s.auth.allowed_emails)
+    return Check("sign-in", True, f"Google, redirect {s.redirect_uri}; {emails}")
+
+
+def _push(config: Config, environ: Mapping[str, str]) -> Check:
+    push = config.settings.push
+    if push is None:
+        return Check("web push", True, "disabled (no push section)")
+    key = environ.get(VAPID_PRIVATE_KEY_ENV)
+    if not key:
+        return Check("web push", False, f"{VAPID_PRIVATE_KEY_ENV} is missing")
+    try:
+        public = vapid_public_key(key)
+    except ValueError:
+        return Check("web push", False, f"{VAPID_PRIVATE_KEY_ENV} is not a VAPID key")
+    if public != push.vapid_public_key:
+        return Check(
+            "web push", False,
+            f"push.vapid_public_key does not match {VAPID_PRIVATE_KEY_ENV}",
+        )  # fmt: skip
+    return Check("web push", True, "VAPID key pair matches")
+
+
+def _dashboard(config: Config) -> Check:
+    dist = config.settings.dashboard_path
+    missing = [n for n in ("index.html", "sw.js") if not (dist / n).is_file()]
+    if missing:
+        return Check(
+            "dashboard", False,
+            f"{dist} has no {', '.join(missing)}: run `npm ci && npm run build` "
+            "in web-ui (deploy/README.md, step 3)",
+        )  # fmt: skip
+    return Check("dashboard", True, f"built at {dist}")
+
+
 def _sandbox(config: Config) -> Check:
     """The effective worker sandbox, as ClaudeRuntime builds it for each account.
 
@@ -385,6 +447,9 @@ def run_checks(
     s = config.settings
     checks = [
         _telegram(config, environ),
+        _auth(config, environ),
+        _push(config, environ),
+        _dashboard(config),
         _sandbox(config),
         _exclusions(config),
         _sdk_process(),
```

- [ ] **Step 5: Update the docs**

`switchboard/README.md`:

````diff
--- a/README.md
+++ b/README.md
@@ -5,12 +5,12 @@ Telegram; it creates tasks and starts Claude agents, each in its own git worktre
 question or permission request an agent raises reaches your phone as a Telegram message
 with buttons (and the web inbox); the run blocks until that exact question is answered.
 
-Status: **milestone M2** (Telegram, orchestrator, worker isolation, deployment). Codex
-workers, routine questions answered by the orchestrator, Linear and PR creation come in
-M3–M4.
+Status: **milestone M2b** (laptop and phone dashboard on top of M2's Telegram,
+orchestrator, worker isolation and deployment). Codex workers, routine questions
+answered by the orchestrator, Linear and PR creation come in M3–M4.
 
 - Design: [docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md](../docs/superpowers/specs/2026-09-30-phone-first-agent-workload-design.md)
-- Plans: [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator.md)
+- Plans: [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core.md), [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator.md), [M2b](../docs/superpowers/plans/2026-10-01-switchboard-m2b-dashboard.md)
 - What was built, decisions and open issues: execution records for [M1](../docs/superpowers/plans/2026-09-30-switchboard-m1-core-execution.md) and [M2](../docs/superpowers/plans/2026-09-30-switchboard-m2-telegram-orchestrator-execution.md)
 - Deploying on a server: [deploy/README.md](deploy/README.md)
 
@@ -42,9 +42,17 @@ M3–M4.
   failing you get a single "orchestrator is unavailable" note, and a "recovered" note
   once it works again. Your messages that arrive during such an outage are kept, not
   dropped: they are handled (flagged as a retry) once it recovers, or after a restart.
-- **Web** (`src/switchboard/web/`) serves a JSON API under `/api` (including
-  `POST /api/chat` to the orchestrator) and phone pages. Requests must carry
-  `Tailscale-User-Login` matching your login, which `tailscale serve` adds.
+- **Web** (`src/switchboard/web/`) serves a typed JSON API under `/api` (including
+  `POST /api/chat` to the orchestrator and the live event stream
+  `GET /api/events/stream`), the dashboard under `/app/` and the M1 phone pages
+  (`/inbox`, `/q/<id>`, `/run/<id>`, `/task/<id>`). Every request must carry
+  `Tailscale-User-Login` matching your login, which `tailscale serve` adds, and, when
+  `auth` is configured, a Google sign-in session.
+- **Dashboard** (`web-ui/`, React + Vite + TypeScript) for laptop and phone: what every
+  agent is doing right now (assistant text and tool calls, streamed), the files each run
+  changed, questions with keyboard shortcuts, the orchestrator chat, the queue (drag to
+  reorder on a laptop, arrows on a phone), new tasks, accounts. Installable as an app
+  (PWA) with optional Web Push notifications next to Telegram.
 
 ## Telegram
 
@@ -57,10 +65,38 @@ Allow), and ignored updates are logged by chat id only, never their text.
 The bot token comes only from `SWITCHBOARD_TELEGRAM_TOKEN`, never from YAML, and is
 removed from the process environment at startup so no agent inherits it. Without
 `telegram_chat_id` Telegram is off, and the orchestrator is off too unless
-`orchestrator_enabled: true`. Then you can write to it through `POST /api/chat`, but
-its replies (and its "reset"/"unavailable" notes) are only recorded in the database:
-nothing shows them until the M2b dashboard. Without Telegram, treat the orchestrator as
-write-only and follow progress on the web pages.
+`orchestrator_enabled: true`. Then you talk to it in the dashboard's Chat page
+(`POST /api/chat`), where its replies and its "reset"/"unavailable" notes appear too;
+with Telegram on, the Chat page shows both channels' messages.
+
+## Dashboard
+
+Build it once (Node.js 22.12 or later; Node is not needed at runtime):
+
+```bash
+cd switchboard/web-ui
+npm ci
+npm run build          # type-checks, builds web-ui/dist, checks the service worker
+```
+
+The daemon serves `web-ui/dist` under `/app/` (setting `dashboard_dir` overrides the
+location) and `/` opens it; without a build, `/` stays the M1 inbox. Keyboard on a
+laptop: `j`/`k` move, `a`/`d` allow or deny the selected permission question, `/`
+filters the agents, `Enter` opens one.
+
+Sign-in: Tailscale **and** Google (an allowlist of 1–3 addresses in `auth`). With
+`bind_socket` set (the server) the daemon refuses to start without `auth`; on a laptop
+without it the dashboard relies on the Tailscale header alone and logs a warning. The
+client secret comes only from `SWITCHBOARD_GOOGLE_CLIENT_SECRET`. Setup:
+[deploy/README.md](deploy/README.md), step 8b. Web Push (optional): `switchboard
+vapid-keys`, step 8c.
+
+Developing the UI: `npm run dev` serves it with hot reload on `http://localhost:5173/app/`
+and proxies `/api` and `/auth` to a daemon on `127.0.0.1:8700` (`SWITCHBOARD_URL`
+overrides), adding `Tailscale-User-Login: $VITE_DEV_LOGIN`; run that daemon without
+`auth`. After changing the API: `uv run switchboard openapi --out web-ui/openapi.json`,
+then `npm run gen:api` (the typed client is generated from it; `tests/test_openapi.py`
+and `src/api/schema.test.ts` fail while either is stale).
 
 ## Run it locally
 
@@ -97,10 +133,13 @@ switchboard serve --config DIR
 switchboard task add --config DIR --repo app --title "..." [--body "..."] [--queue]
 switchboard account enable <alias> --config DIR    # after re-logging in an account
 switchboard doctor --config DIR [--env-file FILE] [--daemon-user USER] [--python PATH]
+switchboard vapid-keys                              # Web Push key pair
+switchboard openapi [--out FILE]                    # the API schema for web-ui
 ```
 
 `doctor` runs on the host, as root, and checks worker isolation: the Telegram token is
-present, the sandbox is on with safe settings, no shell or interpreter is excluded from
+present, Google sign-in is configured with its secret and an https `web_base_url` (in
+server mode), the Web Push key pair matches, the dashboard is built, the sandbox is on with safe settings, no shell or interpreter is excluded from
 the sandbox, `worker_cli --version` works as the daemon user, clone roots are not
 group-writable and each repo's `.git/config` and `.git/hooks` are protected (immutable on
 Linux), and the worker user cannot
@@ -132,5 +171,20 @@ SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/.claude uv run pytest -m live -v   # real C
 `tests/e2e/test_m1_flow.py` and `tests/e2e/test_m2_flow.py` drive the whole app and
 compare against `tests/e2e/artifacts/m1_flow.e2e.json` and `m2_flow.e2e.json`; set
 `SWITCHBOARD_UPDATE_ARTIFACTS=1` to regenerate them after an intended change.
+
+Dashboard tests (from `web-ui/`):
+
+```bash
+npm run check          # tsc + Vitest (components, live events, generated types)
+npx playwright install chromium   # once
+npm run e2e            # build, then the browser flow against the real daemon
+```
+
+`npm run e2e` starts `tests/e2e/m2b_server.py` (the real app with fakes only for the
+agent runtime, Google, the orchestrator's model and the push service), signs in,
+watches a run's live activity, answers a question with the keyboard, chats, reorders
+the queue on a phone-sized screen and compares the transcript with
+`tests/e2e/artifacts/m2b_flow.e2e.json` (`SWITCHBOARD_UPDATE_ARTIFACTS=1` rewrites it).
+Screenshots land in `web-ui/test-results/` (not compared).
 `tests/test_deploy.py` checks the files in `deploy/` (and runs `shellcheck` on the
 wrappers when it is installed).
````

`switchboard/deploy/README.md`:

````diff
--- a/deploy/README.md
+++ b/deploy/README.md
@@ -18,10 +18,14 @@ the verification checklist at the end. Paths in commands are relative to
   the auto-allow list or your approval. Keep `sandbox.enabled: true`; set it to `false`
   only on a machine where the sandbox is unavailable (`switchboard doctor` then FAILs
   the `sandbox` check, on purpose).
-- The bot token lives only in `/etc/switchboard/env`. The daemon removes it from its
-  environment at startup, and sudo's `env_reset` drops everything that is not in the
-  sudoers `env_keep` list, so no agent sees it.
-- The web UI is reachable only through `tailscale serve`. Never use Funnel.
+- The bot token, the Google client secret and the VAPID private key live only in
+  `/etc/switchboard/env`. The daemon removes them from its environment at startup, and
+  sudo's `env_reset` drops everything that is not in the sudoers `env_keep` list, so no
+  agent sees them.
+- The web UI is reachable only through `tailscale serve`. Never use Funnel. The
+  dashboard and API need two locks: the Tailscale identity header **and** a Google
+  sign-in session for an address in `auth.allowed_emails` (step 8b). The daemon refuses
+  to start with `bind_socket` set and no `auth` section.
 
 ### Accepted risk: workers can write the repo's `.git`
 
@@ -109,7 +113,8 @@ which the daemon may not signal) is left with a closed stdin. Two things cover t
 | `/usr/local/libexec/switchboard/claude-worker` | root:root | 0755 | runs as `sbworker`, execs the CLI |
 | `/etc/sudoers.d/switchboard` | root:root | 0440 | `switchboard` may run only `claude-worker` as `sbworker` |
 | `/etc/switchboard/*.yaml` | root:switchboard | 0640 | configuration |
-| `/etc/switchboard/env` | root:root | 0600 | `SWITCHBOARD_TELEGRAM_TOKEN=…`, read by systemd |
+| `/etc/switchboard/env` | root:root | 0600 | `SWITCHBOARD_TELEGRAM_TOKEN`, `SWITCHBOARD_GOOGLE_CLIENT_SECRET`, optional `SWITCHBOARD_VAPID_PRIVATE_KEY`; read by systemd |
+| `/opt/switchboard/app/switchboard/web-ui/dist` | root:root | 0755 | the built dashboard (`npm run build`, step 3) |
 | `/var/lib/switchboard` | switchboard:switchboard | 0700 | database (`StateDirectory`) |
 | `/run/switchboard` | switchboard:switchboard | 0700 | API socket (`RuntimeDirectory`) |
 | `/srv/switchboard/repos` | switchboard:sbwork | 2750 | clones; `sbwork` may enter, not rename |
@@ -123,6 +128,9 @@ which the daemon may not signal) is left with a closed stdin. Two things cover t
 ```bash
 apt install git sudo python3 bubblewrap socat nftables curl
 curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh
+# Node.js 22.12 or later, only to build the dashboard (not at runtime):
+curl -fsSL https://deb.nodesource.com/setup_24.x | bash - && apt install nodejs
+node --version    # v24.x (web-ui/package.json: engines.node >= 22.12.0)
 ```
 
 Install Tailscale from its documentation. `bubblewrap` and `socat` are what the Claude
@@ -160,10 +168,15 @@ cd /opt/switchboard/app/switchboard
 UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
 install -D -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
   /opt/switchboard/claude/claude
+cd web-ui && npm ci --ignore-scripts && npm run build && cd ..
 ```
 
 The CLI is copied out of the virtualenv so `sbworker` runs a root-owned binary whose
-version matches the SDK.
+version matches the SDK. The dashboard is built once per deploy into `web-ui/dist`
+(served by the daemon under `/app/`; Node is not needed at runtime).
+`--ignore-scripts`: no dependency needs an install script, so none runs as root.
+`npm run build` fails if the service worker would ever answer `/api` or `/auth`
+requests (`scripts/check-sw.mjs`).
 
 ## 4. Wrappers and sudoers
 
@@ -239,13 +252,16 @@ install -o root -g switchboard -m 0640 config.example/*.yaml /etc/switchboard/
 install -o root -g root -m 0600 /dev/null /etc/switchboard/env
 read -rs -p 'Bot token from BotFather: ' token && echo
 printf 'SWITCHBOARD_TELEGRAM_TOKEN=%s\n' "$token" > /etc/switchboard/env
-unset token
+read -rs -p 'Google OAuth client secret (step 8b): ' secret && echo
+printf 'SWITCHBOARD_GOOGLE_CLIENT_SECRET=%s\n' "$secret" >> /etc/switchboard/env
+unset token secret
 ```
 
 `read -rs` keeps the token off the screen and out of the shell history.
 
 Edit `/etc/switchboard/switchboard.yaml`: `tailscale_login`, `web_base_url`
-(`https://<host>.<tailnet>.ts.net`), `telegram_chat_id`; `accounts.yaml` and
+(`https://<host>.<tailnet>.ts.net`), `telegram_chat_id`, the `auth` section (step 8b)
+and optionally `push` (step 8c); `accounts.yaml` and
 `repos.yaml` for your accounts and repos. Keep `worker_user`, `worker_cli`,
 `bind_socket`, `db_path` and `worktree_root` as in the example. Each repo's
 `default_branch` must be a local branch (`main`, not `origin/main`).
@@ -265,6 +281,67 @@ defaults to the first `claude` account.
 3. If the bot ever had a webhook: `curl -s "https://api.telegram.org/bot<token>/deleteWebhook"`
    (long polling gets HTTP 409 otherwise).
 
+## 8b. Google sign-in (OAuth client)
+
+The dashboard's second lock. Create the OAuth client once, in the Google Cloud Console
+(console.cloud.google.com), signed in with your own Google account:
+
+- Create a project (or pick one), e.g. "switchboard".
+- **Google Auth Platform → Branding** (the OAuth consent screen): app name
+  "Switchboard", your email as support and developer contact.
+- **Audience**: user type **External**, publishing status **Testing**, and add each
+  address of `auth.allowed_emails` as a **test user** (Testing allows only test
+  users; with a Google Workspace domain you can choose **Internal** instead). Do not
+  publish the app: nothing else should ever be able to sign in.
+- **Data access**: no scopes to add; Switchboard asks only for `openid email`.
+- **Clients → Create client**: application type **Web application**, name
+  "switchboard", **Authorized redirect URI** exactly
+  `https://<host>.<tailnet>.ts.net/auth/callback` (`web_base_url` + `/auth/callback`;
+  no JavaScript origins needed). Create, then copy the client ID and the client secret.
+- Put the client ID in `/etc/switchboard/switchboard.yaml`:
+
+  ```yaml
+  auth:
+    google_client_id: 123456789012-abc….apps.googleusercontent.com
+    allowed_emails: [you@gmail.com]   # 1 to 3 addresses, any case
+    session_days: 30
+  ```
+
+  and the secret in `/etc/switchboard/env` as `SWITCHBOARD_GOOGLE_CLIENT_SECRET`
+  (step 7). Never put the secret in YAML.
+
+Sign-in uses the authorization code flow with PKCE, `state` and `nonce`; the ID token
+is checked against Google's keys (signature, issuer, audience, expiry), the email must
+be verified and listed. The session cookie `sb_session` is HttpOnly, Secure and
+SameSite=Lax; the database keeps only its SHA-256. Sign out from the dashboard's
+Settings page. To revoke every session at once: `systemctl stop switchboard`, then
+`sudo -u switchboard python3 -c "import sqlite3; c = sqlite3.connect('/var/lib/switchboard.db'); c.execute('DELETE FROM sessions'); c.commit()"`,
+then start it again.
+
+## 8c. Web Push (optional)
+
+Notifications on the phone or laptop next to Telegram: a question or a failed run sends
+a short notification ("Permission needed · <task title>") that opens the question in
+the dashboard; no question content leaves the box this way.
+
+```bash
+sudo -u switchboard /opt/switchboard/app/switchboard/.venv/bin/switchboard vapid-keys
+```
+
+Append the printed `SWITCHBOARD_VAPID_PRIVATE_KEY=…` line to `/etc/switchboard/env`
+and add to `switchboard.yaml`:
+
+```yaml
+push:
+  vapid_public_key: <the printed vapid_public_key>
+  subject: mailto:you@example.com
+```
+
+Then, on each device: open the dashboard, Settings → **Notify this device**. On an
+iPhone, add the dashboard to the home screen first (Safari → Share → Add to Home
+Screen) and enable it from the installed app; iOS offers Web Push only there. The
+daemon refuses to start if the key pair does not match.
+
 ## 9. systemd
 
 ```bash
@@ -293,8 +370,10 @@ tailscale serve status
 
 It worked if `tailscale serve status` shows `https://<host>.<tailnet>.ts.net` proxying
 to `unix:/run/switchboard/switchboard.sock` and, from your phone or laptop on the
-tailnet, `curl -s https://<host>.<tailnet>.ts.net/api/inbox` returns JSON (Serve adds
-the `Tailscale-User-Login` header). Record the command that worked in the execution
+tailnet, `curl -s -o /dev/null -w '%{http_code}' https://<host>.<tailnet>.ts.net/api/inbox`
+prints `401` (Serve added the `Tailscale-User-Login` header; the API now wants a
+Google sign-in). Server-sent events pass through Serve unbuffered; if the dashboard's
+"live" badge stays on "reconnecting…", check that nothing else proxies in between. Record the command that worked in the execution
 record.
 
 Fallback, if Serve rejects the `unix:` target or status does not show it:
@@ -318,7 +397,7 @@ Fallback, if Serve rejects the `unix:` target or status does not show it:
 Run after the first deploy and after every update.
 
 1. `sudo /opt/switchboard/app/switchboard/.venv/bin/switchboard doctor --config /etc/switchboard --env-file /etc/switchboard/env`
-   → every line `PASS`. Doctor runs as root. Its `--python` (default
+   → every line `PASS` (including `sign-in`, `web push` and `dashboard`). Doctor runs as root. Its `--python` (default
    `/usr/bin/python3`) runs the probes as root and as `sbworker`, so it must be a
    root-owned interpreter that is not group- or world-writable (and neither are its
    directories): check with `stat -L -c '%U %a' /usr/bin/python3` → `root 755`. Doctor
@@ -366,6 +445,16 @@ Run after the first deploy and after every update.
     directory. If every sandboxed Bash command now fails, the whole-directory `denyRead`
     is too broad: narrow it to `.credentials.json`, `projects/` and the other accounts'
     directories (see the M2 execution record, open issues).
+11. Dashboard: on the laptop and on the phone, open `https://<host>.<tailnet>.ts.net/`
+    → redirected to `/app/`, then to Google; sign in with an allowed address → the
+    overview loads and the badge says "live". Signing in with another Google account
+    shows "This Google account is not allowed to use Switchboard." From a device that
+    is not on the tailnet the URL does not resolve at all.
+12. Ask an agent to run a command that needs approval: the question appears on the
+    dashboard's Questions page without a reload, `a` (laptop) or the Allow button
+    (phone) answers it, and Telegram's copy then says "Already answered by user via
+    api." when tapped. With push configured, the subscribed devices get a
+    notification that opens the question.
 
 ## Updating
 
@@ -374,8 +463,10 @@ cd /opt/switchboard/app && git pull
 cd switchboard && UV_PYTHON_INSTALL_DIR=/opt/switchboard/python uv sync --frozen --no-dev
 install -m 0755 .venv/lib/python3.13/site-packages/claude_agent_sdk/_bundled/claude \
   /opt/switchboard/claude/claude
+(cd web-ui && npm ci --ignore-scripts && npm run build)
 systemctl restart switchboard
 ```
 
 If the update changed `deploy/` files, install them again (steps 4 and 9). Then
-checklist items 1 and 7.
+checklist items 1, 7 and 11. Open dashboards pick up the new build by themselves (the
+service worker updates on the next visit).
````

- [ ] **Step 6: Run everything**

Run: `cd switchboard && uv run pytest -q tests/test_doctor.py tests/test_deploy.py`
Expected: `88 passed, 2 skipped`.

Run: `uv run pytest -q && uv run ruff check . && cd web-ui && npm run check && npm run e2e`
Expected: `600 passed, 2 skipped, 1 deselected`; `All checks passed!`; `Test Files  13 passed (13)`, `Tests  41 passed (41)`; the build's `dist/sw.js: shell-only precache, /api and /auth untouched, scope /app/`; `1 passed` for the browser flow.

- [ ] **Step 7: Commit**

```bash
git add switchboard/src/switchboard/doctor.py switchboard/README.md switchboard/deploy/README.md \
  switchboard/tests/test_doctor.py switchboard/tests/test_deploy.py
git commit -m "docs(switchboard): dashboard, Google OAuth and VAPID setup; doctor checks sign-in, push, build

Co-Authored-By: Claude Opus 5.5 (1M context) <noreply@anthropic.com>"
```

---

## Self-review (run against the spec and the brief)

**Coverage** — brief item → task: stack, generated client, staleness test → 8, 9; routing/state/CSS, light/dark → 9; Vitest + Testing Library → 9–14; Playwright Chromium → 15; `dist/` served same-origin, not committed → 8, 9 (`.gitignore`), 16; `/app/` SPA fallback, `/` redirect, M1 pages kept → 8; every route async, no sync DB handlers → 4 (`require_session` async), 5 (`to_thread` git only), 8; auth config and env secret → 1; server-mode refusal, laptop warning → 4; OIDC code + PKCE + state + nonce, ID token checks, `email_verified`, allowlist, hashed session, cookie flags, redirect to `/app/`, logout → 4; mainstream library → 4 (PyJWT); both locks on API and dashboard, `/auth/*` Tailscale only, CSRF kept → 4, 5, 7, 8; Google console steps → 16; fake IdP issuing real tokens → 4, 15; tool-use callback, `run.tool`, `orchestrator.tool`, bounded → 3; SSE with Last-Event-ID, heartbeats, clean shutdown, async generator, justified poll → 6; read endpoints (activity, conversation, queue reorder, accounts) typed → 5; overview, run detail (live feed, files changed via the hardened git helper, send/interrupt/stop), questions with shortcuts, chat streaming, new task, task detail, keyboard `j/k/a/d//` → 10–13; PWA with network-only `/api`/`/auth` → 14; Web Push (VAPID key from env, public key in config, table via Core, endpoints, notifier on question and start failures, title only, non-blocking, retries, 404/410 drop) → 1, 2, 7, 14; E2E against the built app writing `m2b_flow.e2e.json` → 15; security focus (fixation, cookie flags, open redirects, CSRF incl. push and reorder, XSS, secrets, SSE auth and limits, SW scope) → 4–9, 11, 14; deploy build, OAuth, VAPID, doctor → 16. Spec "M2b" milestone outcome ("I watch and steer agents from a laptop or phone browser") → 10–15 end to end.

**Placeholders** — none: every code step carries the code; generated files (`uv.lock`, `package-lock.json`, `schema.d.ts`, `openapi.json`, the PNG icons) come from the exact commands given.

**Type consistency** — checked by running the plan: Python by pytest and ruff after each task, TypeScript by `tsc --noEmit` at each frontend stage (names such as `keys.activity`, `useLiveEvents`, `QuestionCard`, `EventStreams.cursor`, `stop_streams_first`, `require_session(auth, redirect=True)`, `PushNotifier.allow_insecure` are used exactly as defined).

**Review Focus** — five items, each pinned in its owning task (6, 6/9, 9/12, 8, 13).
