"""Plan ready and Open docs PR: a manual plan-mode task's plan reaches the
operator and becomes a draft docs PR that Core (never the agent) opens.

The operator's report: a plan-mode Planner wrote its design to
`.switchboard/plan.md` and went idle, and nothing said so (Home read
"Planner finished its turn", the task page "No changes yet"), and there was
no way from the plan to a PR.

Ways it could fail (each is asserted below):
1. a plan-mode run is not told where its design goes, or that a skill's
   "write the spec to docs and commit" means plan.md (a code run is told too);
2. the idle run with a plan still reads "Planner finished its turn" (or its
   item opens the run, not the task); a run with no plan reads "Plan ready";
3. Telegram is never told, is told on every re-idle of the same plan, or is
   not told again when the plan changes;
4. the live plan API serves no text, serves it as anything but a JSON
   string, or answers 200 for no plan, a symlinked plan or an unknown task;
5. Open docs PR: the agent's worktree is committed or changed, the file is at
   another path or holds other bytes, the branch is not `sb/<task>-plan` off
   the default branch, the PR is not a draft, its body carries a link, or
   the task does not record the PR;
6. a second click with a changed plan opens a second PR, force-pushes, or
   loses the first commit; a click with an unchanged plan pushes anything;
7. a plan carrying a secret is pushed or opened (the scan runs after the
   push, or not at all), or is refused without a plain message;
8. a symlinked `plan.md` (to a secret) is shown, notified or published;
9. no plan, or a repo with no `github:`, is a crash (500) instead of a plain
   refusal, or reaches GitHub;
10. `plan_docs_dir` accepts `..` or an absolute path; the default ignores the
    repo's docs/superpowers/specs.

The artifact is tests/e2e/artifacts/plan_docs_pr.e2e.json."""

import json
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from switchboard.config import RepoConfig
from switchboard.core.agent_setup import PLAN_DOCS
from switchboard.security.published import canaries
from tests.e2e.m4_harness import World, commit_files, git

PLAN_V1 = "# Export to CSV\n\nStep 1: add the route.\n<script>alert(1)</script>\n"
PLAN_V2 = PLAN_V1 + "\nStep 2: stream the rows.\n"


