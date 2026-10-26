"""P2e Task 4: one task per state of the Phase 2e plan's Review Focus 2, for
the task page's browser checks (web-ui/e2e/p2e.spec.ts). Test server only.

The rows are written with raw SQL in one transaction, in the shapes the M4
and P2 writers store (the same approach as m2b_deliveries), and read back
through the real API (`TaskOut.stage`, `next_action`, the delivery and the
PR watch). Nothing kicks the engine: the rows only have to be read. A run
that a step "runs" is stored `idle`, so the heartbeat never judges it, and a
PR watch's next poll is far away, so the watcher never reads GitHub.

- draft, plan_gate, build_round_2 (round 2 of 3), checks_failed,
  review_changes, pr_failing_checks, merged, cancelled, stuck (a stalled
  build, its failure question pending) and capacity_blocked (the plan step
  waits for an account; every account is cooling down).

Failure modes this exposes (with the spec): a state whose page shows the
wrong pill, stepper, sentence or more than one action; the phone's first
screen without the sentence or the action; the PR row without counts;
a brief rendered as HTML.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard.core.service import Core
from switchboard.workflow import records
from switchboard.workflow.engine import failure_body
from tests.e2e.m2b_deliveries import AT, _Rows, _sha
from tests.workflow_fixtures import create_history_task  # 031 Task 14

BRIEF = "Add a CSV export.\n**Bold** <img src=x onerror=alert(1)> stays text."
FAR = "2099-01-01T00:00:00+00:00"


class _Seed(_Rows):
    """`_Rows` plus the pieces these worlds need: a step's run and input, a
    plan with its acceptance criteria, a PR receipt and a PR watch."""

    def run(self, task_id: str, step: str, role: str) -> str:
        rid = f"r_{step}"
        self.ex(
            "INSERT INTO runs (id, task_id, runtime, role, account, worktree, branch,"
            " status, last_activity_at, created_at, step_id)"
            " VALUES (?, ?, 'claude', ?, 'claude-a', NULL, ?, 'idle', ?, ?, ?)",
            rid, task_id, role, f"sb/{task_id}", AT, AT, step,
        )  # fmt: skip
        self.ex("UPDATE workflow_steps SET run_id = ? WHERE id = ?", rid, step)
        return rid

    def plan(self, wf: str) -> str:
        step = self.step(wf, "plan", "succeeded")
        out = self.output(step, "plan", {
            "summary_plain": "Add a CSV export to the invoice page.",
            "acceptance_criteria": [
                "A CSV per invoice", "A header row", "A button on the page",
            ],
            "risks": [],
        }, "# Export\n\nAdd a CSV export.\n", version=1)  # fmt: skip
        return out

    def approved_plan(self, wf: str) -> None:
        out = self.plan(wf)
        self.ex("UPDATE workflows SET approved_plan_id = ? WHERE id = ?", out, wf)
        self.step(wf, "plan_gate", "succeeded")

    def built(self, wf: str, n: int, purpose: str = "initial") -> str:
        """A finished build and its frozen candidate `n`."""
        build = self.step(wf, "build", "succeeded", purpose)
        self.output(build, "build", {
            "summary_plain": f"Build {n}: the CSV writer and its button.",
            "addressed": [], "blockers": [], "tests_run": [],
        })  # fmt: skip
        freeze = self.step(wf, "freeze", "succeeded")
        return self.candidate(wf, freeze, n, [])

    def correction(self, task_id: str, wf: str, source: str) -> None:
        """The running correction build of `source` (validation or review)."""
        step = self.step(wf, "build", "running", "correction")
        self.ex(
            "UPDATE workflow_steps SET input_json = ? WHERE id = ?",
            json.dumps({"correction_set": {"source": source, "packets": []}}), step,
        )  # fmt: skip
        self.run(task_id, step, "build")

    def delivered(self, task_id: str, wf: str, number: int) -> str:
        """Plan, build, checks, an approved review, then the PR #`number`."""
        self.approved_plan(wf)
        cand = self.built(wf, 1)
        self.validation(cand, self.step(wf, "validate", "succeeded"), failed=False)
        self.verdict(cand, self.step(wf, "review", "succeeded"), approved=True)
        self.step(wf, "publish", "succeeded")
        url = f"https://github.com/octo/app/pull/{number}"
        for kind, receipt in (
            ("push", {"sha": _sha(f"{cand}-head")}),
            ("pr", {"number": number, "url": url, "draft": False, "not_approved": False,
                    "adopted": False, "head_sha": _sha(f"{cand}-head")}),
        ):  # fmt: skip
            self.ex(
                "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind,"
                " op_key, state, attempts, request_json, receipt_json, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, 'succeeded', 1, '{}', ?, ?, ?)",
                f"op_{self.prefix}_{kind}", wf, cand, kind, f"{wf}:{kind}",
                json.dumps(receipt), AT, AT,
            )  # fmt: skip
        return url

    def watch(self, task_id: str, url: str, number: int, **row: Any) -> None:
        fields = {
            "state": "watching", "stop_reason": None, "pr_state": "OPEN",
            "checks": "passed", "checks_json": "[]", **row,
        }  # fmt: skip
        self.ex(
            "INSERT INTO pr_watches (id, url, slug, number, task_id, origin, state,"
            " stop_reason, pr_state, checks, checks_json, next_poll_at, deadline_at,"
            " created_at, updated_at) VALUES (?, ?, 'octo/app', ?, ?, 'delivery', ?, ?,"
            " ?, ?, ?, ?, ?, ?, ?)",
            f"pw_{self.prefix}", url, number, task_id, fields["state"],
            fields["stop_reason"], fields["pr_state"], fields["checks"],
            fields["checks_json"], FAR, FAR, AT, AT,
        )  # fmt: skip


