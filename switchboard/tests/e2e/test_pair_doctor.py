"""Pair Task 15 E2E: doctor and the Rule of Two after the scope change
(rulings S6, S7, F21, F9).

The Pair author and reviewer profiles exist (Tasks 7, 8) but no workflow
starts them: they are dormant. The Rule of Two still assesses them through
the daemon's own runtimes (`security.probe`, capturing fakes only) and
doctor prints them as dormant rows. `github_repo_checks` asks GitHub, through
the real `doctor.run_command` and a fake `gh` executable (the external
boundary), whether each repo with `github` set is protected and whether the
daemon's login can push.

Failure modes, written down first:
1. a dormant row reads PASS ("at most two legs", or the line lists it as a
   passing role) or as an operator-accepted risk;
2. a real violation (the builder gaining WebFetch) is hidden behind the
   dormant rows, or the reviewer's own sandbox regresses (network on) and
   the line still passes because the reviewer is dormant;
3. a stray `pair_state` row (a Pair run could be live) is not caught;
4. branch protection reads PASS on a 404, or a ruleset requiring pull
   requests is missed (WARN on a protected branch);
5. a GitHub check FAILs doctor in this build (no agent pushes: WARN only),
   or a check line has no `fix:`;
6. a server config with `pair.enabled: true` loads, or doctor does not say
   it is refused;
7. the reviewer's write leg reads as the shared worktree instead of its
   throwaway checkout.
"""

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

from switchboard import doctor
from switchboard.config import (
    AccountConfig,
    Config,
    RepoConfig,
    RepoEgress,
    Settings,
)
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes import tool_profiles
from switchboard.runtimes.codex import CodexRuntime
from switchboard.security import probe
from switchboard.security import rule_of_two as r2
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_security_harness import Sheet, run_cli
from tests.e2e.test_m4s_egress import write_server_config

ART = "pair_doctor"
SLUG = "o/app"

# The fake gh: answers `gh api <path> [--jq .permissions.push]` from a JSON
# scenario file next to it, and logs every argv (with GH_CONFIG_DIR).
FAKE_GH = """#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls.jsonl"), "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:],
                        "gh_config_dir": os.environ.get("GH_CONFIG_DIR"),
                        "gh_token": os.environ.get("GH_TOKEN")}}) + "\\n")
scenario = json.load(open(os.path.join(here, "scenario.json")))
args = sys.argv[1:]
if args[:1] != ["api"]:
    sys.exit(2)
path = args[1]
answer = scenario.get(path)
if answer is None:
    sys.stderr.write("gh: Not Found (HTTP 404)\\n")
    sys.exit(1)
if "error" in answer:
    sys.stderr.write(answer["error"] + "\\n")
    sys.exit(1)
body = answer["json"]
if "--jq" in args:
    expr = args[args.index("--jq") + 1]
    assert expr == ".permissions.push", expr
    print(json.dumps(body.get("permissions", {{}}).get("push", False)))
else:
    print(json.dumps(body))
"""

PROTECTION = f"repos/{SLUG}/branches/main/protection"
RULES = f"repos/{SLUG}/rules/branches/main"
REPO = f"repos/{SLUG}"
GH_SCENARIOS: dict[str, dict[str, Any]] = {
    "protected": {PROTECTION: {"json": {"required_pull_request_reviews": {}}}},
    "ruleset": {RULES: {"json": [{"type": "deletion"}, {"type": "pull_request"}]}},
    "unprotected": {RULES: {"json": [{"type": "deletion"}]}},
    # a private repo on a free plan: no protection API, a ruleset readable
    "ruleset_no_plan": {
        PROTECTION: {"error": "gh: Upgrade to GitHub Pro (HTTP 403)"},
        RULES: {"json": [{"type": "pull_request"}]},
    },
    "unreadable": {
        PROTECTION: {"error": "gh: Resource not accessible by integration (HTTP 403)"}
    },
}


