"""The `.git/config` trust gate warns on a full-access repo
(t_89d034dd7471).

On a laptop Core records each repo's `.git/config` and, before an agent or
its own git touches the repo, compares it (core/worktrees.guard_git_config).
On a full-access repo a change no longer refuses: the work goes on, Core
records `repo.git_config_warned` and raises one attention notice per
(alias, sha256) ("changed since trusted; ask the orchestrator to review and
trust it"), and doctor's guard line is a WARN. What git itself cannot use
(a symlink: `unusable`; a recorded file gone: `missing`) still refuses. A
`full_access: false` repo is refused exactly as today.

The real daemon (FullAccessWorld): `app` is full access, `lib` is not.

Failure modes written down before the code:
1. a changed config still refuses a full-access run (the gate blocks);
2. the warning is lost (no event, no notice) or repeated for every git
   call (a notice per guard check instead of per (alias, sha256));
3. the warn path skips `unusable` (a symlinked config runs git);
4. doctor still FAILs a full-access repo, or stops failing a refused one;
5. a `full_access: false` repo stops being refused;
6. (t_20436f1534d6) the leaked-pin hint is missing on a config that sets
   core.worktree or core.bare = true, shows on an ordinary change, or
   prints a config value (core.worktree's path).
"""

import json

from switchboard import doctor
from switchboard.core import worktrees
from tests.e2e.fa_harness import FullAccessWorld

ARTIFACT = "full_access_git_config"
NOTICE = "changed since trusted; ask the orchestrator to review and trust it"
LEAKED_PATH = "/tmp/x"  # t_20436f1534d6


def change(path) -> None:
    with (path / ".git" / "config").open("a") as f:
        f.write("[user]\n\tname = Someone Else\n")


def warned(w: FullAccessWorld, alias: str) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = ?"
            " AND subject_id = ? AND kind = ? ORDER BY id",
            (worktrees.GUARD_SUBJECT, alias, worktrees.GIT_CONFIG_WARNED),
        ).fetchall()
    )
    data = [json.loads(r[0]) for r in rows]
    return [{k: v for k, v in d.items() if k in ("alias", "kind")} for d in data]


def causes(w: FullAccessWorld, alias: str) -> list[list]:
    """t_20436f1534d6: each warning's `cause` and `keys` (None when unset)."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = ?"
            " AND subject_id = ? AND kind = ? ORDER BY id",
            (worktrees.GUARD_SUBJECT, alias, worktrees.GIT_CONFIG_WARNED),
        ).fetchall()
    )
    data = [json.loads(r[0]) for r in rows]
    return [[d.get("cause"), d.get("keys")] for d in data]


def notices(w: FullAccessWorld) -> list[list]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT a.event_kind, a.decision, m.text FROM attention_items a"
            " LEFT JOIN messages m ON m.id = a.message_id"
            " WHERE a.event_kind = ? ORDER BY a.rowid",
            (worktrees.GIT_CONFIG_WARNED,),
        ).fetchall()
    )
    return [[r[0], r[1], r[2]] for r in rows]


def start(w: FullAccessWorld, title: str, repo: str) -> dict:
    """POST /api/tasks with start: the status, and the task's runs."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": repo, "start": True, "mode": "code"},
    )
    body = r.json()
    tid = body.get("id")
    runs = w.api("GET", f"/api/tasks/{tid}").json()["runs"] if tid else []
    return {"status": r.status_code, "body": body, "runs": runs, "task": tid}


def refusal(w: FullAccessWorld, task_id: str) -> str:
    events = w.call(w.core.events_for, "task", task_id)
    texts = [json.dumps(e) for e in events if e["kind"] == "task.start_failed"]
    return texts[-1] if texts else ""


