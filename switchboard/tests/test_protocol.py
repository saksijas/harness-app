"""054 Task 4: versioned operating rules (core/protocol.py; spec 054 §3).

Failure modes, written before the code (AGENTS.md):
1. the committed manifest is invalid, or names a file that does not exist;
2. a PR that is not crew's proposal is labelled or commented on;
3. one PR head is judged (or commented on) twice, or a new head is not
   judged again;
4. a proposal that touches no rule file runs an eval;
5. no account available fails the job instead of recording "eval pending:
   no account", or a pending result is never retried;
6. Switchboard merges, approves or closes the PR (any gh call but list,
   label and comment).
054 v1.2:
7. a proposal is matched by its branch instead of crew's `crew:proposal`
   label (an unlabelled `crew/proposal-…` branch is judged, or a labelled
   PR on another branch is not).
"""

import json
import sys
from pathlib import Path

import pytest

from switchboard.core import protocol
from switchboard.core.github import CmdResult, GitHubAuth

ROOT = Path(__file__).resolve().parents[2]
SLUG = "octo/app"
SHA = "a" * 40


class FakeGh:
    def __init__(self, prs):
        self.prs = prs
        self.calls: list[list[str]] = []

    def bodies(self, number=None):
        out = []
        for c in self.calls:
            if c[1:3] == ["pr", "comment"] and (number is None or c[3] == str(number)):
                out.append(next(a for a in c if a.startswith("--body="))[7:])
        return out

    def verbs(self):
        return [tuple(c[1:3]) for c in self.calls]

    async def __call__(self, argv, env, timeout):
        self.calls.append(list(argv))
        verb = tuple(argv[1:3])
        if verb == ("pr", "list"):  # gh's --label filter
            want = [a.split("=", 1)[1] for a in argv if a.startswith("--label=")]
            prs = [
                p for p in self.prs
                if all(w in [x["name"] for x in p.get("labels", [])] for w in want)
            ]  # fmt: skip
            return CmdResult(0, json.dumps(prs), "")
        if verb in {("label", "create"), ("pr", "edit"), ("pr", "comment")}:
            return CmdResult(0, "", "")
        return CmdResult(1, "", f"unexpected gh call {argv}")


class FakeEvals:
    def __init__(self, outcome):
        self.outcome = outcome
        self.runs = []

    async def run(self, *, eval_set, repo, head_sha):
        self.runs.append((eval_set, repo.alias, head_sha))
        return self.outcome


def pr(number, head="crew/proposal-2026-11-03-switchboard-weekly", files=(), sha=SHA,
       labels=("crew:proposal",)):  # fmt: skip
    return {"number": number, "url": f"https://github.com/{SLUG}/pull/{number}",
            "headRefName": head, "headRefOid": sha,
            "labels": [{"name": n} for n in labels],
            "files": [{"path": f} for f in files]}  # fmt: skip


@pytest.fixture
def repo_cfg(config):
    repo = config.repos[0]
    repo.github = SLUG
    (repo.path / "docs/protocol").mkdir(parents=True, exist_ok=True)
    (repo.path / protocol.MANIFEST).write_text((ROOT / protocol.MANIFEST).read_text())
    return config


def auth(tmp_path):
    return GitHubAuth("/usr/bin/gh", tmp_path)


async def review(core, config, gh, evals, tmp_path):
    return await protocol.review_proposals(
        core, config, auth=auth(tmp_path), runner=gh, evals=evals
    )


def test_the_committed_manifest_is_valid_and_real():
    m = protocol.load(ROOT / protocol.MANIFEST)
    assert m.version >= 2  # 015: version 2
    assert len(m.rules) == 6  # 015: agents, composition rules, tools
    for r in m.rules:
        assert (ROOT / r.path).is_file(), r.path
        assert r.eval_set


@pytest.mark.parametrize(
    "text, why",
    [("version: 0\nrules: []\n", "version"),
     ("version: 1\nrules:\n - {path: /etc/x, kind: k, eval_set: d}\n", "relative"),
     ("version: 1\nrules:\n - {path: ../x, kind: k, eval_set: d}\n", "relative"),
     ("version: 1\nrules:\n - {path: a, kind: k, eval_set: d}\n"
      " - {path: a, kind: k, eval_set: d}\n", "twice"),
     ("version: 1\nrules:\n - {path: a, kind: k}\n", "eval_set"),
     ("- not a mapping\n", "mapping")],
)  # fmt: skip
def test_a_bad_manifest_is_refused(tmp_path, text, why):
    p = tmp_path / "protocol.yaml"
    p.write_text(text)
    with pytest.raises(protocol.ManifestError, match=why):
        protocol.load(p)