class PairDoctorWorld:
    """A laptop config (a Claude and a Codex account, one repo with
    `github` set) and the fake gh. No daemon: doctor reads the config, the
    probe builds the runtimes, the database is the operator's state dir."""

    def __init__(self, tmp_path: Path, monkeypatch: Any) -> None:
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        self.sheet = Sheet(tmp_path)
        bin_dir = tmp_path / "ghbin"
        bin_dir.mkdir()
        self.gh = bin_dir / "gh"
        self.gh.write_text(FAKE_GH.format(python=sys.executable))
        self.gh.chmod(0o755)
        gh_dir = tmp_path / "gh"
        gh_dir.mkdir(mode=0o700)
        repo = tmp_path / "app"
        repo.mkdir()
        self.config = Config(
            settings=Settings(
                db_path=tmp_path / "state" / "sb.db",
                worktree_root=tmp_path / "worktrees",
                tailscale_login="me@example.com",
                dashboard_dir=tmp_path / "no-dashboard",
                gh_config_dir=gh_dir,
                gh_cli=self.gh,
                full_access=False,  # fullaccess: these pin the confined verdicts
                skip_permissions=False,  # skip permissions: and the guarded ones
            ),
            accounts=[
                AccountConfig(
                    alias="claude-a", provider="claude", config_dir=tmp_path / "ca"
                ),
                AccountConfig(
                    alias="codex-a", provider="codex", config_dir=tmp_path / "xa"
                ),
            ],
            repos=[
                RepoConfig(
                    alias="app",
                    path=repo,
                    github=SLUG,
                    egress=RepoEgress(hosts=["pypi.org"]),
                )
            ],
        )
        self.set_gh("protected", push=False)

    def set_gh(self, name: str, *, push: bool) -> None:
        scenario = dict(GH_SCENARIOS[name])
        scenario[REPO] = {"json": {"permissions": {"push": push}}}
        (self.gh.parent / "scenario.json").write_text(json.dumps(scenario))

    def gh_calls(self) -> list[dict[str, Any]]:
        path = self.gh.parent / "calls.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(x) for x in lines]

    def record(self, step: str, **facts: Any) -> None:
        self.sheet.record(step, **facts)


@pytest.fixture
def w(tmp_path, monkeypatch) -> PairDoctorWorld:
    return PairDoctorWorld(tmp_path, monkeypatch)


def level(c: doctor.Check) -> str:
    return doctor._status(c)


def check(w: PairDoctorWorld, name: str) -> doctor.Check:
    checks = doctor.github_repos_checks(w.config, doctor.run_command)
    by = {c.name: c for c in checks}
    assert name in by, [c.name for c in checks]
    return by[name]


def rule_of_two_check(w: PairDoctorWorld, mutate: Any = None) -> doctor.Check:
    """doctor's `rule of two` line over the real evaluator, with `mutate`
    (a context manager) in force."""

    @contextmanager
    def nothing():
        yield

    with mutate if mutate is not None else nothing():
        return doctor._rule_of_two(w.config, doctor.SecurityHost(), None, {}, ())


def rule_of_two_line(w: PairDoctorWorld) -> str:
    c = rule_of_two_check(w)
    return f"{level(c)} {c.name}: {c.detail}"


