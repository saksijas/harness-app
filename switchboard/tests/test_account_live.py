"""Account status is probed live, never a saved state shown as current.

Driven through `cli.main` against a real Core, the real AccountProber and
HealthMonitor; the only fake is the `claude` executable on the config's
`claude_cli` (the external boundary), as in test_account_cli.

Failure modes, written before the code:
1. `account login` whose provider login exits 0 but leaves the dir logged
   out is recorded or shown as "ready" (must read "not logged in" with the
   `fix:` line, exit 1);
2. `account list` shows the saved verdict (a never-probed account as
   "ready", a login revoked outside switchboard as "ready"): it must probe
   now and mark each line `live`;
3. a probe that fails during `list` silently replaces the last good verdict,
   or is shown as live: it must say `last checked <time>`;
4. two aliases whose logins were swapped stay "duplicate" for good (each
   new login is the other's saved baseline), and `--accept-login` has
   nothing to accept or is refused as held by the other alias;
5. the same for a rotation of three aliases;
6. after any of that, a real duplicate (two aliases on the same current
   login) is no longer refused, or accepting it is allowed;
7. an alias removed from accounts.yaml and put back stays switched off
   (usable = 0) although its login is fine; or putting it back re-enables an
   account a run or the health monitor switched off;
8. the login, the probe and the runs look up different Keychain items
   because an inherited CLAUDE_SECURESTORAGE_CONFIG_DIR redirects the CLI's
   credential lookup: every Claude CLI switchboard starts must pin it to
   the account's own config dir;
9. doctor's account lines read the saved state: they must probe live, FAIL
   a logged-out or doubly used login with its fix, and only WARN (with
   `last checked`) when the probe itself fails.
No test reads or prints credential contents (the fake has none).
"""

import json
import sys

import yaml

from switchboard.cli import main
from switchboard.core import account_state as st
from switchboard.core import capacity
from tests.test_account_cli import _exe, calls, db, setup

# The fake CLI keeps its "credential" as a marker file: `auth status` says
# logged in only while `logged_in` exists, and reads the identity from
# .claude.json like the real CLI. `broken` makes `auth status` unreadable.
FAKE_CLAUDE = """#!{py}
import json, os, sys
d = os.environ["CLAUDE_CONFIG_DIR"]
args = sys.argv[1:]
with open(os.path.join(d, "calls.log"), "a") as log:
    env = {{k: os.environ[k] for k in os.environ
           if k in ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR")}}
    log.write(json.dumps({{"args": args, "env": sorted(os.environ),
                          "dirs": env}}) + "\\n")
if args[:2] == ["auth", "login"]:
    uuid = open(os.path.join(d, "next_uuid")).read().strip()
    if uuid:  # empty: the browser step never finished, yet exit 0
        json.dump({{"oauthAccount": {{"accountUuid": uuid}}}},
                  open(os.path.join(d, ".claude.json"), "w"))
        open(os.path.join(d, "logged_in"), "w").close()
elif args[:2] == ["auth", "status"]:
    if os.path.exists(os.path.join(d, "broken")):
        print("proxy said no")
        sys.exit(3)
    on = os.path.exists(os.path.join(d, "logged_in"))
    print(json.dumps({{"loggedIn": on, "subscriptionType": "max"}}))
    sys.exit(0 if on else 1)
elif args[:1] == ["-p"]:  # 084: the real request of check and login
    on = os.path.exists(os.path.join(d, "logged_in"))
    print(json.dumps({{"is_error": not on, "result": "OK" if on else "Not logged in"}}))
    sys.exit(0 if on else 1)
"""


