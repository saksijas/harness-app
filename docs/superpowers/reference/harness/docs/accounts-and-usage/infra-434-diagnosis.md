# INFRA-434 diagnosis: credentials as a first-class Harness system

Read-only diagnosis. No production code changes. Every `file:line` is against
main `5b59479d`. `AS` means `src/hermes_orchestrator/account_switch.py`, `CR`
means `credential_renewal.py`, `PR` means `profiles.py`, `SS` means
`seat_store.py`. All other paths are under `src/hermes_orchestrator/`.

Live facts come from a read-only `.backup` copy of the state db (schema 131)
and from file names in the daemon's config root,
`/Users/<operator>/Work/hermes-start-lane-recovery/config`. No credential file,
Keychain item or account was read or probed.

## 0. Verdict

The premise is **partly delivered, and the ticket should be split.**

- The storage half exists and works. That covers canonical and seat stores,
  the write guard, single-owner renewal, access-only seat mirrors,
  seat-private launch dirs and the duplicate-identity notice (INFRA-370,
  388, 406, 413, 416).
- Two items the ticket asks for are already on main:
  - `config/accounts.example.yaml` exists.
  - `audit-stores` `shares_identity_with` no longer compares only canonical
    stores. It groups per kind, fixed by correction 3875c832 (AS:9061-9080).
- The operator saw a missing example file for a different reason. The
  daemon's config root is a checkout on `fix/start-lane-dead-worker-recovery`
  that does not contain 406. The clearing text names
  `config/accounts.example.yaml` relative to that root (PR:743).
- The missing half has three parts:
  - an **agent** identity that a credential can be granted to;
  - an **agent-keyed** launch directory;
  - a **meter** store with rotation on top of it.
- Today a grant target is always a Builder cell's profile *alias*.
  Directories are keyed by that alias, not by agent (PR:478,
  `<seat_root>/<slot alias>`). That is why the Coordinator and both
  Reviewers moved together.
- The ticket's acceptance line "No path in the harness writes a canonical
  credential store" contradicts INFRA-388. Renewal's fenced adopt-back
  (CR:2511-2518) is by design the one runtime write into a canonical store.
  The operator needs to choose the wording (section 3, I2).
- Automatic account rotation (the comment) and the census fold (INFRA-439
  hands the census to whichever issue lands first) are a separate feature.
  They should be a separate issue that depends on slices S1-S3 below.

## 1. Inventory

### 1a. Claude account credentials

Claude Code keeps one Keychain item per config dir. Its name is
`"Claude Code-credentials-" + sha256(str(CLAUDE_CONFIG_DIR))[:8]`
(AS:1711-1715). The path is hashed as given, not resolved. The login
artifact is `<dir>/.claude.json`, which holds `oauthAccount`,
`profileFetchedAt` and `cachedUsageUtilization`.

