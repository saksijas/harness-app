# INFRA-284: immediate local dashboard repair

Scope: the bounded local repair of the startup -> session -> dashboard
flow for the managed local launch (loopback plain HTTP on the operations
console). Two independently reproduced defects, fixed with no new auth
framework and no credential rotation.

## Defect 1 — unauthorized after login (cookie `Secure` over plain HTTP)

**Report.** The operator's cmux browser at `http://127.0.0.1:8787/login`
reached `unauthorized` after a login that server-side succeeded (303
`/console`, session cookie issued, proving the access code valid).

**Root cause.** `SessionCookie.header_value()` in
`src/hermes_orchestrator/remote/auth.py` (and the logout clear-cookie
constant in `src/hermes_orchestrator/remote/console.py`) rendered `Secure`
unconditionally, regardless of the `SessionCookie.secure` field's value.
The managed local launch binds loopback plain HTTP only (`create_
operations_app` refuses to construct for any other bind host — see
`BindHostNotLoopback` in `remote/api.py`), and HTTPS is not supported on
this port. A browser (or any RFC 6265-compliant client, including cmux's
embedded WebKit and httpx's own cookie jar) accepts a `Secure` cookie on
that exact plain-HTTP response but then never sends it back on the same
plain-HTTP origin — the session is silently dropped on the very next
request, which is indistinguishable from "reaches unauthorized after
login."

**The cookie rule (implemented).**

- `SessionCookie.header_value()` (`remote/auth.py`) now emits `Secure`
  only when `self.secure` is true; `HttpOnly`, `SameSite=Strict`,
  `Path=/`, and `Max-Age` are unconditional and unchanged.
- `SessionService.create(fingerprint, *, secure: bool = True)` takes an
  explicit `secure` flag and threads it into the `SessionCookie` it
  builds. The default stays `True` so every caller that doesn't reason
  about the request explicitly keeps the hardened behavior.
- A new `cleared_session_cookie_header(*, secure: bool)` in `remote/
  auth.py` builds the logout clear-cookie through the SAME
  `SessionCookie.header_value()` code path (value `""`, `Max-Age=0`) —
  the login set-cookie and the logout clear-cookie can no longer drift
  apart, because there is only one place that decides whether `Secure`
  renders.
- `remote/console.py` adds `_cookie_secure(request, *, bind_host)`:
  `True` when `bind_host` is not the loopback address, OR the request
  itself is HTTPS (`request.url.scheme == "https"`), OR the closest hop
  of `X-Forwarded-Proto` is `https` (a TLS-terminating proxy in front of
  the loopback listener). Otherwise `False`. Both `POST /login` and
  `POST /logout` call this per request and pass the result into
  `sessions.create(..., secure=...)` / `cleared_session_cookie_header
  (secure=...)`.
- `build_console_router` takes a `bind_host` keyword (default the
  loopback literal). `create_operations_app` already refuses to build
  the app at all for any other bind host (`BindHostNotLoopback`), so its
  one production caller never has a different value to pass — the
  parameter is a second, independent gate and a direct test seam for
  that otherwise-unreachable branch, not a new production code path.

**Remote protection is preserved, not weakened.** A non-loopback bind
still can't reach this code at all (refused at app construction). If
that outer guard were ever relaxed, `_cookie_secure`'s own `bind_host`
check still forces `Secure`. Traffic that looks remote because it is
TLS-forwarded (`X-Forwarded-Proto: https`) also always gets `Secure`.
Only a request that is loopback AND plain HTTP — the one case that is
provably local and provably can't ever carry `Secure` back — omits it.

## Defect 2 — `redaction_failure` 500 on an ordinary project alias

**Report.** Following the issued session to `/console` returned HTTP 500
`redaction_failure`. Durable events reported `view=project,
field=project_alias, matched_term=environment`.

**Root cause.** `StatusViewService._guard` in `remote/views.py` ran a
case-insensitive substring scan for secret-shaped vocabulary
(`FORBIDDEN_VALUE_TERMS`, e.g. `"environment"`, `"token"`, `"secret"`)
against **every** string field of **every** row, and raised
`RedactionError` — aborting the entire summary — on any hit. A project
literally named `environment-alpha` (an entirely ordinary business alias)
tripped the `"environment"` term and took down the whole dashboard, not
just that one field.

**The safe-field model (implemented).** Each `(view, field)` pair is
classified once, in `_VERBATIM_FIELDS` (`remote/views.py`):

- **Safe / verbatim — no scan at all.** Curated aliases and slugs
  (`project_alias`, `worker_alias`, `profile_alias`, `issue_alias`),
  closed-vocabulary states (`state`, `ci_status`, `intent`, `phase`), and
  formatted timestamps (`paused_at`). These come from internal naming or
  configuration, never from arbitrary text a pasted secret could hide
  inside — an ordinary alias containing "environment" is completely
  normal and must render.
- **Everything else — scanned as a last-line guard.** Operator/system-
  authored free text where a real secret could plausibly land by
  accident: `stall_summary`, and the `reason`/`actor` fields on
  `system_state` and `project_pauses`. `_guard` still runs
  `FORBIDDEN_VALUE_TERMS` over these, but a hit now **redacts only that
  one value** to the static placeholder `REDACTED_PLACEHOLDER =
  "[redacted]"` and journals a `redaction_applied` event (`view`,
  `field`, `matched_term` — never the value) instead of raising. The
  rest of the summary — every other project, worker, review, stall —
  still renders.
- **`review.pr_url` — its own, stronger check, first.** `_guard_pr_url`
  now runs the byte-exact configured-repository provenance check
  (`_is_configured_pull_request`) **before** anything else; that check is
  the real access-control gate for review links (a link that isn't
  provably the project's own canonical GitHub pull request must never
  render, full stop) and still raises `RedactionError` /
  `redaction_failure` on failure — this is the one kind of
  "genuinely un-renderable case" the design keeps a page-level failure
  for. Only a URL that has ALREADY passed that check reaches the generic
  last-line vocabulary guard, which — like every other non-safe field —
  redacts rather than fails on a hit (e.g. an authentic PR URL whose
  *repository name* happens to contain a forbidden word).

`RedactionError` / the `redaction_failure` event are therefore reserved
for a value that fails a genuine provenance check (currently: only an
unverifiable `pr_url`); an ordinary vocabulary hit anywhere else redacts
in place under `redaction_applied` and the page still renders 200.

## What changed, file by file

- `src/hermes_orchestrator/remote/auth.py` — `SessionCookie.header_value()`
  respects `self.secure`; `SessionService.create(..., secure=...)`;
  new `cleared_session_cookie_header(*, secure)`.
- `src/hermes_orchestrator/remote/console.py` — `_request_is_https`,
  `_cookie_secure`, `build_console_router(..., bind_host=...)`; `/login`
  and `/logout` compute `secure` per request instead of hardcoding it.
- `src/hermes_orchestrator/remote/views.py` — `_VERBATIM_FIELDS`,
  `REDACTED_PLACEHOLDER`, reworked `_guard` (redact-in-place for non-safe
  fields, no scan for safe fields), `_guard_pr_url` reordered so its own
  provenance check runs first.
- `src/hermes_orchestrator/remote/api.py` — **unchanged.**
  `build_console_router`'s `bind_host` parameter defaults to the loopback
  literal, matching `RemoteDependencies.bind_host`'s own default and the
  only value `create_operations_app` ever allows through, so the one
  production call site needed no edit.
- `src/hermes_orchestrator/orchestrator_workspace.py` — **unchanged.** It
  only opens the console's existing loopback URL in a cmux browser
  surface (`default_console_url()`); there is no session hand-off
  mechanism there to adjust, and the URL itself doesn't change. See
  "no manual sign-in friction" below for why this is the right scope
  boundary for this repair.
- Templates — **unchanged.** No field names or shapes changed; a
  redacted value is still just a `str` the existing autoescaped Jinja
  templates render as-is.
- Tests — `tests/remote/test_console_login.py` and
  `tests/remote/test_views.py` updated/extended (see below).

## No new auth framework, no forced re-login

The fix reuses the existing keychain-backed `SessionService` and
`RemoteCredentialService` exactly as they were: signed, self-contained
session claims (HMAC-SHA256 over the signing secret already stored in
Keychain), verified statelessly against that signing key. Because
verification depends only on the signing key and the claims payload —
never on any in-process server state — a session issued by one `serve`
process already survives a cold restart of a new process pointed at the
same signing secret, with **no re-entry of the credential**, once the
cookie the browser is actually willing to keep is not marked `Secure` on
plain HTTP. That capability already existed; the `Secure` bug was simply
preventing it from ever being exercised. `docs/infra-284-local-dashboard-
repair.md` (this file) and the new `test_session_survives_a_cold_restart_
of_the_serve_process` test are the proof; no new mechanism was built.

`orchestrator_workspace.py` was deliberately left untouched: it only
opens the console's existing URL in a cmux browser surface and has no
session hand-off of its own to change. Within one still-valid session
(15 minutes, unchanged `SESSION_LIFETIME`), the operator now gets that
"no manual sign-in friction" for repeated `/console` opens, reloads, and
even a `serve` restart — the very first login of a session still needs
the one-time access code, exactly as the issue asked for ("do not rotate
the credential or ask the operator to repeat it," not "never ask for it
at all").

## Verification

### Unit / integration tests through the real serve app

`tests/remote/test_console_login.py` (new/updated):

- `test_issued_cookie_carries_the_hardened_attributes` — updated: over a
  loopback plain-HTTP login, `Secure` is now asserted **absent**;
  `HttpOnly`, `SameSite=Strict`, `Path=/`, `Max-Age=900` still present.
- `test_issued_cookie_is_secure_when_traffic_is_forwarded_https` — new:
  a login carrying `X-Forwarded-Proto: https` still gets `Secure`.
- `test_secure_attribute_forced_for_a_non_loopback_bind_host` — new:
  `build_console_router(..., bind_host="0.0.0.0")` forces `Secure` even
  over a plain-HTTP request (the otherwise-unreachable defense-in-depth
  branch, exercised directly since `create_operations_app` never passes
  anything but the loopback host in production).
- `test_session_persists_through_the_clients_own_cookie_jar` — new: uses
  httpx's OWN cookie jar (not a hand-copied cookie value) across
  `POST /login` (redirect-followed) then a fresh `GET /console`. httpx's
  jar enforces the `Secure` attribute against the request scheme exactly
  like a real browser — proven directly (see the reproduction below) —
  so this is the closest in-process proof available, short of a real
  browser, that the fix (not merely a test harness workaround) keeps the
  session alive.
- `test_session_survives_a_cold_restart_of_the_serve_process` — new: a
  session from one `SessionService`/app instance authenticates against a
  brand new instance built over the same keychain-backed signing secret
  and a fresh sqlite file — a cold restart of `serve` over the same
  disposable state dir, no re-login.

`tests/remote/test_views.py` (new/updated):

- `test_project_alias_containing_a_forbidden_word_renders` — new: the
  exact reported repro (`project_alias="environment-alpha"`) renders,
  `sink.events == []`.
- `test_suspect_looking_alias_renders_verbatim` — updated (was
  `test_suspect_alias_fails_closed_case_insensitively`): a
  `worker_alias` containing `"PASSWORD"` now renders verbatim, no event.
- `test_suspect_stall_summary_is_redacted_not_failed`,
  `test_suspect_system_state_reason_is_redacted_not_failed`,
  `test_suspect_project_pause_reason_is_redacted_not_failed`,
  `test_suspect_project_pause_actor_is_redacted_not_failed` — updated /
  new: each now expects the summary to render (not raise), the one
  matching field replaced by `REDACTED_PLACEHOLDER`, one
  `redaction_applied` event, the raw secret-looking value absent from
  both the rendered summary and the event payload.
- `test_authentic_pr_url_with_a_forbidden_word_is_redacted_not_failed` —
  new: a `pr_url` that passes the byte-exact provenance check but whose
  *repository name* contains a forbidden word (`acme/token-service`)
  redacts to the placeholder instead of failing the page — the
  "genuinely sensitive value in an unsafe field" case.
- Every existing `pr_url` provenance test (unmapped project, cross-
  project binding, foreign/lookalike hosts, scheme tricks, malformed pull
  numbers, `?query`/`#fragment` additions) is unchanged and still passes:
  the provenance check itself was not weakened, only reordered to run
  first.

### Reproducing the httpx-cookie-jar enforcement (before writing the test)

To confirm httpx's own cookie jar enforces `Secure` the same way a real
browser does (so the new jar-based test is a meaningful proof, not an
artifact of manual cookie copying), a minimal Starlette app was probed
directly:

```
$ .venv/bin/python /path/to/httpx_cookie_probe.py   # Secure; over http://testserver
login final url: http://testserver/console status 200 body: cookie=None
jar cookies: <Cookies[<Cookie sess=abc123 for testserver.local />]>
second get body: cookie=None          # <- cookie stored but NEVER sent back

$ .venv/bin/python /path/to/httpx_cookie_probe2.py  # no Secure; over http://testserver
login final url: http://testserver/console status 200 body: cookie='abc123'
jar cookies: <Cookies[<Cookie sess=abc123 for testserver.local />]>
second get body: cookie='abc123'      # <- cookie round-trips correctly
```

### Live check: real socket, real `curl` with a cookie jar

`serve`'s actual production wiring (`build_console_dependencies` +
`create_operations_app`, unmodified) was run over: an ephemeral port
(`uvicorn.Config(..., port=0)`, never 8787), a disposable temp-directory
sqlite database, and an in-memory `FakeKeychain` (never the real macOS
Keychain) seeded through the real `RemoteCredentialService.initialize()`
— the same pattern `tests/integration/test_remote_security_acceptance.py`
already uses. The configured project was `{"environment-alpha":
"acme/widgets"}` (the exact reported alias shape).

Commands (credential value never shown; only its length is printed):

```
POST /login   -> curl -D headers.txt -c cookies.txt -o /dev/null -w '%{http_code}' \
                 --data-urlencode "passcode=$CREDENTIAL" $BASE/login
GET  /console -> curl -b cookies.txt -w '\n%{http_code}' $BASE/console
GET  /projects/environment-alpha -> curl -b cookies.txt -w '\n%{http_code}' $BASE/projects/environment-alpha
POST /login (forwarded) -> curl -D fwd-headers.txt -H 'X-Forwarded-Proto: https' \
                 --data-urlencode "passcode=$CREDENTIAL" $BASE/login
GET  /console (new app instance, same disposable dir/keychain, new ephemeral port) -> curl -b cookies.txt ...
```

Output (abridged):

```
[setup] credential length=43 (value never printed)
[setup] server bound to http://127.0.0.1:58242 (ephemeral port, not 8787)
[1] GET /login -> exit=0                                  # "Sign in" renders anonymously
[2] POST /login -> http_status=303
[2] Set-Cookie attributes: hermes_remote_session=<redacted>; HttpOnly; SameSite=Strict; Path=/; Max-Age=900
     (no Secure)
[2] cookie jar secure column: FALSE                        # curl's own Netscape-format cookie jar
[3] GET /console (cookie jar) -> http_status=200            # session persisted; "environment-alpha" rendered; no redaction_failure
[4] GET /projects/environment-alpha -> http_status=200      # read-only project page rendered; no redaction_failure
[5] GET /console again (reload) -> http_status=200
[6] POST /login with X-Forwarded-Proto: https -> Secure present
[7] Cold restart: GET /console (same cookie jar, new app instance, new ephemeral port) -> http_status=200
ALL LIVE CHECKS PASSED
```

### Live check: the actual cmux browser (real WebKit), not a mocked client

The disposable server above was left running (same ephemeral port,
same disposable state, same in-memory keychain), and driven from a
**brand new, isolated cmux workspace** (`cmux new-workspace --focus
false`) so the operator's real panes/workspaces were never touched or
focused — the new workspace and its one browser surface were closed
(`cmux close-surface` / `cmux close-workspace`) immediately afterward,
and the disposable server and its temp directory were then also torn
down. `cmux list-workspaces` before and after confirms only the
throwaway `workspace:15` was created and removed; the operator's
existing workspaces (`pr2 lead`, `agent-orchestration lead`, `Harness
Architecture Coordinator`) were untouched and `pr2 lead` remained the
selected/focused one throughout.

Steps and real output from that browser surface:

1. `cmux new-pane --type browser --workspace workspace:15 --url
   http://127.0.0.1:<port>/login --focus false` — real login page loads.
   `cmux browser snapshot --compact` confirms `heading "Sign in"`.
2. `cmux browser fill '#passcode' <credential>` then `click 'button
   [type=submit]' --snapshot-after` — form submits.
3. `cmux browser get url` -> `http://127.0.0.1:<port>/console` (the
   303 redirect was followed by the real browser).
4. `cmux browser get text body` ->

   ```
   Hermes operations console
   ...
   Projects
   environment-alpha — registered (0s)
   ...
   Sign out
   ```

   The dashboard renders with real data and the exact reported alias,
   no `redaction_failure`.
5. **The actual regression check:** `cmux browser reload`, then `get
   url` / `get text body` again -> still `http://127.0.0.1:<port>
   /console`, still the full authenticated dashboard, `environment-alpha`
   still rendering. Before this fix this reload would have landed on
   `unauthorized` (the reported defect): the browser had already
   accepted a `Secure` cookie over plain HTTP on the login response and
   silently dropped it on every request after.
6. `cmux browser goto http://127.0.0.1:<port>/projects/environment-alpha`
   -> the read-only project page renders (`Project environment-alpha`,
   `State`, `registered (0s)`, empty Workers/Queue/Reviews/Stalls
   sections, `Back to status`), proving the console-and-launcher-reuse
   read path end to end after login, reload, and a direct-URL project
   view.

This is real, scriptable cmux browser automation (`cmux browser ...`
against an embedded WebKit surface) — not `osascript` against the
operator's Safari (which was correctly avoided per the task's
constraint) and not a mocked httpx client.

