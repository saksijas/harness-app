# INFRA-179 delegation plan: end-to-end remote security acceptance

Lead-owned (Fable, cell 83b52ed1, session 72789518), base 052e8da.
Review unit R6 of docs/infra-183-remote-control-decomposition.md.

## Findings

- Only `tests/deploy/test_serve_console.py` drives the assembled production
  graph (`build_console_dependencies` behind a real uvicorn socket, Keychain
  the only fake), and it covers the eight wired intents plus the retired one.
- Forbidden intents, session expiry, CSRF, rate limits and replay are proven
  only against fake executors/status in `tests/remote/`.
- The daemon has no listener and `plan_serve_enable` only ever names the
  console port; the "never a Serve target" claim is structural, with no
  fixture naming another port explicitly.
- INFRA-235 (uninstall zero residue), INFRA-236 (tailnet activation),
  INFRA-178 (Photon) and INFRA-237 (Watch) are unmerged; their legs of the
  suite and the live sign-off follow their merges.

## Packets

| # | Scope | Files | Depends |
|---|-------|-------|---------|
| P1 | `tests/integration/test_remote_security_acceptance.py`: forbidden and retired intents unreachable through the real HTTP API and console with a denial event and no execution; prepare/confirm/idempotent retry exactly one execution and one domain event; session expiry, CSRF, login lockout and replay over the real graph; serve boundary fixtures naming a foreign port; install plan never serves; forbidden-term sweep of every response body; Photon/Watch legs marked skipped with the blocking issue | tests/integration/test_remote_security_acceptance.py | — |
| P2 | after INFRA-235/236/178/237 merge: uninstall zero-residue leg, tailnet leg, Photon and Watch legs, `docs/infra-179-live-acceptance.md` | tests/integration/..., docs | merges |