| Store | Where | Who reads | Who writes | Custody set by |
|---|---|---|---|---|
| Canonical store (stored login) | `~/.claude-accounts/max-{a..g}`, registered in `config/accounts.yaml` (7 entries live, committed only in the daemon's config checkout) | `AccountRegistry.load/load_optional` PR:309/320; `kind_of` PR:371; renewal source read CR:1435; seed source SS:500; identity notice `identity_notice.py:210`; switch destination probe AS:6869 | **Harness:** only `CR._finish_trigger` preserve, then `restore_preserved(source_dir)`, then delete (CR:2511-2518), under the invocation fence plus the drift CAS `_live_source_identity_drift` (CR:2169). **Native client:** any `claude` process run in the dir. That includes the operator `/login`, the `verify-account` identity turn AS:8761, the canonical-destination probe in `begin` AS:6869, and the operator tool `usage-census.py`, which runs `claude -p /usage` every 15 min | 388 (canonical vs seat, `canonical_store_protected`); 406 interim (adopt-back only for the same account's own complete, still-bound login); 433 in flight (forced re-fetch on a scratch copy) |
| Seat store, legacy launch dir | `~/.claude-max-{a..e}` (profiles.yaml) | `_managed_launch_env` `cmux_surfaces.py:2793/2833`; `RegistryProfileDirectory.config_dir` `cmux_surfaces.py:5560` | `_refresh_mirror` AS:4733; `_adopt_store` AS:8038; rollbacks AS:5658/5895. Each passes `_assert_writable_seat_store` (AS:3453-3537), which checks kind and the invocation fence (AS:2841). Also any native `/login` in a live pane | 370 (in-place switch); 388 (guard, `superseded_by_login`) |
| Seat store, private launch dir | `<seat_root>/<slot alias>`, default `~/.claude-seats` (PR:478-563). **Inactive live:** there is no `seats.yaml` in the config root and no `seat_store.seeded` events | launch seeder `cmux_surfaces.py:2970` | `SeatStoreSeed._write_and_journal` SS:855 (access-only mirror) and `_ensure_login_artifact` SS:961/1057. Guarded only by `SeatStoreLayout.is_private` (SS:461, PR:696), **not** by the write guard or the fence. `ProfileBootstrap` PR:2640-2650 writes managed `.claude.json` keys | 406 durable / 413 |
| Preserved vault item | Keychain `Claude Code-credentials-preserved-<account key>` (AS:1718) | `read_preserved` AS:1878 | `preserve` AS:1863 (refuses to overwrite different content); callers `_preserve_seat_credential` AS:7437/7565, guarded in the same transaction | 370/388 |
| Renewal snapshot | `renewal-snapshot-<intent>` vault item and snapshot dir | CR | `_create_snapshot` CR:1517/1520. **No guard** (acknowledged at AS:3503). **Bug:** `_discard_snapshot_dir` CR:1566 calls the async `delete_preserved` (AS:1887) without awaiting it, inside `suppress(Exception)`, so the item is never deleted. The leaked item holds a complete grant. It is latent because renewal has never run live | 388 (corrections e522c4c1, 7d27115f) |
| Identity-refetch scratch | `<state_dir>/account_switch/identity-refetch/identity-refetch-*` | 433 branch only | 433 branch: access-only mirror plus `delete_scratch`, which refuses any other dir | 433 (not merged) |

Configuration and supporting code:

- **accounts.yaml:** when absent, `load_optional` returns an empty registry
  and every directory is a writable seat. The non-gating finding
  `accounts_config_absent` is at PR:710-743 and is journaled at
  `cli.py:5419-5446`. Its last live occurrence was 2026-09-21 20:14, which
  is when the file was written.
- **seats.yaml:** `SeatStoreLayout.load_optional` PR:530; when absent, the
  layout is disabled.
- **Operator surface:**
  - `account-switch begin` takes five required arguments plus the optional
    `--destination-kind` (AS:9228-9241).
  - The other subcommands are `verify-account` AS:9243, `audit-stores`
    AS:9265 and `refresh-mirror` AS:9280.
  - `seat-store reseed` is at `cli.py:2169/5836`.
  - `claude-launch --stored-login` is at `cli.py:2110/14023`.
  - `credential-renewal` is at `cli.py:2142/5787`.
- **Renewal:**
  - It is wired whenever `config/cmux.yaml` exists (`config.py:1192`,
    `cli.py:23530`), and that file exists live. It runs as the last
    `_maintenance` step (`cli.py:4906-4913`, then `5713`, then `5745`, then
    `CR:1359`).
  - The claim is on `credential_grant:<kind>:<alias>:<source dir fp>`
    (CR:3306; `_claim` CR:2582). The invocation fence is table
    `credential_invocation_fences` (migration 0127), written by
    `_fence_invocation` CR:2771/2947.
  - Live: **zero** `credential_renewal.*` events ever. The only seats it
    fans out to are seats bound by a completed switch, and the last
    switch completed 2026-09-20 00:39. Nothing renews seeded private
    seats. The 406 durable plan deleted the "E2 renewal fan-out".