### Test suite and lint

```
$ pgrep -f '[p]ytest tests/'            # clear before running (host-wide serialization)
$ ls tests | grep remote                # -> remote   (no top-level tests/test_remote_*.py exist)
$ .venv/bin/python -m pytest tests/remote tests/test_orchestrator_workspace_console.py -q -p no:cacheprovider
651 passed in 36.80s
$ .venv/bin/python -m pytest tests/test_cli.py -k "serve or dashboard or console" -q -p no:cacheprovider
6 passed, 555 deselected in 0.84s
$ .venv/bin/ruff check src/hermes_orchestrator/remote/auth.py src/hermes_orchestrator/remote/console.py \
    src/hermes_orchestrator/remote/serve.py src/hermes_orchestrator/remote/views.py \
    src/hermes_orchestrator/remote/api.py tests/remote/test_views.py tests/remote/test_console_login.py
All checks passed!
```

`tests/test_remote_views.py` and `tests/test_remote_serve.py` (named in
the verification recipe) do not exist in this repository — the
equivalent coverage lives at `tests/remote/test_views.py` and is
exercised through `tests/remote/test_console.py` / `test_console_login.py`
against the real `serve.py`-wired app; both were run above.

## What the operator should see after activation

- Opening the managed local launch's cmux pane and signing in once with
  the existing Keychain access code now reaches and **stays on** the
  dashboard: reloading the pane, reopening `/console` later in the same
  15-minute session, and even a `serve` restart over the same state
  directory all keep the operator signed in — no repeated prompts, no
  credential rotation, no re-typing the code.
