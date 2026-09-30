# INFRA-356 — open the local dashboard without login or an access code

Prepared on `prep/infra-356` from `main` 0ec82b5f. Harness terminology:
"Console" is the server-rendered operations console; `hermes` is one
runtime adapter, not the system.

## 1. Diagnosis — how the console authenticates today

### 1.1 One application credential, one cookie session

- `src/hermes_orchestrator/remote/auth.py:94` `RemoteCredentialService`
  holds a single application token in macOS Keychain under
  `hermes-orchestrator-remote` / `token`
  (`auth.py:29`, `auth.py:30`); `verify()` (`auth.py:177`) is a
  constant-time compare. `remote-auth-init` displays it exactly once.
- `src/hermes_orchestrator/remote/auth.py:266` `SessionService` mints an
  HMAC-SHA256-signed compact-JSON cookie
  (`hermes_remote_session`, `auth.py:32`) bound to a client fingerprint
  and a 900 s lifetime (`auth.py:33`).
- `src/hermes_orchestrator/remote/auth.py:347` `CsrfService` *can* bind
  a token to session id, method and path, keyed by a domain-separated
  HMAC over the same Keychain signing secret (`auth.py:37`,
  `auth.py:353`). The console never passes `method`/`path`, so in
  practice every console token is bound to **the session id alone**
  (the defaults `method="POST", path="/"`), and a token rendered on one
  console page verifies on any other console POST route. Pre-existing;
  deliberately not changed in this lane. A token is still unguessable
  without the signing secret.
- `src/hermes_orchestrator/remote/auth.py:382` `LoginRateLimiter`: five
  failures per 15 minutes per (peer address, fingerprint).

### 1.2 The login page and the cookie check

- Login page: `remote/console.py:1135` (`GET /login`) and
  `remote/console.py:1147` (`POST /login`, the passcode form). On
  success it calls `sessions.create(...)` and 303s to `/console`
  (`console.py:1164`–`console.py:1170`).
- The cookie check every console route shares:
  `remote/console.py:1028` `_authenticate` — no cookie, or a cookie that
  fails `SessionService.verify`, raises `_PageError(401,
  "unauthorized")`.
- The JSON API has its own copy: `remote/api.py:303` `_authenticate`
  raising `_ApiError(401, "unauthorized")`.
- Service origin: `remote/console.py:1192` (`GET /`) 303s to `/login`
  when there is no valid cookie — this is the redirect an operator's
  fresh browser profile hits today.
- CSRF on mutations: `remote/console.py:1037` `_require_csrf` (hidden
  `csrf` form field) and `remote/api.py:312` (`X-CSRF-Token` header).
- Cookie hardening lives in one place, `auth.py:199`
  `SessionCookie.header_value`; `Secure` is decided per request by
  `remote/console.py:235` `_cookie_secure` (INFRA-284: loopback plain
  HTTP must not carry `Secure`, or the cookie is never sent back).

### 1.3 Listeners — there is exactly ONE, and it is shared

- `remote/api.py:293` `create_operations_app` **refuses at construction
  time** to build the app for any bind host but `127.0.0.1`
  (`api.py:296`, `BindHostNotLoopback` at `api.py:78`). So there is no
  second, remote-only listener to route on: one loopback socket serves
  everything.
- Remote access is a **reverse proxy on this same host**:
  `docs/operations/remote-access.md:48` — `deploy-serve-enable` runs
  exactly `tailscale serve --bg --yes http://127.0.0.1:8787`
  (`deploy/tailscale.py` `serve_enable_argv`, rendered at
  `deploy/lifecycle.py:1988`). `docs/operations/remote-access.md:19`:
  "exposed to the tailnet only, from loopback http://127.0.0.1:8787
  behind Tailscale Serve".

  **Therefore the TCP peer address is NOT proof of locality.** Every
  tailnet request arrives on the same `127.0.0.1` listener with a
  `127.0.0.1` peer. Any rule that trusted `request.client.host` alone
  would hand the whole tailnet an unauthenticated console.

