# switchboard/tests/e2e/test_m4_admission.py (Task 20)
"""Independence and admission (spec §17 scenario 13; §6.8, §11.4, D10).

Failure modes: a Claude reviewer override admitted with a single Claude
account (no independent review); a delivery admitted for a repo without
`validation`, without `github`, or whose `github:` and origin disagree; a
missing Codex account silently replaced by a Claude reviewer; any row written
by a refused admission; a pre-M4 `deliver` task no longer runnable by hand; a
workflow-owned task queued manually."""

import yaml

from switchboard.core.runs import WORKFLOW_OWNED_MESSAGE
from tests.e2e.m4_harness import SLUG, World, git

ARTIFACT_KEYS = (
    "m4_admission",
    (
        "refusals",
        "pre_m4",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)

SNAPSHOT_KEYS = (
    "steps",
    "candidates",
    "validations",
    "verdicts",
    "ops",
    "prs",
    "telegram",
    "cycles",
)
TABLES = (
    "tasks",
    "workflows",
    "workflow_steps",
    "task_sources",
    "runs",
    "workspaces",
    "events",
)


def _clone(w: World, name: str, origin: str | None) -> str:
    path = w.tmp / "repos" / name
    git("clone", "-q", str(w.bare), str(path), cwd=w.tmp)
    if origin is None:
        git("remote", "rename", "origin", "unused", cwd=path)
    else:
        git("remote", "set-url", "origin", origin, cwd=path)
    return str(path)


def _extra_repos(w: World) -> None:
    """`noval`: no validation block; `mismatch`: `github: octo/app` but its
    origin is another GitHub repository; `nogithub`: no `github:` and no
    GitHub origin."""
    repos = yaml.safe_load((w.cfg / "repos.yaml").read_text())
    repos["repos"] += [
        {"alias": "noval", "path": _clone(w, "noval", None), "github": SLUG},
        {
            "alias": "mismatch",
            "path": _clone(w, "mismatch", "https://github.com/octo/other.git"),
            "github": SLUG,
            "validation": {"commands": []},
        },
        {
            "alias": "nogithub",
            "path": _clone(w, "nogithub", None),
            "validation": {"commands": []},
        },
    ]
    (w.cfg / "repos.yaml").write_text(yaml.safe_dump(repos))


def _counts(w: World) -> dict[str, int]:
    def read() -> dict[str, int]:
        return {
            t: w.core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in TABLES
        }

    return w.call(read)


def _refused(w: World, body: dict, needle: str) -> dict:
    before = _counts(w)
    r = w.api("POST", "/api/tasks", json={"mode": "deliver", "start": True, **body})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert needle in detail["message"], detail
    assert _counts(w) == before  # a refused admission writes nothing
    return {"status": r.status_code, "reason": detail["reason"], "fix": detail["fix"]}


def test_m4_admission(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, accounts=("claude-a",))
    _extra_repos(w)
    w.start()
    try:
        # A Claude reviewer persona (an explicit override).
        p = w.api(
            "POST",
            "/api/personas",
            json={
                "name": "Claude Reviewer",
                "role": "review",
                "runtime": "claude",
                "capability": "read_only",
            },
        )
        assert p.status_code == 201, p.text
        claude_reviewer = p.json()["id"]
        refusals = {
            "claude_reviewer_one_account": _refused(
                w,
                {
                    "title": "Indep",
                    "repo": "app",
                    "personas": {"review": claude_reviewer},
                },
                "second claude account",
            ),
            "no_validation": _refused(
                w, {"title": "NoVal", "repo": "noval"}, "has no validation block"
            ),
            "github_origin_mismatch": _refused(
                w,
                {"title": "Mismatch", "repo": "mismatch"},
                "says github: octo/app but its origin is octo/other",
            ),
            "no_github": _refused(
                w, {"title": "NoGitHub", "repo": "nogithub"}, "has no github slug"
            ),
            # The default reviewer runs on Codex; no Codex account is a
            # refusal naming codex, never a Claude reviewer substituted
            # (one exists: the persona above).
            "no_codex_account": _refused(
                w, {"title": "NoCodex", "repo": "app"}, "codex"
            ),
        }
        assert "review persona" in refusals["no_codex_account"]["reason"]
        # M4 final product: the fix names a command that exists (there is
        # no `switchboard account add`).
        fix = refusals["no_codex_account"]["fix"]
        assert "account add" not in fix and "`switchboard account login" in fix
        w.record("1 refused admissions write nothing", refusals=refusals)

        # A pre-M4 task in mode deliver (workflow defaulted to manual) still
        # runs by hand as a Builder: code behaviour, no workflow row.
        old = w.call(w.core.create_task, "Old deliver", "app", mode="deliver")
        assert old.workflow == "manual"
        q = w.api("POST", f"/api/tasks/{old.id}/queue")
        assert q.status_code == 200, q.text
        run = w.wait(
            lambda: next(iter(w.call(w.core.list_runs, task_id=old.id)), None),
            "the manual run",
        )
        spec, _ = w.wait(
            lambda: [s for s in w.fake("claude").started if s[0].run_id == run.id],
            "the manual run's start",
        )[0]
        assert run.step_id is None and run.runtime == "claude"
        assert spec.capability == "build"
        assert spec.routine_tool is False
        wf_rows = w.call(
            lambda: w.core.conn.execute(
                "SELECT COUNT(*) FROM workflows WHERE task_id = ?", (old.id,)
            ).fetchone()[0]
        )
        assert wf_rows == 0
        detail = w.api("GET", f"/api/tasks/{old.id}").json()
        assert detail["delivery"] is None
        pre_m4 = {
            "task": old.id,
            "mode": old.mode,
            "workflow": old.workflow,
            "queue_status": q.status_code,
            "run": {
                "id": run.id,
                "runtime": run.runtime,
                "role": run.role,
                "account": run.account,
                "step_id": run.step_id,
            },
            "capability": spec.capability,
            "routine_tool": spec.routine_tool,
            "workflow_rows": wf_rows,
            "delivery": detail["delivery"],
        }
    finally:
        w.stop()

    # The operator adds a second Claude account and a Codex account: a draft
    # delivery is admitted; queueing it by hand is 409.
    accounts = yaml.safe_load((w.cfg / "accounts.yaml").read_text())
    for alias in ("claude-b", "codex-a"):
        (tmp_path / "accounts" / alias).mkdir()
        accounts["accounts"].append(
            {
                "alias": alias,
                "provider": alias.split("-")[0],
                "config_dir": str(tmp_path / "accounts" / alias),
            }
        )
    (w.cfg / "accounts.yaml").write_text(yaml.safe_dump(accounts))
    w.start()
    try:
        created = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Owned", "repo": "app", "mode": "deliver", "start": False},
        )
        assert created.status_code == 201, created.text
        owned = w.api("GET", f"/api/tasks/{created.json()['id']}").json()
        assert owned["status"] == "draft" and owned["delivery"]["status"] == "draft"
        owned_wf = w.call(w.core.get_task, owned["id"]).workflow
        assert owned_wf == "deliver"
        queued = w.api("POST", f"/api/tasks/{owned['id']}/queue")
        assert queued.status_code == 409, queued.text
        assert queued.json()["detail"] == WORKFLOW_OWNED_MESSAGE
        pre_m4["owned"] = {
            "task": owned["id"],
            "status": owned["status"],
            "workflow": owned_wf,
            "delivery": owned["delivery"]["status"],
            "queue_status": queued.status_code,
            "queue_detail": queued.json()["detail"],
        }
        w.wf_id = owned["delivery"]["id"]
        snap = w.snapshot()
        w.record(
            "2 pre-M4 deliver task runs by hand; a workflow-owned task is not queued",
            pre_m4=pre_m4,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
        w.write_artifact("m4_admission")
    finally:
        w.stop()