def plan_task(w: World, title: str, repo: str = "app") -> tuple[str, str, Path]:
    """A started plan-mode task: its id, its run's id and its worktree."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": repo, "mode": "plan", "start": True},
    )
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    detail = w.wait(
        lambda: (d := w.api("GET", f"/api/tasks/{tid}").json())["runs"] and d,
        f"the run of {title}",
    )
    run = detail["runs"][0]
    return tid, run["id"], Path(run["worktree"])


def write_plan(worktree: Path, text: str) -> None:
    (worktree / ".switchboard").mkdir(exist_ok=True)
    (worktree / ".switchboard" / "plan.md").write_text(text)


def idle(w: World, run_id: str) -> None:
    w.call(w.manager.turn_finished, run_id, "done")
    w.settle()


def item_of(w: World, run_id: str) -> dict:
    items = w.api("GET", "/api/inbox/items").json()["items"]
    [item] = [i for i in items if i["run_id"] == run_id]
    review = w.api("GET", "/api/home").json()["review"]
    assert [i for i in review if i["run_id"] == run_id] == [item]
    return {
        k: item[k] for k in ("kind", "section", "title", "detail", "href", "primary")
    }


def plan_notices(w: World) -> list[str]:
    return [t for t in w.telegram_texts() if t.startswith("Plan ready")]


def docs_pr(w: World, tid: str) -> object:
    return w.api("POST", f"/api/tasks/{tid}/plan/docs-pr")


def close(w: World, *tids: str) -> None:
    """Free the run slots (the world caps concurrent runs at 4)."""
    for tid in tids:
        r = w.api("POST", f"/api/tasks/{tid}/close", json={"status": "cancelled"})
        assert r.status_code == 200, r.text


def bare_show(w: World, rev: str) -> str:
    return git("--git-dir", str(w.bare), "show", rev, cwd=w.tmp)


def bare_count(w: World, rev: str) -> int:
    out = git("--git-dir", str(w.bare), "rev-list", "--count", rev, cwd=w.tmp)
    return int(out)


def add_repo_without_github(w: World) -> None:
    path = w.tmp / "repos" / "nogh"
    git("clone", "-q", str(w.bare), str(path), cwd=w.tmp)
    git("remote", "rename", "origin", "unused", cwd=path)
    cfg = w.cfg / "repos.yaml"
    data = yaml.safe_load(cfg.read_text())
    data["repos"].append({"alias": "nogh", "path": str(path)})
    cfg.write_text(yaml.safe_dump(data))


def test_plan_docs_pr(tmp_path, monkeypatch):
    # 10. plan_docs_dir is a relative path inside the repo.
    refused = {}
    for bad in ("../outside", "docs/../../x", "/etc/specs", "", ".git/hooks"):
        with pytest.raises(ValidationError):
            RepoConfig(alias="a", path=tmp_path, plan_docs_dir=bad)
        refused[bad] = "refused"
    ok = RepoConfig(alias="a", path=tmp_path, plan_docs_dir="docs/specs/").plan_docs_dir
    assert ok == "docs/specs"

    w = World(tmp_path, monkeypatch, orchestrator=False)
    add_repo_without_github(w)
    w.start()
    try:
        w.record("10a plan_docs_dir validated", refused=refused, accepted=ok)

        # 1. the plan-mode run is told where its design goes.
        t1, r1, wt1 = plan_task(w, "Plan the export feature")
        setup = w.call(lambda: json.loads(w.core.get_run(r1).setup_json or "{}"))
        assert PLAN_DOCS in setup["instructions"]
        w.record(
            "1 the planner is told", plan_docs_line=PLAN_DOCS in setup["instructions"]
        )

        # 2. no plan yet: the generic item; with a plan: "Plan ready".
        idle(w, r1)
        before = item_of(w, r1)
        assert before["title"].endswith("finished its turn")
        assert plan_notices(w) == []
        write_plan(wt1, PLAN_V1)
        idle(w, r1)
        ready = item_of(w, r1)
        assert ready == {
            "kind": "finished",
            "section": "ready",
            "title": "Plan ready",
            "detail": "Plan the export feature",
            "href": f"/tasks/{t1}",
            "primary": "Open",
        }
        w.record("2 Plan ready on Home and in the Inbox", no_plan=before, plan=ready)

        # 3. Telegram: once per plan content.
        assert len(plan_notices(w)) == 1
        idle(w, r1)  # the same plan again
        assert len(plan_notices(w)) == 1
        write_plan(wt1, PLAN_V2)
        idle(w, r1)
        assert len(plan_notices(w)) == 2
        assert all("Plan the export feature" in t for t in plan_notices(w))
        assert all("<script>" not in t for t in plan_notices(w))
        w.record("3 one Telegram notice per plan sha256", notices=plan_notices(w))

        # 4. the live plan API.
        live = w.api("GET", f"/api/tasks/{t1}/plan/live")
        assert live.status_code == 200 and live.json()["text"] == PLAN_V2
        missing = w.api("GET", "/api/tasks/t_nope/plan/live").status_code
        assert missing == 404
        w.record(
            "4 live plan served as a JSON string",
            text=live.json()["text"],
            bytes=live.json()["bytes"],
            unknown_task=missing,
        )

        # 5. Open docs PR: one draft PR with the plan at the default path.
        write_plan(wt1, PLAN_V1)
        dirty_before = git("status", "--porcelain", cwd=wt1)
        r = docs_pr(w, t1)
        assert r.status_code == 200, r.text
        out = r.json()
        branch = f"sb/{t1}-plan"
        path = "docs/plans/2026-10-05-export-to-csv.md"
        assert out["branch"] == branch and out["path"] == path
        assert out["draft"] is True and out["committed"] is True
        [pr] = w.prs()
        assert pr["head"] == branch and pr["base"] == "main" and pr["isDraft"]
        assert pr["title"] == "Export to CSV"
        assert t1 in pr["body"] and "http" not in pr["body"]
        assert bare_show(w, f"{branch}:{path}") == PLAN_V1.rstrip("\n")
        assert bare_count(w, f"main..{branch}") == 1
        assert git("status", "--porcelain", cwd=wt1) == dirty_before
        detail = w.api("GET", f"/api/tasks/{t1}").json()
        assert detail["docs_pr"]["number"] == pr["number"]
        w.record(
            "5 docs PR opened by Core",
            receipt=out,
            pr={k: pr[k] for k in ("number", "head", "base", "isDraft", "title")},
            body=pr["body"],
            commits_on_branch=bare_count(w, f"main..{branch}"),
            worktree_untouched=True,
            task_docs_pr=detail["docs_pr"],
        )

        # 6. a second click with a changed plan: a new commit on the same PR;
        # a click with no change pushes nothing.
        first_head = w.remote_sha(branch)
        write_plan(wt1, PLAN_V2)
        r = docs_pr(w, t1)
        assert r.status_code == 200, r.text
        again = r.json()
        assert again["number"] == pr["number"] and again["committed"] is True
        assert len(w.prs()) == 1
        assert bare_count(w, f"main..{branch}") == 2
        assert bare_count(w, f"{first_head}..{branch}") == 1  # no force push
        assert bare_show(w, f"{branch}:{path}") == PLAN_V2.rstrip("\n")
        second_head = w.remote_sha(branch)
        r = docs_pr(w, t1)
        assert r.status_code == 200 and r.json()["committed"] is False
        assert w.remote_sha(branch) == second_head and len(w.prs()) == 1
        w.record(
            "6 repeat clicks update the same PR",
            second=again,
            unchanged=r.json(),
            prs=len(w.prs()),
            commits_on_branch=bare_count(w, f"main..{branch}"),
        )

        # 7. a plan with a secret: refused by the scan, nothing pushed.
        t2, r2, wt2 = plan_task(w, "Plan with a leak")
        write_plan(wt2, f"# Leaky\n\ntoken: {canaries()[0]}\n")
        idle(w, r2)
        r = docs_pr(w, t2)
        assert r.status_code == 409, r.text
        assert "pre-PR scan" in r.json()["detail"]
        assert canaries()[0] not in r.json()["detail"]
        assert w.remote_sha(f"sb/{t2}-plan") is None and len(w.prs()) == 1
        w.record("7 a secret is refused", status=409, detail=r.json()["detail"])
        close(w, t2)

        # 8. a symlinked plan.md: not ready, not served, not notified.
        secret = tmp_path / "ssh" / "id_rsa"
        secret.parent.mkdir()
        secret.write_text("PRIVATE KEY\n")
        t3, r3, wt3 = plan_task(w, "Symlinked plan")
        (wt3 / ".switchboard").mkdir()
        (wt3 / ".switchboard" / "plan.md").symlink_to(secret)
        notices = len(plan_notices(w))
        idle(w, r3)
        sym_item = item_of(w, r3)
        assert sym_item["title"].endswith("finished its turn")
        assert len(plan_notices(w)) == notices
        live3 = w.api("GET", f"/api/tasks/{t3}/plan/live").status_code
        pr3 = docs_pr(w, t3)
        assert live3 == 404 and pr3.status_code == 409
        assert "PRIVATE" not in pr3.text
        w.record(
            "8 a symlinked plan is refused",
            item=sym_item["title"],
            live=live3,
            docs_pr=pr3.status_code,
        )

        # 9. no plan; no github: plain refusals, GitHub untouched.
        t4, _, _ = plan_task(w, "No plan yet")
        none = docs_pr(w, t4)
        t5, _, wt5 = plan_task(w, "Plan in a local repo", repo="nogh")
        write_plan(wt5, PLAN_V1)
        nogh = docs_pr(w, t5)
        assert none.status_code == 409 and "no plan" in none.json()["detail"]
        assert nogh.status_code == 409 and "no github:" in nogh.json()["detail"]
        assert len(w.prs()) == 1
        close(w, t3, t4, t5)
        w.record(
            "9 plain refusals",
            no_plan=none.json()["detail"],
            no_github=nogh.json()["detail"],
        )

        # 10. the default folder is docs/superpowers/specs when main has it.
        commit_files(
            w.src, {"docs/superpowers/specs/README.md": "specs\n"}, "specs", w.clock
        )
        git("push", "-q", str(w.bare), "main", cwd=w.src)
        t6, _, wt6 = plan_task(w, "Plan the import feature")
        write_plan(wt6, "Import from CSV, no heading.\n")
        r = docs_pr(w, t6)
        assert r.status_code == 200, r.text
        sp = r.json()["path"]
        assert sp == "docs/superpowers/specs/2026-10-05-plan-the-import-feature.md"
        assert len(w.prs()) == 2
        w.record("10b superpowers specs folder by default", path=sp, prs=len(w.prs()))
    finally:
        w.stop()
    w.write_artifact("plan_docs_pr")
