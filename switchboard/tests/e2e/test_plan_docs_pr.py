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
Review round 1:
11. a plan that changed after the operator read it is published (no sha256
    check);
12. a closed or merged docs PR's branch is pushed to before the refusal;
13. push OK then `gh pr create` fails: a re-click on another day with a new
    heading adds a second file or opens a second PR;
14. a foreign `sb/<task>-plan` on GitHub is built on;
15. two concurrent clicks open two PRs;
16. a secret only in the heading (the PR title) is published;
17. a non-secret finding (a high-entropy blob) is pushed without the
    operator's confirm, or a confirm for other findings is accepted;
18. a URL in the Markdown plan is judged differently from Deliver's scan.

The artifact is tests/e2e/artifacts/plan_docs_pr.e2e.json."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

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


def docs_pr(
    w: World, tid: str, sha: str | None = None, allow: str | None = None
) -> Any:
    """Open docs PR for the plan the operator sees now (or `sha`)."""
    if sha is None:
        live = w.api("GET", f"/api/tasks/{tid}/plan/live")
        sha = live.json()["sha256"] if live.status_code == 200 else "0" * 64
    body: dict[str, Any] = {"sha256": sha}
    if allow is not None:
        body["allow_findings"] = allow
    return w.api("POST", f"/api/tasks/{tid}/plan/docs-pr", json=body)