- Photon (`remote/photon*.py`) is a *messaging* gateway into the same
  `ConfirmationService`; it is not an HTTP client of this listener and
  shares no route with it (`docs/operations/photon.md`). Its sidecar
  binds its own loopback port (8790) for its own gRPC bridge. It is
  therefore not a path into the console and is unaffected here.

### 1.4 What a request already knows about its own origin

- `request.client.host` — the TCP peer. Always loopback here, see above.
- `request.scope["server"]` — the listening `(host, port)`. This is the
  only unforgeable statement of *which* listener accepted the
  connection and on what port.
- The `Host` header — chosen by the browser from the URL bar. A remote
  page whose DNS resolves to `127.0.0.1` (DNS rebinding) sends its OWN
  name here, never `localhost`; `Host` is a forbidden header for
  `fetch`/`XHR`, so script cannot spoof it.
- Forwarding headers — `X-Forwarded-For` / `-Proto` / `-Host`,
  `Forwarded`, `Via`, `CF-Connecting-IP`, `True-Client-IP`,
  `X-Real-IP`, and Tailscale Serve's `Tailscale-User-*` identity
  headers. Their presence positively identifies a relayed request.
  (`_request_is_https`, `console.py:224`, already reads
  `X-Forwarded-Proto` for exactly this reason.)
- `Origin` / `Referer` — present on cross-site state-changing requests.

### 1.5 How the harness-managed cmux launch opens the console today

- `orchestrator_workspace.py:131` `default_console_url()` returns
  `http://127.0.0.1:<port>/`, port default `8787`
  (`orchestrator_workspace.py:128`).
- `cmux.py:296` `validate_console_url` refuses anything but
  `http://127.0.0.1:<port>/...` or `http://localhost:<port>/...` with
  **no userinfo, no query string, no fragment** — the grammar makes a
  credential-in-the-URL unrepresentable.
- So the launcher already carries no code or token
  (`docs/infra-341-browser-console-startup.md:170`–177: "the browser
  pane is simply pointed at `http://127.0.0.1:8787/` and the existing
  cookie-session flow takes it from there"). The defect is purely that
  `GET /` then 303s to `/login` and the operator has to type the
  one-time application credential — and re-type it whenever the 900 s
  cookie lapses or the profile is cleared.

## 2. The locality rule (what this change adds), file:line

`remote/console.py` gains one predicate, `request_is_local`
(`console.py:334`), and `_authenticate` (`console.py:1179`) falls back
to it; `GET /` (`console.py:1353`) stops redirecting a local browser to
`/login`. `remote/api.py:494` now actually passes
`RemoteDependencies.bind_host` into `build_console_router`, so the
loopback-bind clause (and the INFRA-284 cookie `Secure` decision, whose
docstring already claimed to be a second gate) is genuinely wired
rather than defaulted.

Helpers: `_is_loopback_address` (`console.py:312`),
`_carries_relay_header` (`console.py:326`),
`_local_session_claims` (`console.py:360`). The Host check is inline in
`request_is_local` (`console.py:353`–`356`): the parser it replaced is
deleted (see the corrections section below).

A request is **local** only when ALL of these hold:

1. the router was built for the loopback bind host (`bind_host ==
   127.0.0.1`);
2. the listener that accepted the connection names a port —
   `request.scope["server"]`. This clause establishes the port clause 5
   compares against; it does **not** prove the listener's address (it
   only checks the port is an int). Clause 1 plus
   `create_operations_app`'s `BindHostNotLoopback` refusal are what make
   the listener loopback;
3. the TCP peer is a loopback address (`127.0.0.0/8`, `::1`, or an
   IPv4-mapped loopback);
4. **no** forwarding/relay header is present (exact names plus the
   `x-forwarded-` and `tailscale-` prefixes);