def test_match_names_the_rule_files():
    m = protocol.load(ROOT / protocol.MANIFEST)
    got = m.match(["docs/review-checklist.md", "README.md"])
    assert [r.path for r in got] == ["docs/review-checklist.md"]


async def test_a_proposal_with_rule_files_gets_the_eval_comment(
    core, repo_cfg, tmp_path
):
    gh = FakeGh([pr(7, files=["docs/review-checklist.md",
                              "switchboard/src/switchboard/personas_seed.yaml"]),
                 pr(8, head="sb/t_1", labels=())])  # fmt: skip
    evals = FakeEvals(protocol.EvalOutcome("passed", "passed 4/4 (run r1)"))
    assert await review(core, repo_cfg, gh, evals, tmp_path) == []
    assert evals.runs == [("delivery", repo_cfg.repos[0].alias, SHA)]  # one set, once
    assert ("label", "create") in gh.verbs()
    edits = [c for c in gh.calls if c[1:3] == ["pr", "edit"]]
    assert len(edits) == 1 and edits[0][3] == "7" and "--add-label=protocol" in edits[0]
    (body,) = gh.bodies(7)
    # direct mode, a deliberate change: version 3
    assert "protocol v3" in body and "passed 4/4 (run r1)" in body
    assert "`docs/review-checklist.md`" in body and "never merges" in body
    assert gh.bodies(8) == []  # not crew's proposal
    assert {v for v in gh.verbs()} <= {("pr", "list"), ("label", "create"),
                                      ("pr", "edit"), ("pr", "comment")}  # fmt: skip
    row = core.conn.execute("SELECT * FROM protocol_reviews").fetchone()
    assert (row["number"], row["state"], row["commented"]) == (7, "done", "done")
    # judged once: a second pass changes nothing
    await review(core, repo_cfg, gh, evals, tmp_path)
    assert len(evals.runs) == 1 and len(gh.bodies(7)) == 1
    # a new head is judged again
    gh.prs = [pr(7, files=["docs/review-checklist.md"], sha="b" * 40)]
    await review(core, repo_cfg, gh, evals, tmp_path)
    assert len(evals.runs) == 2 and len(gh.bodies(7)) == 2


async def test_proposals_are_matched_by_crews_label(core, repo_cfg, tmp_path):
    gh = FakeGh([
        pr(5, head="crew/proposal-2026-11-03-weekly", labels=(),
           files=["docs/review-checklist.md"]),
        pr(6, head="renamed-by-hand", files=["docs/review-checklist.md"]),
        pr(4, head="feature", labels=("protocol",), files=["docs/review-checklist.md"]),
    ])  # fmt: skip
    evals = FakeEvals(protocol.EvalOutcome("passed", "passed 4/4 (run r1)"))
    assert await review(core, repo_cfg, gh, evals, tmp_path) == []
    (listing,) = [c for c in gh.calls if c[1:3] == ["pr", "list"]]
    assert "--label=crew:proposal" in listing
    assert gh.bodies(5) == [] and gh.bodies(4) == []
    assert "passed 4/4" in gh.bodies(6)[0]
    assert protocol.is_proposal(pr(1)) and not protocol.is_proposal(pr(1, labels=()))


def test_rules_repo_is_the_first_with_a_manifest(config, repo_cfg):
    assert protocol.rules_repo(repo_cfg) == (SLUG, protocol.MANIFEST)
    repo_cfg.repos[0].github = None
    assert protocol.rules_repo(repo_cfg) is None


async def test_no_rule_file_no_eval(core, repo_cfg, tmp_path):
    gh = FakeGh([pr(9, files=["docs/proposals/2026-11-03-weekly.md"])])
    evals = FakeEvals(protocol.EvalOutcome("passed", "x"))
    await review(core, repo_cfg, gh, evals, tmp_path)
    assert evals.runs == []
    (body,) = gh.bodies(9)
    assert "touches no protocol file" in body
    assert (
        core.conn.execute("SELECT state FROM protocol_reviews").fetchone()[0]
        == "no_rule"
    )


