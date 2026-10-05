"""M4L Task 1: Linear settings, key plumbing (scrub, deny-read, redaction) and
the Linear models (spec §3.2, §9).

Failure modes pinned here (written before the code, AGENTS.md):
1. a `switchboard.yaml` without `linear`/`linear_config_dir` stops loading,
   or loads with Linear on; the defaults drift from the spec (label
   `switchboard`, 60 s, auto start, own label only, 3 open, 30 comments,
   write-back and state on, "In Progress"/"In Review");
2. an unknown key under `linear:` (a typo such as `labels`) is ignored
   instead of refused; `poll_seconds: 5`, `max_open: 0`, an empty label are
   accepted; a relative `linear_config_dir` is accepted (it would name a
   different directory per cwd);
3. a pre-M4L `repos.yaml` entry with only `linear_team` stops loading, or
   `linear_project: ""` is accepted (it would never match and never say so);
4. the Linear dir is readable by sandboxed commands: missing from
   `sandbox_deny_read()`, or present only as the symlink and not its target
   (`/tmp` -> `/private/tmp`); home confinement then lets a repo path inside
   it be re-allowed;
5. `LINEAR_API_KEY`, any other `LINEAR_*` or `SWITCHBOARD_LINEAR_*` reaches a
   Claude worker (not blanked) or a Codex worker (passed through);
6. a `lin_api_...` or `lin_oauth_...` key appears in an activity summary
   (a curl header, a JSON body, bare in a sentence);
7. the models compare labels case-sensitively (Linear's label filter is
   case-insensitive), or are mutable.
"""

import dataclasses
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.activity import REDACTED, redact
from switchboard.config import Config, LinearSettings, RepoConfig, Settings, load_config
from switchboard.linear import models as lm
from switchboard.runtimes import env as env_module
from switchboard.runtimes.env import codex_env, is_scrubbed, scrubbed_overrides
from switchboard.runtimes.home_confine import check_read_allow


def settings(tmp_path, **kw):
    return Settings(
        db_path=tmp_path / "s.db",
        worktree_root=tmp_path / "w",
        tailscale_login="op@example.com",
        **kw,
    )


def test_linear_is_off_by_default_with_the_spec_defaults(tmp_path):
    s = settings(tmp_path)
    assert s.linear_config_dir is None
    assert s.linear == LinearSettings()
    lin = s.linear
    assert (lin.label, lin.poll_seconds, lin.auto_start, lin.require_own_label) == (
        "switchboard", 60, True, True)  # fmt: skip
    assert (lin.max_open, lin.max_comments, lin.write_back, lin.write_state) == (
        3, 30, True, True)  # fmt: skip
    assert (lin.started_state, lin.review_state) == ("In Progress", "In Review")


def test_yaml_without_linear_loads_and_with_it_parses(tmp_path):
    (tmp_path / "switchboard.yaml").write_text(
        "db_path: /var/lib/sb/sb.db\nworktree_root: /var/lib/sb/w\n"
        "tailscale_login: me@example.com\n"
    )
    (tmp_path / "accounts.yaml").write_text("accounts: []\n")
    (tmp_path / "repos.yaml").write_text(
        "repos:\n  - {alias: app, path: /srv/app, linear_team: ENG}\n"
    )
    cfg = load_config(tmp_path)
    assert cfg.settings.linear_config_dir is None
    assert cfg.settings.linear == LinearSettings()
    assert (cfg.repo("app").linear_team, cfg.repo("app").linear_project) == (
        "ENG", None)  # fmt: skip
    (tmp_path / "switchboard.yaml").write_text(
        "db_path: /var/lib/sb/sb.db\nworktree_root: /var/lib/sb/w\n"
        "tailscale_login: me@example.com\nlinear_config_dir: /srv/sb/linear\n"
        "linear: {label: SB, max_open: 5, write_state: false}\n"
    )
    cfg = load_config(tmp_path)
    assert cfg.settings.linear_config_dir == Path("/srv/sb/linear")
    assert (cfg.settings.linear.label, cfg.settings.linear.max_open) == ("SB", 5)
    assert cfg.settings.linear.write_state is False


@pytest.mark.parametrize(
    "bad",
    [
        {"linear": {"poll_seconds": 5}},
        {"linear": {"poll_seconds": 3601}},
        {"linear": {"max_open": 0}},
        {"linear": {"max_open": 21}},
        {"linear": {"max_comments": 101}},
        {"linear": {"label": ""}},
        {"linear": {"started_state": ""}},
        {"linear": {"labels": "x"}},
        {"linear_config_dir": "relative/dir"},
    ],
)
def test_bad_linear_settings_are_refused(tmp_path, bad):
    with pytest.raises(ValidationError) as err:
        settings(tmp_path, **bad)
    if "labels" in bad.get("linear", {}):
        assert "labels" in str(err.value)  # the typo is named