- **Alias bindings (`account_alias:<kind>:<alias>`, AS:2820):** live there
  is exactly one, `account_alias:seat:max-d`, from 2026-09-21 20:15. **No
  canonical alias is bound.** Every `begin --destination-kind canonical`
  therefore refuses `alias_unbound` (AS:4261, AS:3755) until INFRA-433
  lands.

### 1b. Capacity and meters (no credential material, but the grant decision depends on them)

- **`profile_capacity_observations`:**
  - Created by migrations 0050 and 0065. Each row holds `profile_alias`,
    `model`, `state` (`available` or `capped`), `source`, `resets_at`,
    `limit_kind`.
  - It has **no utilization percentage**. It records only transitions to
    `capped` or `available`.
  - It is keyed by the **launch alias, not the account**, so a seat that
    switched accounts inherits the wrong history.
  - Writers: `cells.py:1785/1797/6530/6560`; `response_watchdog.py:1444`;
    `cli.py:14127` (manual `provider-probe`); AS:8503/8545.
  - Its population comes from pane-banner parsing (`seat_capacity.py:559`,
    run each tick from `cli.py:4794`). The newest live row is 2026-09-20
    18:41.
- **A zero-token meter source already exists:** `.claude.json`
  `cachedUsageUtilization`, holding five_hour, seven_day and Fable figures
  with their resets.
  - It is read passively by `ClaudeUsageCacheProvider`
    (`dashboard_sources.py:195-219`, `:1647`, `:1701`).
  - AS:1995-2008 names it as the intended follow-on source.
  - The client that runs in a directory keeps it fresh. So it is fresh for
    every dir in use and stale for idle canonical accounts.
- **Interim census:** `~/.local/share/hermes-orchestrator/operator-tools/usage-census.py`
  under launchd. Its docstring says "Never writes a credential", but it runs
  a native `claude -p /usage` with `CLAUDE_CONFIG_DIR` set to each
  **canonical** dir. See section 3, I1.

### 1c. Other credentials

| Credential | Lives | Read by | Written by Harness | Rules |
|---|---|---|---|---|
| GitHub API token | Keychain `hermes-orchestrator-github`/`default` (`merge_flow.py:158`) | `merge_flow.py:318/2511/2615`, `runtime.py:1828`, sent as Bearer (`github.py:308`) | never | INFRA-333 (Actions reuses it: "there is no second GitHub credential") |
| gh CLI login | gh's own store, or an inherited `GH_TOKEN` | `GhCliMergeTransport` only with `HARNESS_MERGE_TRANSPORT=gh` (`merge_flow.py:1363-1383`), env passed through (`gh_merge_transport.py:249`) | never | INFRA-403; output redacted by `_GH_TOKEN` (`gh_merge_transport.py:87/260`) |
| git push | git credential helper / SSH | `git.py:852/937/1160` | never | none |
| Linear API key | Keychain `hermes-orchestrator-linear`/`default` | `runtime.py:1321/1827`, `cli.py:7157`, raw Authorization header (`linear.py:225/304`) | never | none specific |
| CircleCI token | Keychain `hermes-orchestrator-circleci`/`default` (`merge_flow.py:159`) | `merge_flow.py:2588`, `Circle-Token` header (`circleci.py:241`) | never | `sanitize_text` `circleci.py:760` |
| Remote console token + signing key | Keychain `hermes-orchestrator-remote` | `remote/` | `Keychain.create` (`keychain.py:90`), called from `remote/auth.py:125/153`. **The secret is passed on argv** (`-w`, `keychain.py:103-118`), where a process listing can see it | INFRA-284 (view redaction `remote/views.py:115-127`) |
| Anthropic API key, AWS/Bedrock, Vertex, Azure | environment / `~/.aws` | never read. Scrubbed from every child by `MAX_ROUTE_SCRUBBED_KEYS` (`provider_routes.py:54-92`, applied at `:281`, PR:99/177/357, `claude.py:962`). A seat that still carries one is refused (`seat_capacity.py:1001`) | never; Bedrock opt-in sets only `AWS_PROFILE`/`AWS_REGION` (`provider_routes.py:304-309`) | INFRA-192 |
| OpenAI / Codex | Codex app's own login | `verify_chatgpt_auth` `codex_merger.py:6288` (`refreshToken: False`); `OPENAI_API_KEY` scrubbed (`codex_rpc.py:29`) | never | INFRA-194 |