async def test_pending_is_commented_once_and_retried(core, repo_cfg, tmp_path):
    gh = FakeGh([pr(7, files=["docs/review-checklist.md"])])
    evals = FakeEvals(protocol.EvalOutcome("pending", "eval pending: no account"))
    assert await review(core, repo_cfg, gh, evals, tmp_path) == []
    await review(core, repo_cfg, gh, evals, tmp_path)
    assert len(evals.runs) == 2  # tried again
    assert len(gh.bodies(7)) == 1 and "eval pending: no account" in gh.bodies(7)[0]
    evals.outcome = protocol.EvalOutcome("failed", "failed 2/4 (run r2)")
    await review(core, repo_cfg, gh, evals, tmp_path)
    assert len(gh.bodies(7)) == 2 and "failed 2/4" in gh.bodies(7)[1]
    await review(core, repo_cfg, gh, evals, tmp_path)
    assert len(evals.runs) == 3


async def test_a_raising_runner_is_an_error_not_a_crash(core, repo_cfg, tmp_path):
    class Boom:
        async def run(self, **kw):
            raise RuntimeError("disk full")

    gh = FakeGh([pr(7, files=["docs/review-checklist.md"])])
    assert await review(core, repo_cfg, gh, Boom(), tmp_path) == []
    assert "disk full" in gh.bodies(7)[0]
    assert (
        core.conn.execute("SELECT state FROM protocol_reviews").fetchone()[0] == "error"
    )


async def test_gh_failure_is_a_problem_not_a_crash(core, repo_cfg, tmp_path):
    class Down(FakeGh):
        async def __call__(self, argv, env, timeout):
            return CmdResult(1, "", "boom")

    got = await review(core, repo_cfg, Down([]), FakeEvals(None), tmp_path)
    assert got and SLUG in got[0]


async def test_a_repo_without_a_manifest_is_said_so(core, config, tmp_path):
    config.repos[0].github = SLUG
    gh = FakeGh([pr(7, files=["docs/review-checklist.md"])])
    evals = FakeEvals(protocol.EvalOutcome("passed", "x"))
    await review(core, config, gh, evals, tmp_path)
    assert evals.runs == []
    assert "no protocol manifest" in gh.bodies(7)[0]


# --- the daemon's eval runner ---------------------------------------------


async def test_cli_runner_without_an_account_is_pending(config, tmp_path):
    config.accounts = [a for a in config.accounts if a.provider != "claude"]
    got = await protocol.CliEvalRunner(config).run(
        eval_set="delivery", repo=config.repos[0], head_sha=SHA
    )
    assert (got.state, got.summary) == ("pending", "eval pending: no account")


async def test_cli_runner_off_and_without_a_set(config):
    config.settings.crew.protocol_eval = False
    r = protocol.CliEvalRunner(config)
    got = await r.run(eval_set="delivery", repo=config.repos[0], head_sha=SHA)
    assert got.state == "pending" and "evals off" in got.summary
    config.settings.crew.protocol_eval = True
    got = await r.run(eval_set="delivery", repo=config.repos[0], head_sha=SHA)
    assert got.state == "pending" and "no eval set 'delivery'" in got.summary


async def test_cli_runner_reads_the_eval_result(config, tmp_path):
    config.settings.crew.protocol_eval_sets = {"delivery": tmp_path / "set"}
    seen = []

    async def fake_run(argv, env, cwd, timeout):
        seen.append((argv, env, cwd))
        if "eval" in argv:
            return (
                0,
                "finished r_9: 3/4 counted attempts passed, 0 not run, spent $1.20\n",
            )
        return 0, ""

    r = protocol.CliEvalRunner(config, run=fake_run, config_dir=tmp_path)
    got = await r.run(eval_set="delivery", repo=config.repos[0], head_sha=SHA)
    assert (got.state, got.summary) == (
        "failed",
        "failed: 3/4 counted attempts passed (run r_9)",
    )
    ev = next(s for s in seen if "eval" in s[0])
    assert ev[0][0] == sys.executable and "--yes" in ev[0] and "--max-usd" in ev[0]
    assert ev[1]["PYTHONPATH"].endswith("/switchboard/src")
    assert any(s[0][:2] == ["git", "-C"] and "worktree" in s[0] and "remove" in s[0]
               for s in seen)  # fmt: skip