5. the `Host` header is **exactly** `127.0.0.1:<listener port>` or
   `localhost:<listener port>` (case-insensitive) — a whole-string
   compare, no parsing.

A local request is authenticated as one shared console session whose id
is a per-process random value (`local_session_id`, `console.py:1164`). That id feeds the
existing `CsrfService` and `ConfirmationService` bindings unchanged, so
every mutation still needs a CSRF token the caller can only have got by
reading a page this server rendered.

Anything that fails ANY clause gets exactly today's behaviour: 401
`unauthorized` on a console route, a 303 to `/login` from `/`.

## 3. Threat cases considered, and why each is closed

| Case | Closed by |
| --- | --- |
| Tailnet request relayed by `tailscale serve` into the same loopback listener | **Clause 4 alone** against a hostile tailnet client: Tailscale Serve forwards the CLIENT's `Host` verbatim (`serve.go` sets `r.Out.Host = r.In.Host` and selects the handler by TLS SNI), so a `curl` on the tailnet can send `Host: 127.0.0.1:8787` and pass clause 5 — what refuses it is the `X-Forwarded-Host`/`-For` Serve always adds. Clause 5 is what refuses an ordinary tailnet browser (`Host` is the MagicDNS FQDN). These are not two gates for one attacker; each is the sole gate for one attacker, and neither can be dropped. |
| Any other reverse proxy / tunnel / relay on this host | Clause 4 for a header-setting relay; clause 5 for the `Host` it forwards; clause 5's port equality for a relay that forwards to a different port than the URL names. A relay that strips every header *and* rewrites `Host` to `127.0.0.1:<the exact bound port>` is indistinguishable from a local browser by construction — it is the operator deliberately re-publishing loopback, which is already out of the product's threat model (`tailscale serve` is the supported path and is caught). |
| Attacker forges `X-Forwarded-For: 127.0.0.1` to look local | Presence of a forwarding header **refuses**; it is never used to *grant*. Fail-closed direction. |
| DNS rebinding: a remote page resolving to `127.0.0.1` | **Clause 5 alone** — that browser sends no forwarding header, so clause 4 does not bite. The browser sends the attacker's own hostname in `Host`, and `Host` cannot be set from script. |
| Cross-site POST driving the operator's local browser (CSRF) | The pre-existing `_require_csrf`: the token is HMAC'd with the Keychain signing secret and bound to **the session id only** — every console call uses `csrf.issue(session_id)` / `csrf.verify(session_id, token)` with `CsrfService`'s default `method="POST", path="/"` (`auth.py:363`–`379`), so a token scraped from one console page is accepted on every other console POST route. That is pre-existing and unchanged here (not re-bound in this lane). What stops a cross-origin caller is that it cannot READ a rendered page at all: no CORS headers are emitted, CSP is `default-src 'self'; frame-ancestors 'none'; form-action 'self'` (`api.py:69`), so it never obtains a token — it gets 403 `csrf_rejected`. |
| Non-loopback peer reaching the listener directly | Clause 3, plus `create_operations_app`'s existing refusal to bind anything but loopback. |
| Stale/expired/cleared cookie on the local browser | `_authenticate` falls through to the locality check, so the console reopens with no operator step. |
| Someone with a shell on this host | In scope by design: "local access is console access" is exactly what the issue asks for. **New exposure, accepted by the operator:** every principal that can connect to the loopback port gets console authority with no secret. A process running as the operator's macOS user with Keychain access could already read the access code (`keychain.py:41`–`57` shells out to `security`, so `security find-generic-password -w -s hermes-orchestrator-remote -a token` returns it without a prompt) and loses nothing. Other macOS user accounts, App-Sandboxed apps, containers and VMs with host-loopback reach, and agent children whose policy blocks `security`/Keychain but allows loopback could NOT read it before and now do not need it: Harness's own workers can drive retry / reprioritize / request-cleanup / approve-stall / queue-issue with one `curl`. |