`GH_TOKEN`, `GITHUB_TOKEN`, `LINEAR_*` and `CIRCLE*` are never scrubbed from
Claude seat environments. They are inherited if the daemon has them.

## 2. What "named credentials granted to agents" changes

The ticket asks for five things. Here is where each stands.

| Ticket asks | Exists today | Missing |
|---|---|---|
| A credential is a named reference to one account, enrolled once, never written | Canonical registry (PR:309), guard (AS:3453), alias binding by server-verified UUID (AS:2820, `verify_alias` AS:8664) | A fresh login cannot be bound. That is INFRA-433 (branch `feature/infra-433` at 84ee78d0, not merged). The naming is still `max-x` for both kinds (PR:66-77). |
| Grant a credential to an agent, one command, no login, no restart | `account-switch begin` mirrors a canonical or seat credential into the seat, and the running client adopts it in about 35 s | **There is no agent entity.** `begin` requires a `project_cells` row, state `active` or `handoff_required` and an active worker binding (AS:2134-2141, AS:396). The Reviewer seat has no `project_cells` row (`reviewer_seats.py:87`). The Coordinator has no cell (`orchestrator_workspace.py:537`, `role_topology.py:246`). No live review-lane cells exist. |
| Per-agent directories under the project | 413's private dir `<seat_root>/<slot alias>` (PR:478) | It is keyed by **alias**, not agent, and it is disabled live (no seats.yaml). The profile pool leases aliases (`ProfilePool.acquire` PR:3185), so two agents on one alias share one dir and one Keychain item. Per-agent granting is impossible while that holds. |
| Visibility of who holds what, with headroom | Dashboard reads `cachedUsageUtilization` (display only). Capacity rows record capped/available only. `audit-stores` reports grant state | No agent-to-credential projection. No meter percentages in durable state. Rows are keyed by launch alias. Idle canonical accounts are observed only by the out-of-daemon census. |
| Sharing allowed | 416 notice is non-gating. `verify-account --share-with` exists for canonical aliases (AS:8898) | Nothing. |

In one sentence, the change is this. Launch directories and switch targets
move from **alias-keyed slots** to **agent-keyed dirs** that hold an
access-only mirror of a granted canonical credential. A grant rewrites only
that mirror, which is a seat write, so the existing guard allows it.
Renewal then fans out to every agent dir holding a mirror of the same grant.

## 3. Security invariants and where each is enforced today

**I1. One refresh holder per grant.**

- **Enforced among Harness renewal owners** by the claim/lease (CR:2582,
  CR:2687, CR:2706) and by `credential_invocation_fences` plus the
  supervisor deadline (CR:2771, `native_supervisor.py:714`).
- **Not enforced against native turns Harness itself starts in a canonical
  dir:**
  - the `verify-account` identity turn (AS:8761, AS:3546), which checks no
    fence;
  - the canonical-destination probe in `begin` (AS:6869);
  - the census's `claude -p /usage`.
- Each of these runs the real client against the canonical store. If the
  access token has expired, the client refreshes it and writes the canonical
  Keychain item, outside the claim.
- The 2026-09-19 V0 evidence says a native refresh kept the refresh grant.
  If that holds, concurrent refreshes are probably benign. It is unproven
  for simultaneous refreshes.
- One observation fits this hazard: canonical `max-a` was found **logged
  out** at 21:06Z on 09-21, after reporting OK at about 20:30. That is
  consistent with it, but not proof.
- Fix direction: every probe that is not renewal runs on an access-only
  scratch copy. INFRA-433 already builds this for the identity re-fetch.
  With no refresh token present, nothing can rotate. A probe that finds an
  expired access token hands off to renewal instead of refreshing.