def seed(core: Core) -> dict[str, str]:
    """Write the ten worlds; returns {world: task id}."""
    titles = {
        "draft": "Draft: invoice export",
        "plan_gate": "Plan gate: invoice export",
        "build_round_2": "Round 2: invoice export",
        "checks_failed": "Checks failed: invoice export",
        "review_changes": "Review changes: invoice export",
        "pr_failing_checks": "PR failing: invoice export",
        "merged": "Merged: invoice export",
        "cancelled": "Cancelled: invoice export",
        "stuck": "Stuck: invoice export",
        "capacity_blocked": "No account: invoice export",
    }
    ids = {
        world: create_history_task(core, title, "app", body=BRIEF).id
        for world, title in titles.items()
    }
    status = {"draft": "draft", "pr_failing_checks": "done", "merged": "done",
              "cancelled": "cancelled"}  # fmt: skip
    with core.tx():
        for world, tid in ids.items():
            core.conn.execute(
                "UPDATE tasks SET status = ? WHERE id = ?",
                (status.get(world, "active"), tid),
            )
        s = {world: _Seed(core, f"p2e_{world}") for world in ids}

        # 1. draft: nothing ran
        s["draft"].workflow(ids["draft"], "draft", cycles=0)

        # 2. waiting at the plan gate
        g = s["plan_gate"]
        gwf = g.workflow(ids["plan_gate"], "waiting_operator", cycles=0)
        gout = g.plan(gwf)
        gate = g.step(gwf, "plan_gate", "running")
        g.ex(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
            " body_json, status, created_at) VALUES (?, ?, ?, 'approval', ?,"
            " 'pending', ?)",
            "q_p2e_gate", gwf, gate,
            json.dumps({
                "gate": "plan", "plan_output_id": gout, "version": 1,
                "summary_plain": "Add a CSV export to the invoice page.",
                "actions": ["approve", "request_changes", "cancel"],
            }),
            AT,
        )  # fmt: skip

        # 3. building in round 2 of 3: two reviews asked for changes
        b = s["build_round_2"]
        bwf = b.workflow(ids["build_round_2"], "active", cycles=2)
        b.approved_plan(bwf)
        for n in (1, 2):
            cand = b.built(bwf, n, "initial" if n == 1 else "correction")
            b.validation(cand, b.step(bwf, "validate", "succeeded"), failed=False)
            b.verdict(cand, b.step(bwf, "review", "succeeded"), approved=False)
        b.correction(ids["build_round_2"], bwf, "review")

        # 4. checks failed: the correction of the failed checks runs
        c = s["checks_failed"]
        cwf = c.workflow(ids["checks_failed"], "active", cycles=1)
        c.approved_plan(cwf)
        cand = c.built(cwf, 1)
        c.validation(cand, c.step(cwf, "validate", "succeeded"), failed=True)
        c.correction(ids["checks_failed"], cwf, "validation")

        # 5. review asked for changes (round 1)
        r = s["review_changes"]
        rwf = r.workflow(ids["review_changes"], "active", cycles=1)
        r.approved_plan(rwf)
        cand = r.built(rwf, 1)
        r.validation(cand, r.step(rwf, "validate", "succeeded"), failed=False)
        r.verdict(cand, r.step(rwf, "review", "succeeded"), approved=False)
        r.correction(ids["review_changes"], rwf, "review")

        # 6. a PR open with failing checks (2 of 3 passed, 1 failing)
        p = s["pr_failing_checks"]
        pwf = p.workflow(ids["pr_failing_checks"], "delivered", cycles=0)
        url = p.delivered(ids["pr_failing_checks"], pwf, 41)
        mixed = [["unit", "pass"], ["lint", "pass"], ["e2e", "fail"]]
        p.watch(ids["pr_failing_checks"], url, 41, checks="failed",
                checks_json=json.dumps(mixed))  # fmt: skip

        # 7. merged
        m = s["merged"]
        mwf = m.workflow(ids["merged"], "delivered", cycles=0)
        url = m.delivered(ids["merged"], mwf, 42)
        green = json.dumps([["unit", "pass"]] * 3)
        m.watch(ids["merged"], url, 42, state="stopped", stop_reason="merged",
                pr_state="MERGED", checks_json=green)  # fmt: skip

        # 8. cancelled while it planned
        x = s["cancelled"]
        xwf = x.workflow(ids["cancelled"], "cancelled", cycles=0)
        x.step(xwf, "plan", "cancelled")

        # 9. stuck: the build stalled; its failure question waits
        k = s["stuck"]
        kwf = k.workflow(ids["stuck"], "waiting_operator", cycles=0)
        k.approved_plan(kwf)
        build = k.step(kwf, "build", "failed")
        k.run(ids["stuck"], build, "build")
        step = next(st for st in records.steps_of(core, kwf) if st.id == build)
        body = failure_body(
            step, error_kind="stalled",
            detail="The builder printed nothing for 20 minutes, twice.",
            actions=["retry_step", "cancel"],
        )  # fmt: skip
        k.ex(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
            " body_json, status, created_at) VALUES (?, ?, ?, 'failure', ?,"
            " 'pending', ?)",
            "q_p2e_stuck", kwf, build, json.dumps(body), AT,
        )  # fmt: skip

        # 10. capacity-blocked: the plan step waits for an account
        w = s["capacity_blocked"]
        wwf = w.workflow(ids["capacity_blocked"], "active", cycles=0)
        w.step(wwf, "plan", "waiting_capacity")
        # P2e Task 5: every account's cooldown is set once when the p2e server
        # starts (cool_all below), not here: seeding it here made the shared
        # server's capacity depend on which test ran first.

        # the worlds' cycle caps: round n of 3 where a correction runs
        for world in ("build_round_2", "checks_failed", "review_changes"):
            core.conn.execute(
                "UPDATE workflows SET cycle_cap = 3 WHERE task_id = ?", (ids[world],)
            )
    return ids


# P2e Task 5
def cool_all(core: Core) -> None:
    """Every account cooling down for the server's life (the capacity-blocked
    state stays blocked: nothing can start its plan), set at start-up so no
    test sees a different capacity because another one ran first."""
    until = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    with core.tx():
        core.conn.execute("UPDATE accounts SET cooldown_until = ?", (until,))


# end P2e Task 5


# P2e Task 10 fix round 1
def seed_stack_review(core: Core) -> str:
    """A stack review that is only asked for (no snapshot yet): enough for the
    review page to render in the route sweep. Returns its id."""
    with core.tx():
        core.conn.execute(
            "INSERT INTO stack_reviews (id, repo, repo_slug, prs_json, personas_json,"
            " draft_task_id, created_by, created_via, created_at, updated_at)"
            " VALUES ('sr_p2e', 'app', 'octo/app', ?, '{}', NULL, 'me', 'web', ?, ?)",
            (json.dumps([{"number": 11}, {"number": 12}]), AT, AT),
        )
    return "sr_p2e"


# end P2e Task 10 fix round 1