def test_full_access_git_config(tmp_path, monkeypatch) -> None:
    w = FullAccessWorld(tmp_path, monkeypatch)
    w.start()
    try:
        # 1. app (full access): a changed config warns, the run starts
        change(w.repo_path)
        first = start(w, "Builder on app (changed config)", "app")
        assert first["status"] == 201, first
        runs = w.wait(
            lambda: w.api("GET", f"/api/tasks/{first['task']}").json()["runs"],
            "the run on app",
        )
        assert runs[0]["status"] in ("running", "starting"), runs
        assert warned(w, "app") == [{"alias": "app", "kind": "changed"}]
        [n] = notices(w)
        assert NOTICE in n[2] and "app" in n[2]
        # the same sha again: no second warning
        second = start(w, "Builder on app (again)", "app")
        assert second["status"] == 201
        w.wait(
            lambda: w.api("GET", f"/api/tasks/{second['task']}").json()["runs"],
            "the second run on app",
        )
        assert len(warned(w, "app")) == 1 and len(notices(w)) == 1
        check = doctor._git_config_guard(w.config)
        assert check.ok and check.warn, check
        assert "app" in check.detail
        w.record(
            "1 app (full access): a changed .git/config warns once, the runs"
            " start, doctor WARNs",
            runs=[runs[0]["status"]],
            warned=warned(w, "app"),
            notices=[n[:2] for n in notices(w)],
            doctor=[check.ok, check.warn],
        )

        # 1b. t_20436f1534d6: a leaked pin's core.worktree and core.bare
        # warn with the cause and the key names, never the value
        assert causes(w, "app") == [[None, None]]
        assert "leaked git pin" not in notices(w)[0][2]
        with (w.repo_path / ".git" / "config").open("a") as f:
            f.write(f"[core]\n\tworktree = {LEAKED_PATH}\n\tbare = true\n")
        leak = start(w, "Builder on app (leaked pin)", "app")
        assert leak["status"] == 201, leak
        w.wait(
            lambda: w.api("GET", f"/api/tasks/{leak['task']}").json()["runs"],
            "the run on app (leaked pin)",
        )
        keys = ["core.bare", "core.worktree"]
        assert causes(w, "app") == [[None, None], ["leaked_git_pin", keys]]
        hint = worktrees.LEAKED_PIN_HINT.format(
            keys=", ".join(keys), trust=worktrees._trust(w.config.repo("app"))
        )
        [_, n] = notices(w)
        assert hint in n[2], n[2]
        assert LEAKED_PATH not in n[2]
        check = doctor._git_config_guard(w.config)
        assert check.ok and check.warn, check
        assert hint in check.detail, check.detail
        assert LEAKED_PATH not in check.detail
        w.record(
            "1b app: a leaked pin (core.worktree, core.bare = true) warns with"
            " its cause and key names; notice and doctor carry the hint, no"
            " value",
            causes=causes(w, "app"),
            notice_hint=hint in n[2],
            doctor_hint=hint in check.detail,
            value_shown=LEAKED_PATH in n[2] + check.detail,
        )

        # 2. lib (full_access: false): refused as today
        change(w.lib_path)
        lib = start(w, "Builder on lib (changed config)", "lib")
        assert lib["runs"] == [], lib
        why = refusal(w, lib["task"]) or json.dumps(lib["body"])
        assert "changed since Switchboard recorded it" in why, why
        assert warned(w, "lib") == []
        check = doctor._git_config_guard(w.config)
        assert not check.ok
        w.record(
            "2 lib (full_access: false): the change is refused, doctor FAILs",
            runs=lib["runs"],
            refused="changed since Switchboard recorded it" in why,
            doctor=check.ok,
        )

        # 3. app's config made a symlink: unusable still refuses
        cfg = w.repo_path / ".git" / "config"
        real = w.repo_path / ".git" / "config.real"
        cfg.rename(real)
        cfg.symlink_to(real)
        link = start(w, "Builder on app (symlinked config)", "app")
        assert link["runs"] == [], link
        why = refusal(w, link["task"]) or json.dumps(link["body"])
        assert "symbolic link" in why, why
        w.record(
            "3 app: a symlinked .git/config (unusable) still refuses",
            runs=link["runs"],
            refused="symbolic link" in why,
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