**I2. Canonical stores are never written except by the fenced renewal adopt-back.**

- **Harness code:** enforced by `_assert_writable_seat_store` at every
  AccountSwitch write (AS:4732, 5657, 5894, 7436, 7564, 8037). The single
  exception is `_finish_trigger` (CR:2511-2518), fenced plus the drift CAS.
- **Not covered by the guard:**
  - the seed writes (SS:855, SS:961), which rely on `is_private`;
  - the snapshot writes (CR:1517/1520).
  
  Both write non-canonical dirs by construction, but no test asserts that
  a canonical path can never reach them.
- **Native client writes** are not enforced at all (see I1).
- **Operator decision:** the ticket says "no path writes a canonical store".
  Recommendation: state it as "no path other than renewal's fenced
  same-account adopt-back". Assert that with a test that enumerates every
  `CredentialStorePort` write call site. The alternative is to stop
  renewing canonical stores and let only live seats' own clients refresh.
  That breaks idle-account durability, which is exactly what 388 was
  filed for.

**I3. No token in logs, events or receipts.**

- Enforced by design, not by a filter:
  - only hashes persist (`_credential_version`, `_grant_version`,
    `_identity_fingerprint`, `_config_dir_fingerprint`, AS:588-717);
  - the receipt allowlist `_receipt` (AS:9294);
  - error messages carry only the error class (AS:1692-1709, 1822-1825);
  - credentials go in over stdin with `security -i` (AS:1811-1843);
  - CI and gh output is redacted by `sanitize_text` and `_GH_TOKEN`.
- **Gaps:**
  - `keychain.py:103-118` puts the remote-console secret on argv;
  - there is no generic redactor at the event-journal boundary, so a new
    event can leak if its author forgets.
- A test that greps every journaled payload for fake-token markers exists
  for renewal (388 slice C). It should become a shared fixture.

**I4. Seats are confined.**

- A seat store holds only an access-only mirror, or a human login that is
  honored and never overwritten:
  - `write_access_only` strips refresh fields (AS:1636/1853);
  - `SeedStatus.LOGIN_PRESENT` never overwrites a complete credential;
  - `seat_store_changed_by_login` / `superseded_by_login`.
- Watchdog switches target only seat launch dirs (`response_watchdog.py:2034`
  never passes `destination_kind`, so the default is `seat`, AS:4210).
- **Gap:** the launch dirs are shared by alias. Confinement is per alias
  slot, not per agent.

**I5. Identity is bound by server-verified UUID and never silently reassigned.**

- Enforced by `account_alias.bound`, `alias_reassigned` and
  `canonical_uuid_already_bound` (AS:3685-3755, 8898).
- It is **effectively unusable live**: there are zero canonical bindings
  (INFRA-433).

## 4. Slices

Each slice is its own candidate. **S0 must land first. S1 and S2 are
independent of each other; S3 needs both. S4 needs S1 and S3.**

**S0. Prerequisites. Not this issue; this issue depends on them.**

- INFRA-433 (binding a fresh login) is on `feature/infra-433` and not
  merged.
- INFRA-430 is merged (f4b115d6).
- The managed Reviewer lane (`start-lane --lane review`, INFRA-396) is
  merged but has no live cells.
- **Operator step:** after 433 lands, run `verify-account --kind canonical`
  per account. That runs a native turn per account, so it needs an
  operator.