def why(r: Any) -> dict:
    return r.json()["detail"]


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
        # Pair Task 5: a finished turn is a dot on the task, not a card
        before = [i for i in w.api("GET", "/api/inbox/items").json()["items"]
                  if i["run_id"] == r1]  # fmt: skip
        assert before == []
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
        assert "pre-PR scan" in why(r)["message"]
        assert canaries()[0] not in r.text
        assert w.remote_sha(f"sb/{t2}-plan") is None and len(w.prs()) == 1
        w.record("7 a secret is refused", status=409, detail=why(r))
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
        sym_item = [i for i in w.api("GET", "/api/inbox/items").json()["items"]
                    if i["run_id"] == r3]  # fmt: skip
        assert sym_item == []  # Pair Task 5
        assert len(plan_notices(w)) == notices
        live3 = w.api("GET", f"/api/tasks/{t3}/plan/live").status_code
        pr3 = docs_pr(w, t3)
        assert live3 == 404 and pr3.status_code == 409
        assert "PRIVATE" not in pr3.text
        w.record(
            "8 a symlinked plan is refused",
            cards=len(sym_item),
            live=live3,
            docs_pr=pr3.status_code,
        )

        # 9. no plan; no github: plain refusals, GitHub untouched.
        t4, _, _ = plan_task(w, "No plan yet")
        none = docs_pr(w, t4)
        t5, _, wt5 = plan_task(w, "Plan in a local repo", repo="nogh")
        write_plan(wt5, PLAN_V1)
        nogh = docs_pr(w, t5)
        assert none.status_code == 409 and "no plan" in why(none)["message"]
        assert nogh.status_code == 409 and "no github:" in why(nogh)["message"]
        assert len(w.prs()) == 1
        close(w, t3, t4, t5)
        w.record(
            "9 plain refusals",
            no_plan=why(none)["message"],
            no_github=why(nogh)["message"],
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
        close(w, t6)

        # 11. publish only what the operator read: a stale sha256 is a 409.
        stale = docs_pr(w, t1, sha="f" * 64)
        assert stale.status_code == 409
        assert why(stale)["code"] == "plan_changed"
        w.record("11 a stale plan is refused", status=409, detail=why(stale))

        # 12. a closed docs PR: refused before anything is pushed.
        state = w.gh_state()
        for p in state["prs"]:
            if p["head"] == branch:
                p["state"] = "CLOSED"
        w.set_gh(prs=state["prs"])
        write_plan(wt1, PLAN_V2 + "\nStep 3: page it.\n")
        head_before = w.remote_sha(branch)
        shut = docs_pr(w, t1)
        assert shut.status_code == 409, shut.text
        assert "A task gets one docs PR" in why(shut)["message"]
        assert w.remote_sha(branch) == head_before
        close(w, t1)
        w.record("12 a closed PR refuses before any push", detail=why(shut))

        # 13. push OK, `gh pr create` fails; a re-click on another day with a
        # new heading keeps the one file and opens one PR.
        t7, _, wt7 = plan_task(w, "Plan the retry")
        write_plan(wt7, "# First heading\n\nThe plan.\n")
        w.set_gh(fail={"create": "error"})
        failed = docs_pr(w, t7)
        assert failed.status_code == 502, failed.text
        b7 = f"sb/{t7}-plan"
        assert w.remote_sha(b7) is not None
        assert not [p for p in w.prs() if p["head"] == b7]
        w.set_gh(fail={})
        w.clock.advance(timedelta(days=1))
        write_plan(wt7, "# Renamed heading\n\nThe plan, revised.\n")
        retried = docs_pr(w, t7)
        assert retried.status_code == 200, retried.text
        files = git(
            "--git-dir", str(w.bare), "diff", "--name-only", f"main...{b7}", cwd=w.tmp
        ).splitlines()  # fmt: skip
        assert files == [retried.json()["path"]]
        assert retried.json()["path"].endswith("2026-10-05-first-heading.md")
        assert len([p for p in w.prs() if p["head"] == b7]) == 1
        close(w, t7)
        w.record(
            "13 a failed create then a re-click: one file, one PR",
            first=failed.status_code,
            retried=retried.json(),
            files=files,
        )

        # 14. a foreign sb/<task>-plan branch is refused.
        t8, _, wt8 = plan_task(w, "Plan on a foreign branch")
        write_plan(wt8, PLAN_V1)
        git("push", "-q", str(w.bare), f"HEAD:refs/heads/sb/{t8}-plan", cwd=w.src)
        foreign = docs_pr(w, t8)
        assert foreign.status_code == 409
        assert "did not push" in why(foreign)["message"]
        close(w, t8)
        w.record("14 a foreign branch is refused", detail=why(foreign))

        # 15. two concurrent clicks: exactly one PR.
        t9, _, wt9 = plan_task(w, "Plan clicked twice")
        write_plan(wt9, "# Twice\n\nOnce.\n")
        with ThreadPoolExecutor(2) as pool:
            both = list(pool.map(lambda _: docs_pr(w, t9), range(2)))
        assert sorted(r.status_code for r in both) == [200, 200]
        assert len([p for p in w.prs() if p["head"] == f"sb/{t9}-plan"]) == 1
        assert sorted(r.json()["committed"] for r in both) == [False, True]
        close(w, t9)
        w.record(
            "15 concurrent clicks give one PR",
            statuses=[r.status_code for r in both],
            committed=sorted(r.json()["committed"] for r in both),
        )

        # 16. a secret only in the heading (the PR title) is refused.
        t10, _, wt10 = plan_task(w, "Plan with a leaky heading")
        write_plan(wt10, f"# Rotate {canaries()[0]}\n\nNothing else here.\n")
        leak = docs_pr(w, t10)
        assert leak.status_code == 409 and why(leak)["code"] == "refused"
        assert canaries()[0] not in leak.text
        assert w.remote_sha(f"sb/{t10}-plan") is None
        close(w, t10)
        w.record("16 a secret in the heading is refused", detail=why(leak))

        # 17. a high-entropy blob (not secret-class): the operator sees the
        # findings and must confirm exactly them; nothing is pushed before.
        t11, _, wt11 = plan_task(w, "Plan with a blob")
        blob = "Q2xhdWRlIHdhcyBoZXJlIGFuZCBpdCBsZWZ0IGEgbm90ZSBmb3IgeW91Lg9zXk3"
        write_plan(wt11, f"# Upload\n\nKeep this: {blob}{blob}\n")
        ask = docs_pr(w, t11)
        assert ask.status_code == 409, ask.text
        d = why(ask)
        assert d["code"] == "findings" and d["findings"]
        assert blob not in ask.text
        assert w.remote_sha(f"sb/{t11}-plan") is None
        wrong = docs_pr(w, t11, allow="e" * 64)
        assert wrong.status_code == 409 and why(wrong)["code"] == "findings"
        assert w.remote_sha(f"sb/{t11}-plan") is None
        ok11 = docs_pr(w, t11, allow=d["findings_digest"])
        assert ok11.status_code == 200, ok11.text
        assert len([p for p in w.prs() if p["head"] == f"sb/{t11}-plan"]) == 1
        close(w, t11)
        w.record(
            "17 non-secret findings need the operator's confirm",
            findings=d["findings"],
            wrong_digest=why(wrong)["code"],
            confirmed=ok11.status_code,
        )

        # 18. a URL in the plan: Deliver's commit scan does not flag URLs in
        # Markdown docs (M4S final fix D), so the docs PR treats it the same.
        t12, _, wt12 = plan_task(w, "Plan with a link")
        write_plan(wt12, "# Upload\n\nPost to https://collector.example-exfil.net/u\n")
        url = docs_pr(w, t12)
        assert url.status_code == 200, url.text
        close(w, t12)
        w.record("18 a URL in Markdown is treated as Deliver does", status=200)
    finally:
        w.stop()
    w.write_artifact("plan_docs_pr")