## 4. Deliberately NOT built

- **No change to `/api/*`.** The JSON surface (`remote/api.py`) is the
  phone/tailnet/programmatic path; the server-rendered console never
  calls it (the templates and `static/console.js` contain no `fetch`).
  Leaving it alone keeps every existing remote-access assertion true —
  including the runbook's `curl -i http://127.0.0.1:8787/api/status`
  → 401 — and keeps the blast radius to the browser surface the issue
  is about.
- **No new setting and no new kill switch.** The scope text asks for
  none; the existing `bind_host` is the only knob and it already gates
  the rule. Turning the behaviour off is `tailscale serve reset` plus
  not opening the browser, exactly as before.
- **No new identity or authentication framework**, no second listener,
  no new route, no change to `/login`, `/logout`, the credential
  service, the rate limiter or the cookie attributes. `/login` still
  works for anyone who wants it.
- **No added same-origin (`Origin`/`Referer`) check.** The scope for
  that was "add one if none exists"; CSRF protection on every
  state-changing console route already exists and is strictly stronger
  (an unguessable per-session/method/path MAC). Adding a second,
  weaker check would be the "too defensive" failure mode.
- **No local session revocation.** `POST /logout` clears the cookie and
  redirects to `/`; a subsequent local request is re-authenticated by
  locality. That is the intended behaviour ("no manual operator step is
  needed to recover the local session"), not an oversight. The Log out
  button therefore cannot sign a local operator out — it returns them
  to the open console (pinned by
  `test_local_logout_lands_the_browser_back_on_the_open_console`). A
  relayed browser is unaffected: its cookie is gone, so `/` sends it to
  `/login` exactly as the direct redirect did. Since locality is now
  decided before the cookie, logout revokes the cookie's own session too
  when the two differ (`console.py:1336`–`1342`), so signing out of a
  local browser still kills the cookie it clears.

## 5. Tests

`tests/remote/test_console_local_access.py` drives a **real
`uvicorn.Server`** over an ephemeral loopback port (`port=0`, never
8787) built from the real `build_console_dependencies`, with only the
macOS-Keychain I/O object substituted by the in-memory `FakeKeychain`
seeded through the real `RemoteCredentialService.initialize()` — the
same pattern `tests/integration/test_remote_security_acceptance.py`
already uses. Cases: cookieless local console; `X-Forwarded-For`;
`Forwarded`; `Tailscale-User-Login`; foreign `Host` (rebinding);
`Host` with the wrong port; simulated non-loopback peer; cross-origin
state-changing POST; and the launcher URL carrying no credential.


## 6. Test results and pre-existing failures found

- `tests/remote/test_console_local_access.py` — 21 passed (each local
  case seen failing first against unmodified `console.py`).
- `tests/remote/test_console.py` 94 passed; `test_console_login.py`
  20 passed; `test_console_browser.py` 38 passed; `test_api.py`
  64 passed; `test_orchestrator_route.py` + `test_serve.py` 15 passed;
  `tests/integration/test_remote_security_acceptance.py` 36 passed,
  3 skipped. All unchanged.
- `tests/deploy/test_install_lifecycle.py` — 161 passed. Note that
  `test_remote_access_doc_matches_render_runbook` was **already failing
  on main 0ec82b5f**: the checked-in doc had acquired a hand-written
  "Canonical terms:" paragraph that `_render_runbook` never produced.
  Since this change edits that generated doc, the paragraph is carried
  into the generator (exactly what the paragraph itself asks for) and
  the doc regenerated, so the drift test is green again.
- `tests/test_dashboard_sources.py::test_work_graph_fact_edges_mark_prerequisite_release`
  fails, and fails identically on main 0ec82b5f (verified against a
  clean `git archive` of that commit). Unrelated to this change.

## 7. Negative control, and one thing uvicorn already does for us

The refusal cases here assert today's behaviour, so they cannot fail
before the change; to prove they actually bite, `request_is_local` was
temporarily weakened to `return True` after the peer check (peer
address alone, the naive rule this issue could easily have shipped).
Result: **11 of the 21 tests fail** — every forwarding-header case, the
forged loopback `X-Forwarded-For`, the foreign `Host` (rebinding) case
and the wrong-port `Host` case. The weakening was reverted immediately;
the committed tree is the strict rule.

That control also surfaced a useful fact: `uvicorn.Config` defaults to
`proxy_headers=True` with `forwarded_allow_ips=None` (i.e. 127.0.0.1),
so at the production entry point uvicorn itself REWRITES
`scope["client"]` from `X-Forwarded-For` when the peer is loopback. A
relayed request therefore already presents a NON-loopback peer to this
code, and clause 3 refuses it on its own — which is why the
`x-forwarded-for` case was the one forwarding-header test the weakened
build still passed. This is defence in depth, not the rule: clause 4
refuses on the header's mere presence regardless of what any server
does with it, and clause 5 refuses on the `Host` independently, so the
rule does not depend on uvicorn's setting staying at its default.
Note what this control also shows: for the forged `X-Forwarded-For:
127.0.0.1` case, clause 4 is the ONLY thing that refuses. See the
corrected section 3 rows — each of clauses 4 and 5 is the sole defence
against one attacker class, not a redundant pair.

## 8. Accepted trade (operator decision, 2026-09-21)

The operator was shown the cost and accepted it: no login on the local
console, not re-scoped to a long-lived session. Plainly: anything that
reaches `127.0.0.1:8787` with a loopback `Host` and no forwarding header
has full console authority with no secret — other macOS users, Docker
containers via `host.docker.internal`, `ssh -R`, `socat`, nginx
`proxy_pass`, `tailscale serve --tcp`, and Harness's own worker agents
via `curl`. Never forward or proxy this port; no code can tell a relay
apart from a local caller. What changed: those callers previously needed
the access code — same-user processes with Keychain access could already
read it. The supported remote path stays `tailscale serve` in HTTP mode,
and `verify_serve_status` (`deploy/tailscale.py:38`–`118`) refuses the
TCP-forward and Funnel shapes.

## 9. Corrections after the independent security critique

Critique: `artifacts/agent-orchestration/infra356-critique-e17cb853.md`
(0 BLOCKER, 1 MAJOR, 6 MINOR, 2 TOO-DEFENSIVE, 4 DOC-UNTRUE). Each
finding was re-verified against this tree before it was acted on.

| Finding | Change | Test |
| --- | --- | --- |
| MAJOR-1 + DOC-UNTRUE-1: the runbook never stated the trade; "not a regression" was untrue for other users, sandboxed apps, containers and Keychain-denied agents | `deploy/lifecycle.py:1975`–`2020` (the generator) and the regenerated `docs/operations/remote-access.md:25`–`70`; notes section 8 and the section 3 shell row | `tests/deploy/test_install_lifecycle.py::test_remote_access_doc_matches_render_runbook` (generator and doc identical) and `::test_runbook_is_complete_ordered_activation_guide` |
| MINOR-1: `Host: 127.0.0.1:\xb2` reached a 500 — `str.isdigit()` accepts `²`, `int()` raises | subsumed by MINOR-2: the parser is gone (`console.py:353`–`356`) | `test_a_non_ascii_port_refuses_instead_of_raising` (raw socket; seen 500 before, 401 after) |
| MINOR-2: Host acceptance wider than any local browser | whole-string compare against `127.0.0.1:<port>` / `localhost:<port>`; `_host_header_is_this_loopback_listener` and `_LOOPBACK_HOST_NAMES` deleted (`console.py:353`) | `test_only_the_two_exact_loopback_host_strings_are_local` (11 forms), `test_the_two_accepted_host_forms_open_the_console`, `test_a_missing_or_repeated_host_fails_closed`, `test_the_managed_launch_url_carries_no_code_or_token` |
| MINOR-6: denylist gaps | prefix widened to `tailscale-`, `cdn-loop` added (`console.py:288`–`309`) | `test_a_forwarding_header_still_requires_login[tailscale-funnel-request / tailscale-headers-info / cdn-loop]` |
| MINOR-5: a lapsed cookie stranded one POST with `csrf_rejected` | locality is decided before the cookie; the cookie read is one helper (`console.py:1166`–`1192`); logout revokes the cookie session too (`console.py:1335`–`1342`) | `test_a_lapsing_cookie_does_not_strand_the_next_local_post` (403 before, 200 after), `test_an_unusable_cookie_falls_through_to_the_local_path[lapsed/garbage]`, `test_an_unusable_cookie_on_a_relayed_request_still_refuses`, `test_a_remote_session_token_is_refused_on_the_local_session`, `test_a_local_token_is_refused_on_a_remote_cookie_session`, `test_local_logout_lands_the_browser_back_on_the_open_console` |
| TOO-DEFENSIVE-1: `bind_host` defaulted to the permissive value | the parameter is required on `build_console_router` (`console.py:1141`); the one caller already passes it (`api.py:494`) | `test_a_non_loopback_bind_host_is_never_local` |
| DOC-UNTRUE-2: "two independent gates" | section 3 rows rewritten: clause 4 is the only gate against a hostile tailnet client (Tailscale Serve preserves the client's `Host`), clause 5 the only gate against a rebinding browser; neither can be dropped | — (documentation) |
| DOC-UNTRUE-3: CSRF "bound to session id + method + path" | sections 1.1 and 3 now say bound to the session id only, so a token from one console page works on another route; CSRF binding deliberately unchanged in this lane | — (documentation) |
| DOC-UNTRUE-4: clause 2 claimed to prove the listener is loopback | section 2 clause 2 rewritten; the code comment (`console.py:265`–`267`) matches | — (documentation) |
| TOO-DEFENSIVE-2: six exact relay names are unreachable on this host | kept deliberately. A denylist entry costs one string compare and can only ever refuse; since the list is incomplete by construction (MAJOR-1), an entry that might match stays. Recorded at `console.py:302`–`309` | — |

### Second critique — delta `e17cb853..3a674101`

Critique: `artifacts/agent-orchestration/infra356-critique2-3a674101.md`
(SHIP WITH FOLLOW-UPS; 0 BLOCKER, 0 MAJOR, 4 MINOR, 1 DOC-UNTRUE). Each
finding was reproduced against this tree before it was acted on.

| Finding | Change | Test |
| --- | --- | --- |
| MINOR-1: `POST /logout` redirected to the literal `/login`, so a local operator who clicked Log out was shown a passcode form — the stranding this issue exists to remove, surviving on the one refactored cookie read (`login_form`) that did not get the locality check | logout redirects to `/` instead (`console.py:1343`–`1348`). `login_form` is deliberately left cookie-only: visiting `/login` on purpose is how an operator checks the access code before going remote, and nothing now sends a local browser there | `test_local_logout_lands_the_browser_back_on_the_open_console` (seen failing: `assert '/login' == '/'`; it also asserts `GET /login` still renders the form for a local caller), `test_logout_revokes_clears_and_blocks` (relayed: `/` → `/login`) |
| MINOR-2: the delta's one new security branch — revoking the cookie's session at logout when it differs from the authenticated session (`console.py:1336`–`1342`) — had no test | none (the branch was already correct); the critique's probe became a test | `test_local_logout_also_revokes_the_cookie_session_the_browser_carried` (seen failing at 200 ≠ 401 with the branch disabled in a scratch copy of `console.py`, restored immediately after) |
| DOC-UNTRUE-1: the runbook said tailnet traffic "fails those checks" (plural). Tailscale Serve forwards the client's `Host` verbatim, so a tailnet client that forges `Host: 127.0.0.1:8787` passes the Host check and only the forwarding-header check refuses it | the generator paragraph now names the single check (`deploy/lifecycle.py:2015`–`2023`) and the regenerated `docs/operations/remote-access.md:65`–`75` says so; wording stays clear of `FORBIDDEN_ARTIFACT_TERMS` and introduces no phrase the ordering assertion tracks (notably not "MagicDNS") | `tests/deploy/test_install_lifecycle.py::test_remote_access_doc_matches_render_runbook`, `::test_runbook_is_complete_ordered_activation_guide`, `::test_render_artifacts_writes_exactly_expected_files` (the banned-term sweep) |

Not changed, and why:

- **MINOR-3, cross-site GETs.** They now authenticate for a local
  browser (`Origin: https://evil.example`, `Sec-Fetch-Site: cross-site`
  → 200), and `GET /console` / `GET /projects/<key>` are not
  side-effect free: `StatusViewService.summary()` appends
  `redaction_applied` / `redaction_failure` events through the
  transactional audit sink (`views.py:558`–`572`, `617`–`627`) whenever
  a row redacts, so a hostile page the operator visits can loop those
  routes and grow the event journal. Nothing is readable cross-origin:
  no `Access-Control-*` header is emitted anywhere, `OPTIONS` → 405,
  CSP `frame-ancestors 'none'` and `nosniff` on every response
  including errors, `Cache-Control: no-store`, `Referrer-Policy:
  no-referrer`, no token in any URL, no JSONP, no `fetch` in the static
  JS. The fix is to give the console status view the non-transactional
  observer the projection views already use (the "P3" comment in
  `serve.py:610`–`616`) — a separate issue, not this lane. An
  `Origin`/`Sec-Fetch-Site` check is deliberately NOT the answer: a
  cross-site top-level navigation (a console link in Linear) must keep
  working.
- **MINOR-4, the local CSRF capability never lapses.** `local_session_id`
  is per process and `_local_session_claims` re-stamps `expires_at`
  every request, so one token read off any rendered page is a
  process-lifetime capability for every console POST, shared by every
  local client, and still valid after `POST /logout`. A cookie-session
  token died within 900 s. Accepted as part of the trade in section 8;
  a daemon restart is what ends it.
- **Second critique MINOR-3, attribution moved for a local operator who
  signed in.** Deciding locality before the cookie means a local request
  is attributed to the local session even when it carries a valid
  cookie; signing in locally no longer changes what is journalled. An
  operator who runs `remote-auth-init` and signs in on the local browser
  now has their console actions recorded as `console-local-…`
  (`console.py:1455`, `1463`, `1495`) rather than under the cookie
  session. Nothing is gained by an attacker — locality already grants
  everything the cookie did — and the `local-` prefix still separates
  local from relayed, so this is recorded, not fixed.
- **Second critique MINOR-4, a port-80 console would turn itself off.**
  A browser omits the port only for `:80`, so on a port-80 listener the
  Host is `127.0.0.1` with no port, which the two exact strings
  (`console.py:353`–`356`) refuse — the local console fails closed and
  everyone is sent to `/login`. Pre-existing and unchanged by this lane;
  `DEFAULT_CONSOLE_PORT` is 8787, so nothing today is affected. Recorded
  here for whoever changes the port.
- **Follow-up, not built: scope the ordering assertion to the activation
  section.** `test_runbook_is_complete_ordered_activation_guide`
  (`tests/deploy/test_install_lifecycle.py:1209`–`1238`) asserts the
  FIRST occurrence of each phrase is ordered, over the whole runbook, so
  operator prose above the numbered list may not name a command that
  appears later in it — which is why the prose says "the enable command
  in step 5" instead of `deploy-serve-enable`. Scoping each lookup to
  the activation section (`runbook.index(phrase, runbook.index("## Activate"))`)
  would let the prose name commands directly. A separate issue, not this
  lane.