def live_setup(tmp_path, monkeypatch, aliases=("claude-a", "claude-b")):
    cfg = setup(tmp_path)
    _exe(tmp_path / "claude", FAKE_CLAUDE.format(py=sys.executable))
    if len(aliases) > 2:
        accounts = [
            {"alias": a, "provider": "claude", "config_dir": str(tmp_path / a)}
            for a in aliases
        ]
        (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": accounts}))
        for a in aliases:
            (tmp_path / a).mkdir(exist_ok=True)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    return cfg


def login(tmp_path, cfg, alias, uuid):
    (tmp_path / alias / "next_uuid").write_text(uuid)
    return main(["account", "login", alias, "--config", str(cfg)])


def outside_login(tmp_path, alias, uuid):
    """The operator's own `/login` in that dir, without switchboard."""
    d = tmp_path / alias
    (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": uuid}}))
    (d / "logged_in").write_text("")


def check(cfg, *alias, accept=False):
    argv = ["account", "check", *alias, "--config", str(cfg)]
    return main(argv + (["--accept-login"] if accept else []))


def list_rows(cfg, capsys):
    capsys.readouterr()
    assert main(["account", "list", "--json", "--config", str(cfg)]) == 0
    return {r["alias"]: r for r in json.loads(capsys.readouterr().out)}


# 1 -------------------------------------------------------------------------


def test_login_that_ends_logged_out_is_not_logged_in_never_ready(
    tmp_path, monkeypatch, capsys
):
    cfg = live_setup(tmp_path, monkeypatch)
    assert login(tmp_path, cfg, "claude-a", "") == 1
    out = capsys.readouterr().out
    assert "claude-a: needs login (not logged in)" in out
    assert f"fix: switchboard account login claude-a --config {cfg}" in out
    assert "ready" not in out
    s = st.get_state(db(tmp_path), "claude-a")
    assert s.health == "auth" and not s.usable
    rows = list_rows(cfg, capsys)
    assert rows["claude-a"]["status"] == "needs login"
    assert rows["claude-a"]["checked"] == "live"


# 2 -------------------------------------------------------------------------


def test_list_probes_live_and_never_shows_a_saved_ready(tmp_path, monkeypatch, capsys):
    cfg = live_setup(tmp_path, monkeypatch)
    assert login(tmp_path, cfg, "claude-a", "uuid-1") == 0
    rows = list_rows(cfg, capsys)
    assert rows["claude-a"]["status"] == "ready"
    assert rows["claude-a"]["checked"] == "live"
    # claude-b was never logged in: not "ready"
    assert rows["claude-b"]["status"] == "needs login"
    # the login is revoked outside switchboard: list sees it now
    (tmp_path / "claude-a" / "logged_in").unlink()
    rows = list_rows(cfg, capsys)
    assert rows["claude-a"]["status"] == "needs login"
    assert ["auth", "status", "--json"] in [
        c["args"] for c in calls(tmp_path, "claude-a")
    ]
    main(["account", "list", "--config", str(cfg)])
    text = capsys.readouterr().out
    assert "claude-a" in text and "live" in text
    assert f"fix: switchboard account login claude-a --config {cfg}" in text


def test_never_checked_account_is_not_ready(tmp_path):
    from datetime import UTC, datetime

    from switchboard.core.account_status import account_status
    from tests.test_account_status import state

    s = account_status(state(health="unknown"), datetime(2026, 10, 2, tzinfo=UTC))
    assert s.label == "not checked"
    assert s.fix == "switchboard account check claude-a"


# 3 -------------------------------------------------------------------------


def test_failed_probe_in_list_says_last_checked(tmp_path, monkeypatch, capsys):
    cfg = live_setup(tmp_path, monkeypatch)
    assert login(tmp_path, cfg, "claude-a", "uuid-1") == 0
    at = st.get_state(db(tmp_path), "claude-a").health_at
    (tmp_path / "claude-a" / "broken").write_text("")
    rows = list_rows(cfg, capsys)
    assert rows["claude-a"]["checked"] == f"last checked {at}"
    assert rows["claude-a"]["status"] == "probe error"
    main(["account", "list", "--config", str(cfg)])
    assert f"last checked {at}" in capsys.readouterr().out


# 4 -------------------------------------------------------------------------


def test_swapped_logins_clear_the_duplicate_and_can_be_accepted(
    tmp_path, monkeypatch, capsys
):
    cfg = live_setup(tmp_path, monkeypatch)
    assert login(tmp_path, cfg, "claude-a", "uuid-1") == 0
    assert login(tmp_path, cfg, "claude-b", "uuid-2") == 0
    core = db(tmp_path)
    fa = st.get_state(core, "claude-a").fingerprint
    fb = st.get_state(core, "claude-b").fingerprint
    outside_login(tmp_path, "claude-a", "uuid-2")
    outside_login(tmp_path, "claude-b", "uuid-1")
    for _ in range(2):  # every check, in any order: never a stale duplicate
        check(cfg)
        for alias in ("claude-a", "claude-b"):
            assert st.get_state(core, alias).health == "drift", alias
    assert st.get_state(core, "claude-a").drift_fingerprint == fb
    assert st.get_state(core, "claude-b").drift_fingerprint == fa
    rows = list_rows(cfg, capsys)
    assert {r["status"] for r in rows.values()} == {"login changed"}
    assert check(cfg, "claude-a", accept=True) == 0
    assert check(cfg, "claude-b", accept=True) == 0
    a, b = st.get_state(core, "claude-a"), st.get_state(core, "claude-b")
    assert (a.health, a.fingerprint, a.drift_fingerprint) == ("ok", fb, None)
    assert (b.health, b.fingerprint, b.drift_fingerprint) == ("ok", fa, None)
    assert check(cfg) == 0


def test_a_single_alias_check_after_a_swap_clears_both(tmp_path, monkeypatch):
    cfg = live_setup(tmp_path, monkeypatch)
    login(tmp_path, cfg, "claude-a", "uuid-1")
    login(tmp_path, cfg, "claude-b", "uuid-2")
    outside_login(tmp_path, "claude-a", "uuid-2")
    outside_login(tmp_path, "claude-b", "uuid-1")
    check(cfg, "claude-a")  # b not probed yet: a collides with b's baseline
    core = db(tmp_path)
    assert st.get_state(core, "claude-a").health == "duplicate"
    check(cfg, "claude-b")  # b's new login is seen: a's collision is gone
    assert st.get_state(core, "claude-a").health == "drift"
    assert st.get_state(core, "claude-b").health == "drift"


# 5 -------------------------------------------------------------------------


def test_rotated_logins_of_three_aliases_are_login_changes(tmp_path, monkeypatch):
    aliases = ("claude-a", "claude-b", "claude-c")
    cfg = live_setup(tmp_path, monkeypatch, aliases)
    for i, alias in enumerate(aliases):
        assert login(tmp_path, cfg, alias, f"uuid-{i}") == 0
    for i, alias in enumerate(aliases):
        outside_login(tmp_path, alias, f"uuid-{(i + 1) % 3}")
    check(cfg)
    core = db(tmp_path)
    assert {st.get_state(core, a).health for a in aliases} == {"drift"}
    for alias in aliases:
        assert check(cfg, alias, accept=True) == 0, alias
    assert {st.get_state(core, a).health for a in aliases} == {"ok"}


# 6 -------------------------------------------------------------------------


def test_a_real_duplicate_is_still_refused(tmp_path, monkeypatch, capsys):
    cfg = live_setup(tmp_path, monkeypatch)
    login(tmp_path, cfg, "claude-a", "uuid-1")
    login(tmp_path, cfg, "claude-b", "uuid-2")
    outside_login(tmp_path, "claude-b", "uuid-1")  # b now on a's login
    for _ in range(2):
        assert check(cfg) == 1
        core = db(tmp_path)
        assert st.get_state(core, "claude-a").health == "ok"
        assert st.get_state(core, "claude-b").health == "duplicate"
    capsys.readouterr()
    assert check(cfg, "claude-b", accept=True) == 1
    assert "claude-a" in capsys.readouterr().err
    assert st.get_state(db(tmp_path), "claude-b").health == "duplicate"
    assert capacity.pick_account(db(tmp_path), "claude", ["claude-b"]) == "claude-a"


def test_a_swap_onto_a_logged_in_baseline_is_a_duplicate(tmp_path, monkeypatch):
    """A one-way move (b takes a's login while a keeps it) is no swap."""
    cfg = live_setup(tmp_path, monkeypatch)
    login(tmp_path, cfg, "claude-a", "uuid-1")
    assert login(tmp_path, cfg, "claude-b", "uuid-1") == 1
    core = db(tmp_path)
    assert st.get_state(core, "claude-b").health == "duplicate"
    assert check(cfg, "claude-b", accept=True) == 1  # held by claude-a


# 7 -------------------------------------------------------------------------


def test_alias_put_back_in_config_is_usable_again(tmp_path, monkeypatch, capsys):
    cfg = live_setup(tmp_path, monkeypatch)
    login(tmp_path, cfg, "claude-a", "uuid-1")
    login(tmp_path, cfg, "claude-b", "uuid-2")
    full = (cfg / "accounts.yaml").read_text()
    data = yaml.safe_load(full)
    data["accounts"] = [a for a in data["accounts"] if a["alias"] != "claude-b"]
    (cfg / "accounts.yaml").write_text(yaml.safe_dump(data))
    check(cfg)
    assert not st.get_state(db(tmp_path), "claude-b").usable
    (cfg / "accounts.yaml").write_text(full)
    rows = list_rows(cfg, capsys)
    assert rows["claude-b"]["status"] == "ready"
    assert st.get_state(db(tmp_path), "claude-b").usable


def test_putting_an_alias_back_never_undoes_another_switch_off(tmp_path):
    from switchboard.config import AccountConfig
    from switchboard.core.health_monitor import LOGGED_OUT
    from switchboard.core.service import Core
    from switchboard.core.store import connect

    core = Core(connect(tmp_path / "db.sqlite"))
    accts = [
        AccountConfig(alias=a, provider="claude", config_dir=tmp_path / a)
        for a in ("claude-a", "claude-b", "claude-c")
    ]
    capacity.sync_accounts(core, accts)
    capacity.mark_unusable(core, "claude-a")  # a run's auth failure
    st.set_usable(core, "claude-b", False, LOGGED_OUT)  # the health monitor
    capacity.sync_accounts(core, accts[2:])  # a, b, gone; c stays
    capacity.sync_accounts(core, accts)  # back
    assert not st.get_state(core, "claude-a").usable
    assert not st.get_state(core, "claude-b").usable
    assert st.get_state(core, "claude-c").usable
    capacity.sync_accounts(core, accts[:1] + accts[2:])  # b gone (was off)
    capacity.sync_accounts(core, accts)
    assert st.last_unusable_reason(core, "claude-b") == LOGGED_OUT
    assert not st.get_state(core, "claude-b").usable


# 8 -------------------------------------------------------------------------


def test_every_claude_cli_pins_its_keychain_dir(tmp_path, monkeypatch):
    cfg = live_setup(tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    login(tmp_path, cfg, "claude-a", "uuid-1")
    main(["account", "list", "--config", str(cfg)])
    seen = calls(tmp_path, "claude-a")
    assert len(seen) >= 3
    for call in seen:
        assert call["dirs"]["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == str(
            tmp_path / "claude-a"
        )


def test_runs_pin_the_keychain_dir_too(tmp_path, monkeypatch):
    from switchboard.runtimes.sandbox import isolation_options

    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", "/somewhere/else")
    env = isolation_options(tmp_path / "claude-a", None)["env"]
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude-a")
    assert env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == str(tmp_path / "claude-a")


# 9 -------------------------------------------------------------------------


def _doctor_lines(cfg, capsys):
    from switchboard import doctor

    capsys.readouterr()
    main(["doctor", "--config", str(cfg)])
    out = capsys.readouterr().out
    return [line for line in out.splitlines() if "account claude-" in line], doctor


def test_doctor_account_lines_are_live(tmp_path, monkeypatch, capsys):
    from switchboard import doctor

    monkeypatch.setattr(doctor, "run_checks", lambda *a, **k: [])
    cfg = live_setup(tmp_path, monkeypatch)
    login(tmp_path, cfg, "claude-a", "uuid-1")
    lines, _ = _doctor_lines(cfg, capsys)
    a = next(x for x in lines if "account claude-a" in x)
    b = next(x for x in lines if "account claude-b" in x)
    assert a.startswith("PASS") and "live" in a
    assert b.startswith("FAIL") and "not logged in" in b
    assert f"fix: switchboard account login claude-b --config {cfg}" in b
    # a live duplicate: two aliases on one current login
    outside_login(tmp_path, "claude-b", "uuid-1")
    lines, _ = _doctor_lines(cfg, capsys)
    b = next(x for x in lines if "account claude-b" in x)
    assert b.startswith("FAIL") and "same login as claude-a" in b
    # a swap is no duplicate
    outside_login(tmp_path, "claude-a", "uuid-2")
    lines, _ = _doctor_lines(cfg, capsys)
    assert all("same login" not in x for x in lines)
    # a probe that fails is a warning with the last good check
    (tmp_path / "claude-a" / "broken").write_text("")
    at = st.get_state(db(tmp_path), "claude-a").health_at
    lines, _ = _doctor_lines(cfg, capsys)
    a = next(x for x in lines if "account claude-a" in x)
    assert a.startswith("WARN") and f"last checked {at}" in a