**S1. Probe hygiene and guard coverage (security; small; lands first
among 434's slices).**

1. Route every non-renewal native turn against a canonical store through
   433's access-only scratch copy. That covers the `begin` destination
   probe, `verify-account`, and the census replacement in S4. This closes
   I1.
2. Fix the unawaited `delete_preserved` at CR:1566.
3. Add the call-site enumeration test for I2. It covers seed and snapshot
   writes, which must refuse any path the registry classifies as
   canonical.
4. Stop putting the secret on argv at `keychain.py:103-118` (use
   `security -i` stdin, as account_switch already does).

- **Risk to live seats:** none. No launch path changes. The probe change
  affects only switch and verify runs, which are operator-initiated.
- Real-Keychain acceptance, if wanted, needs the 406 S2 go-ahead (a temp
  keychain).

**S2. Agent identity for Reviewer and Coordinator (grant targets).**

1. Give the managed Reviewer seat and the Coordinator a row that account
   switching can resolve: cell, session, generation, seat dir. Reuse
   `project_cells` with `lane_role` (review / coordinator) rather than a
   new table.
2. Adopt pr2's Reviewer first, then AO's after its in-flight review. This
   decision is already made.

- **Risk:** medium. Adopting a hand-launched Reviewer or Coordinator into
  a managed seat relaunches it once. The operator should schedule that.
  No credential write.

**S3. Agent-keyed launch dirs and `credential grant` / `revoke` / `status`.**

1. Change `SeatStoreLayout` from `<seat_root>/<slot alias>` to
   `<project root>/agents/<agent>` (`seats.yaml`).
2. Add `credential grant --agent X --credential Y`. It resolves cell,
   session, generation and dir from S2's row, then calls
   `AccountSwitch.execute` with `destination_kind=canonical`. It is built
   on account-switch, not beside it.
3. Add `credential revoke`: reseed from the agent's default credential.
4. Add `credential status`: agent, credential, and headroom from the
   latest meter rows.
5. Extend renewal fan-out to every agent dir mirroring grant Y (seeded as
   well as switched). Without this, an access-only agent dir dies when the
   copied access token expires, about 8 h.
6. Rename credentials away from `max-x`, for example by the account
   holder's short name, as a display alias over the existing
   `account_alias:canonical:*` aggregate. No re-enrolment.

- **Risk:** high. This is the first time live seats launch from new dirs,
  which means new Keychain items (the name derives from the dir path).
- Migration happens at each agent's next rotation or restart, never
  forced, as 413 does. Seeding is access-only and needs no login.
- Enabling it requires writing `seats.yaml` in the daemon config root
  (operator) and one daemon restart.
- `credential grant` itself writes only agent (seat) dirs. It needs no
  account switch until the operator runs one.

**S4. Meters and automatic account rotation. Recommend a split-off issue;
it absorbs INFRA-439's census half.**

1. Record the three meters (session, week-all, week-Fable, each with
   reset) per **canonical account**, on the daemon tick:
   - from `cachedUsageUtilization` of every dir in use, at zero tokens;
   - from a scratch-copy `/usage` probe for idle accounts, per S1.
2. Store them in `profile_capacity_observations`. The table cannot hold a
   percentage or an account key without a column (see the decision
   below).
3. Rotate an agent's credential over `credential grant` when its model's
   meter crosses a threshold. Never through `rotate-lead`: `cells.py:3160`
   today maps provider limits to an `"account"` **rotation kind** inside
   lead rotation, which is the conflation the comment forbids. Raise one
   notice per rotation.
4. Delete the census plist and script in the same candidate.

- **Risk:** automatic rotation performs account switches on live seats
  unattended. The first enablement needs operator authorization and a
  kill switch.

**Operator decisions:**

- **(a)** The I2 wording, described in section 3.
- **(b)** The capacity table is keyed by launch alias and has no percentage
  column. Either add nullable columns (`account_alias`, `used_percent`) to
  the existing table, or keep percentages in `detail` JSON. The ticket says
  "no new table", and a column is not a table. The recommendation is the
  columns.
- **(c)** Whether S4 is split out. Recommended: yes.

**Needs an operator (logins, account switches, or writes to a real store):**

- the `verify-account` runs after 433;
- writing `seats.yaml` and restarting the daemon for S3;
- the first real `credential grant`, which is an account switch;
- enabling S4 rotation;
- any real-Keychain acceptance test;
- removing the census launchd job.

No slice requires a login into an agent directory.