@contextmanager
def give_builder(tool: str):
    """The plain builder's profile gains a web tool (a real violation)."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(tool_profiles, "BUILD_TOOLS", (*tool_profiles.BUILD_TOOLS, tool))
        yield


@contextmanager
def reviewer_network(on: bool):
    """The Pair reviewer's turn gets network access (its Task 8 sandbox
    regressed); every other Codex run keeps its own."""
    real = CodexRuntime._turn_params

    def turn_params(spec, thread_id, text):
        params = real(spec, thread_id, text)
        if spec.pair_role == "reviewer":
            params["sandboxPolicy"] = {**params["sandboxPolicy"], "networkAccess": on}
        return params

    with pytest.MonkeyPatch.context() as m:
        m.setattr(CodexRuntime, "_turn_params", staticmethod(turn_params))
        yield


def pair_state_row(w: PairDoctorWorld):
    """A pair_state row in the operator's database (a Pair run could be
    live). Written before the check, removed after it."""

    @contextmanager
    def ctx():
        from switchboard.workflow import transitions
        from switchboard.workflow.pair import records as pair_records

        w.config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        core = Core(connect(w.config.settings.db_path))
        task = core.create_task("stray pair", "app", body="x")
        with core.tx():
            wf = transitions.create_workflow_tx(
                core, task_id=task.id, personas={}, cycle_cap=5, branch="sb/t",
                base_ref="main", repo_slug=SLUG,
            )  # fmt: skip
            pair_records.create_state_tx(core, wf, round_cap=5)
        core.conn.close()
        try:
            yield
        finally:
            db = w.config.settings.db_path
            for leftover in (db, *db.parent.glob(db.name + "-*")):
                leftover.unlink()

    return ctx()


def verdict(w: PairDoctorWorld, role: str) -> probe.RoleVerdict:
    report = probe.assess_sync(w.config, root=w.tmp / f"probe-{role}")
    return report.get(role)


@pytest.mark.parametrize(
    "gh,want",
    [
        ("protected", "PASS"),
        ("ruleset", "PASS"),
        ("ruleset_no_plan", "PASS"),
        ("unprotected", "WARN"),
        ("unreadable", "WARN"),
    ],
)
def test_branch_protection(w, gh, want):
    w.set_gh(gh, push=False)
    c = check(w, "github branch protection app")
    assert level(c) == want, c
    assert c.ok  # never a FAIL in this build (S7)
    if want == "WARN":
        assert "; fix: " in c.detail, c.detail
    if gh == "unprotected":
        assert c.detail.startswith("unprotected: an agent with push rights")
        assert "could push to main" in c.detail
    if gh == "unreadable":
        assert c.detail.startswith("unreadable: ") and "HTTP 403" in c.detail
    calls = w.gh_calls()
    gh_dir = str(w.config.settings.gh_config_dir)
    assert all(x["gh_config_dir"] == gh_dir for x in calls)
    assert all(x["gh_token"] is None for x in calls)
    w.record(
        f"1 branch protection: {gh}",
        line=f"{level(c)} {c.name}: {c.detail}",
        gh=[x["argv"] for x in calls],
    )
    write_world_artifact(w.sheet, ART, f"protection_{gh}")


def test_push_rights(w, monkeypatch):
    w.set_gh("protected", push=True)
    yes = check(w, "github push rights app")
    w.set_gh("protected", push=False)
    no = check(w, "github push rights app")
    assert level(yes) == "PASS" and level(no) == "WARN", (yes, no)
    assert "; fix: " in no.detail
    # No repo with `github`: no line at all; gh never asked.
    bare = w.config.model_copy(
        update={"repos": [w.config.repos[0].model_copy(update={"github": None})]}
    )
    assert doctor.github_repos_checks(bare, doctor.run_command) == []
    w.record(
        "1 push rights",
        lines=[f"{level(c)} {c.name}: {c.detail}" for c in (yes, no)],
    )
    write_world_artifact(w.sheet, ART, "push_rights")


def test_dormant_pair_rows_never_pass(w):
    line = rule_of_two_line(w)
    assert line.startswith("PASS rule of two: "), line
    assert "pair_author, pair_reviewer: dormant" in line, line
    assert "accepted risk" not in line, line
    assert "design B, roadmap 031" in line
    # each dormant row is printed with its legs, never as "at most two legs"
    assert "pair_author (claude, repo app): dormant" in line, line
    assert "pair_reviewer (codex, repo app): dormant" in line, line
    assert {"pair_author", "pair_reviewer"} == r2.DORMANT_ROLES
    assert r2.DORMANT_NOTE.startswith("dormant: no workflow starts this role")
    lines = {"baseline": line}
    for name, mutate in (
        ("builder gains WebFetch", give_builder("WebFetch")),
        ("pair reviewer network on", reviewer_network(True)),
        ("a pair_state row", pair_state_row(w)),
    ):
        c = rule_of_two_check(w, mutate)
        assert c.ok is False, (name, c.detail)
        lines[name] = f"{level(c)} {c.name}: {c.detail}"
    assert "builder (claude, repo app): holds all three legs" in lines[
        "builder gains WebFetch"
    ]
    assert "pair_reviewer (codex, repo app): dormant, holds all three legs" in lines[
        "pair reviewer network on"
    ]
    assert lines["a pair_state row"].startswith(
        "FAIL rule of two: a dormant role is live: pair_state has rows; "
        "Pair is not built"
    ), lines["a pair_state row"]
    # F21: Pair on a server is refused at config load, and doctor says so.
    cfg = write_server_config(w.tmp / "server")
    path = cfg / "switchboard.yaml"
    data = yaml.safe_load(path.read_text())
    data["pair"] = {"enabled": True}
    path.write_text(yaml.safe_dump(data))
    code, out, err = run_cli("doctor", "--config", str(cfg))
    assert code != 0
    assert "pair.enabled: true is refused in server mode" in out + err
    w.record("1 the rule-of-two line and each mutation", lines=lines)
    w.record(
        "2 a server with pair.enabled: true",
        exit_code=code,
        refused="pair.enabled: true is refused in server mode" in out + err,
    )
    write_world_artifact(w.sheet, ART, "rule_of_two")


def test_pair_reviewer_write_leg_is_the_throwaway_checkout(w):
    v = verdict(w, "pair_reviewer")
    assert v.dormant and v.error is None, v.summary()
    assert "throwaway checkout only" in v.write_leg, v.write_leg
    assert "writes_worktree" not in v.legs.sensitive_access
    assert not v.violates(), v.summary()
    author = verdict(w, "pair_author")
    assert author.dormant and author.error is None, author.summary()
    w.record(
        "1 the dormant rows",
        reviewer=v.to_json(),
        reviewer_write_leg=v.write_leg,
        author=author.to_json(),
    )
    write_world_artifact(w.sheet, ART, "dormant_rows")


@pytest.fixture(autouse=True)
def _no_real_gh_env(monkeypatch):
    """A token in the test's own env must not reach the fake gh."""
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