- Every project alias renders exactly as configured, including one that
  happens to contain a word like "environment" — the dashboard no longer
  goes down over an ordinary name.
- A read-only project page (`/projects/<alias>`) is reachable and renders
  real data after login, reload, and a cold start.
- Nothing about remote access changed: a non-loopback bind is still
  refused outright at startup, and any request that looks like it
  arrived over TLS (a proxy in front, or `X-Forwarded-Proto: https`)
  still gets the fully hardened `Secure` cookie.

## Caveats / what could not be verified

- The fix was verified end-to-end against a real, unmodified production
  `serve` app instance (`build_console_dependencies` +
  `create_operations_app`) over a real TCP socket, driven both by `curl`
  with a cookie jar and by the actual cmux embedded-WebKit browser
  surface (`cmux browser ...`) — not only a mocked ASGI-transport client.
  This is the strongest verification available without touching the
  operator's real port-8787 instance or real Keychain credential, both
  of which the task explicitly forbids.
- The live cmux-browser check used a **throwaway** credential from an
  in-memory `FakeKeychain` seeded for that one disposable server process
  — never the operator's real Keychain-stored access code, which was
  never read, rotated, or displayed at any point in this work.
- `osascript` against the operator's actual Safari was correctly not
  used (explicitly disallowed); the cmux browser surface automation used
  instead is a full substitute (a real WebKit-family renderer, real
  cookie handling, real navigation and reload), run in an isolated,
  newly created and then fully torn-down cmux workspace so the
  operator's existing panes were never touched or refocused.
- This change does not add TLS support to port 8787 (explicitly out of
  scope — "HTTPS on this port is unsupported" is a fact the fix accounts
  for, not a gap it closes) and does not change `SESSION_LIFETIME` (15
  minutes) or build any new authentication mechanism.
- `orchestrator_workspace.py` was not modified; there is currently no
  session hand-off code there to adjust (it only opens the console's
  existing URL), so "no manual sign-in friction" is delivered entirely
  by the cookie fix keeping an existing session alive across reload and
  restart, not by a new hand-off mechanism.