def test_repo_keeps_old_linear_team_and_adds_project():
    r = RepoConfig(alias="app", path=Path("/r/app"), linear_team="ENG")
    assert (r.linear_team, r.linear_project) == ("ENG", None)
    odd = RepoConfig(alias="app", path=Path("/r/app"), linear_team="not a key!")
    assert odd.linear_team == "not a key!"  # never validated (since M1)
    p = RepoConfig(alias="app", path=Path("/r/app"), linear_project="Billing")
    assert p.linear_project == "Billing"
    with pytest.raises(ValidationError):
        RepoConfig(alias="app", path=Path("/r/app"), linear_project="")


def test_deny_read_covers_the_linear_dir_and_its_target(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    cfg = Config(
        settings=settings(tmp_path, linear_config_dir=link), accounts=[], repos=[]
    )
    deny = cfg.sandbox_deny_read()
    assert link in deny and real.resolve() in deny
    off = Config(settings=settings(tmp_path), accounts=[], repos=[])
    assert off.sandbox_deny_read() == []


def test_home_confinement_refuses_re_allowing_the_linear_dir(tmp_path):
    home = tmp_path / "home"
    lin = home / "sb-linear"
    lin.mkdir(parents=True)
    cfg = Config(
        settings=settings(tmp_path, linear_config_dir=lin), accounts=[], repos=[]
    )
    assert check_read_allow(cfg, lin / "repo", home=home) is not None
    assert check_read_allow(cfg, home, home=home) is not None  # holds it


def test_linear_names_are_scrubbed_from_every_worker_env(tmp_path):
    env = {
        "LINEAR_API_KEY": "k",
        "LINEAR_FOO": "f",
        "SWITCHBOARD_LINEAR_API_KEY": "z",
        "SWITCHBOARD_LINEAR_OTHER": "o",
        "PATH": "/bin",
    }
    assert env_module.LINEAR_ENVS == ("LINEAR_API_KEY", "SWITCHBOARD_LINEAR_API_KEY")
    blank = scrubbed_overrides(env)
    for name in (n for n in env if n != "PATH"):
        assert blank[name] == "" and is_scrubbed(name)
    assert "PATH" not in blank
    # Absent from the environment, the fixed names are still blanked.
    assert set(env_module.LINEAR_ENVS) <= set(scrubbed_overrides({}))
    assert set(codex_env(tmp_path, env)) == {"PATH", "CODEX_HOME"}


def test_linear_keys_are_redacted():
    key = "lin_api_" + "A1b2" * 10
    for text in (
        f"curl -H 'Authorization: {key}' https://api.linear.app/graphql",
        f'{{"Authorization": "{key}"}}',
        f"the key {key} leaked",
        f"x={key}",
    ):
        out = redact(text)
        assert key not in out and "A1b2A1b2" not in out and REDACTED in out
    oauth = "lin_oauth_" + "x" * 30
    assert oauth not in redact(f"token {oauth}") and oauth not in redact(oauth)
    assert redact("lin_api_ is the prefix") == "lin_api_ is the prefix"


def _summary(**kw):
    base = dict(
        id="u1", identifier="ENG-1", title="t", url="https://linear.app/a/issue/ENG-1",
        updated_at="2026-10-04T09:00:00.000Z", state_id="s1", state_name="Todo",
        state_type="unstarted", team_id="tm1", team_key="ENG", project_id=None,
        project_name=None, assignee_id="me",
        labels=(lm.Label("l1", "Switchboard"), lm.Label("l2", "bug")),
    )  # fmt: skip
    return lm.IssueSummary(**{**base, **kw})


def test_models_match_labels_case_insensitively_and_are_frozen():
    s = _summary()
    assert s.has_label("switchboard") and s.has_label("SWITCHBOARD")
    assert s.label_id("switchboard") == "l1" and s.label_id("missing") is None
    assert not _summary(labels=()).has_label("switchboard")
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.title = "x"  # type: ignore[misc]
    assert lm.STATE_RANK["started"] > lm.STATE_RANK["unstarted"]
    assert lm.STATE_RANK["completed"] == lm.STATE_RANK["canceled"] == 4
    assert frozenset({"completed", "canceled"}) == lm.CLOSED_TYPES
    h = lm.HistoryEntry("h1", "2026-10-04T09:00:00Z", "me", ("l1",))
    assert h.actor_name is None
    d = lm.IssueDetail(s, "desc", (), (h,), creator_id=None, history_complete=True)
    assert d.summary.identifier == "ENG-1"
    assert lm.Page((s,), False, None).nodes == (s,)
    assert lm.Budget(None, None).remaining is None
    assert lm.Viewer("me", "Mu", "m@x", "acme", "Acme").org_url_key == "acme"
    assert lm.TeamState("s1", "Todo", "unstarted", 1.0).position == 1.0
    assert lm.Comment("c1", "b", "at", None, "Ana", False).bot is False
