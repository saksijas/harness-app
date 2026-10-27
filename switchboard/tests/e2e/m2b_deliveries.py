"""Two delivery workflows for the M2b browser flow's phone-width checks
(M4 Task 19; web-ui/e2e/m2b.spec.ts step 9). Test server only.

The dashboard's delivery timeline and plan page are checked at 390 px
against the real API read models (`web/workflow_api.py`), so the rows are
written with raw SQL in one transaction, in the shapes the M4 writers
store. No event is written and nothing kicks the delivery engine: the rows
only have to be read. Plan decision "E2E agents act only when the test
says" applies; the browser never answers these questions.

- "Ship the health endpoint": delivered, two correction cycles: a failed
  validation whose output tail has no break opportunity, a review packet
  on a long path, an approved re-review and a draft PR on a long repo slug.
- "Plan the export": waiting at the plan gate, whose plan holds raw HTML,
  a `javascript:` link and long unbroken lines and code.

Failure modes this exposes: a long SHA, path, slug, argv or output tail
widening the page at phone width; the plan page's bottom bar off screen or
covering the plan; plan HTML becoming elements.
"""

import hashlib
import json
from typing import Any

from switchboard.core import persona_store
from switchboard.core.service import Core
from tests.workflow_fixtures import create_history_task  # 031 Task 14

LONG = "a-very-long-repository-name-without-breaks" * 3
SLUG = f"octo/{LONG}"
LONG_PATH = (
    "src/" + "deeply-nested-module-directory/" * 6 + "health_endpoint_handler.py"
)
LONG_TAIL = "AssertionError:" + "expected-status-200-but-the-handler-returned-500" * 6
PLAN_TEXT = "\n".join(
    [
        "# Export plan",
        "",
        "Add a CSV export. <img src=x onerror=alert(1)> stays text.",
        "",
        "- Write `" + "exporter_" * 20 + "` once",
        "- See [the docs](https://example.com/docs) and [this](javascript:alert(1))",
        "",
        "```",
        "uv run switchboard export --format csv --output " + "/very/long/path" * 12,
        "```",
        "",
        "Unbroken: " + "x" * 300,
    ]
)
AT = "2026-10-04T12:00:00+00:00"


def _sha(seed: str) -> str:
    return hashlib.sha1(seed.encode()).hexdigest()


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _personas(core: Core) -> dict[str, str]:
    """role -> the first persona of the role (the seeded presets)."""
    out: dict[str, str] = {}
    for p in persona_store.list_personas(core):
        if p.role in ("plan", "build", "review") and p.role not in out:
            out[p.role] = p.id
    return out


class _Rows:
    def __init__(self, core: Core, prefix: str) -> None:
        self.core = core
        self.prefix = prefix
        self.seq = 0

    def ex(self, sql: str, *args: Any) -> None:
        self.core.conn.execute(sql, args)

    def workflow(self, task_id: str, status: str, cycles: int) -> str:
        wf = f"wf_{self.prefix}"
        self.ex(
            "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
            " cycles_used, cycle_cap, start_sha, branch, base_ref, repo_slug,"
            " admitted_at, admitted_by, admitted_via, created_at, updated_at)"
            " VALUES (?, ?, 'deliver', 1, ?, ?, ?, 5, ?, ?, 'main', ?, ?, 'operator',"
            " 'api', ?, ?)",
            wf, task_id, status, json.dumps(_personas(self.core), sort_keys=True),
            cycles, _sha(f"{self.prefix}-start"), f"sb/{task_id}", SLUG, AT, AT, AT,
        )  # fmt: skip
        return wf

    def step(self, wf: str, kind: str, state: str, purpose: str = "initial") -> str:
        self.seq += 1
        sid = f"st_{self.prefix}_{self.seq}"
        self.ex(
            "INSERT INTO workflow_steps (id, workflow_id, seq, kind, purpose, state,"
            " created_at, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sid, wf, self.seq, kind, purpose, state, AT, AT,
            None if state == "running" else AT,
        )  # fmt: skip
        return sid

    def output(
        self, step: str, kind: str, body: dict, text: str | None = None,
        version: int | None = None,
    ) -> str:  # fmt: skip
        oid = f"so_{step}"
        schema = {"plan": "switchboard.plan/1", "build": "switchboard.build/1"}.get(
            kind, "switchboard.verdict/1"
        )
        self.ex(
            "INSERT INTO step_outputs (id, step_id, kind, schema, author, status,"
            " version, body_json, text, sha256, created_at)"
            " VALUES (?, ?, ?, ?, 'agent', 'accepted', ?, ?, ?, ?, ?)",
            oid, step, kind, schema, version, json.dumps(body), text,
            hashlib.sha256((text or json.dumps(body)).encode()).hexdigest(), AT,
        )  # fmt: skip
        self.ex("UPDATE workflow_steps SET output_id = ? WHERE id = ?", oid, step)
        return oid

    def candidate(self, wf: str, freeze: str, n: int, agent_config: list[str]) -> str:
        cid = f"cd_{self.prefix}_{n}"
        changed = [{"path": LONG_PATH, "added": 40, "deleted": 2}] + [
            {"path": p, "added": 1, "deleted": 0} for p in agent_config
        ]
        self.ex(
            "INSERT INTO candidates (id, workflow_id, step_id, seq, branch, head_sha,"
            " tree_sha, base_sha, target_ref, target_sha, changed_json,"
            " files_changed, insertions, deletions, agent_config_paths_json,"
            " status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'sb/x', ?, ?, ?, 'refs/switchboard/target/main',"
            " ?, ?, ?, 41, 2, ?, 'frozen', ?, ?)",
            cid, wf, freeze, n, _sha(f"{cid}-head"), _sha(f"{cid}-tree"),
            _sha(f"{self.prefix}-start"), _sha(f"{self.prefix}-start"),
            json.dumps(changed), len(changed), json.dumps(agent_config), AT, AT,
        )  # fmt: skip
        self.ex("UPDATE workflow_steps SET candidate_id = ? WHERE id = ?", cid, freeze)
        return cid

    def validation(self, cand: str, step: str, failed: bool) -> None:
        vid = f"va_{cand}"
        self.ex("UPDATE workflow_steps SET candidate_id = ? WHERE id = ?", cand, step)
        self.ex(
            "INSERT INTO validations (id, candidate_id, attempt, status,"
            " config_digest, evidence_digest, started_at, finished_at)"
            " VALUES (?, ?, 1, ?, ?, ?, ?, ?)",
            vid, cand, "failed" if failed else "passed", _digest("config"),
            None if failed else _digest(vid), AT, AT,
        )  # fmt: skip
        commands = [
            ("lint", ["uv", "run", "ruff", "check", "."], False, "All checks passed!"),
            (
                "tests",
                ["uv", "run", "pytest", "-q", f"tests/{LONG_PATH}"],
                failed,
                LONG_TAIL if failed else "12 passed",
            ),
        ]
        for seq, (name, argv, bad, tail) in enumerate(commands, start=1):
            self.ex(
                "INSERT INTO validation_receipts (id, validation_id, seq, name,"
                " argv_json, cwd, required, network, status, exit_code, timed_out,"
                " duration_ms, output_sha256, output_bytes, output_tail,"
                " receipt_sha256, started_at, finished_at)"
                " VALUES (?, ?, ?, ?, ?, '.', 1, 0, ?, ?, 0, 1200, ?, ?, ?, ?, ?, ?)",
                f"rc_{vid}_{seq}", vid, seq, name, json.dumps(argv),
                "failed" if bad else "passed", 1 if bad else 0,
                hashlib.sha256(tail.encode()).hexdigest(), len(tail), tail,
                hashlib.sha256(f"{vid}{seq}".encode()).hexdigest(), AT, AT,
            )  # fmt: skip

    def verdict(self, cand: str, step: str, approved: bool) -> None:
        self.ex("UPDATE workflow_steps SET candidate_id = ? WHERE id = ?", cand, step)
        packets = (
            []
            if approved
            else [
                {
                    "id": "P1",
                    "severity": "Important",
                    "file": LONG_PATH,
                    "line_start": 41,
                    "line_end": 58,
                    "regression_of": None,
                    "evidence": "The handler returns 500 when "
                    + "the-store-is-empty" * 8,
                    "acceptance_criterion": "GET /health returns 200",
                    "required_correction": "Return 200 with an empty body.",
                    "required_tests": ["test_health_empty_store"],
                    "summary_plain": "The health check fails while the store is empty.",
                }
            ]
        )
        summary = "Approved." if approved else "One problem left."
        body = {"verdict": "approved" if approved else "corrections_required"}
        out = self.output(step, "verdict", {**body, "summary_plain": summary})
        self.ex(
            "INSERT INTO verdicts (id, candidate_id, step_id, output_id, runtime,"
            " account, persona_id, verdict, reviewed_sha, base_sha, evidence_digest,"
            " status, packets_json, summary_plain, created_at)"
            " VALUES (?, ?, ?, ?, 'codex', 'codex-reviewer-account', ?, ?, ?, ?, ?,"
            " 'accepted', ?, ?, ?)",
            f"vd_{step}", cand, step, out, _personas(self.core).get("review"),
            body["verdict"], _sha(f"{cand}-head"), _sha(f"{self.prefix}-start"),
            _digest(f"va_{cand}"), json.dumps(packets), summary, AT,
        )  # fmt: skip


def seed(core: Core) -> dict[str, str]:
    """Write both deliveries; returns {"delivered": task id, "gate": task id}."""
    shipped = create_history_task(core, 
        "Ship the health endpoint", "app", body="**You** (web): add GET /health",
    )  # fmt: skip
    gated = create_history_task(core, 
        "Plan the export", "app", body="**You** (web): add a CSV export",
    )  # fmt: skip
    with core.tx():
        core.conn.execute(
            "UPDATE tasks SET status = 'done' WHERE id = ?", (shipped.id,)
        )
        core.conn.execute(
            "UPDATE tasks SET status = 'active' WHERE id = ?", (gated.id,)
        )
        r = _Rows(core, "ship")
        wf = r.workflow(shipped.id, "delivered", cycles=2)
        plan = r.step(wf, "plan", "succeeded")
        plan_out = r.output(
            plan, "plan", {"summary_plain": "Add GET /health"}, "# Health\n", version=1
        )
        r.ex("UPDATE workflows SET approved_plan_id = ? WHERE id = ?", plan_out, wf)
        r.step(wf, "plan_gate", "succeeded")
        last = None
        for n, purpose in enumerate(("initial", "correction", "correction"), start=1):
            build = r.step(wf, "build", "succeeded", purpose)
            r.output(build, "build", {
                "summary_plain": f"Build {n}: the handler in {LONG_PATH}.",
                "addressed": [] if n < 3 else [
                    {"packet_id": "P1", "status": "fixed", "note": "empty store"}
                ],
                "blockers": [], "tests_run": [],
            })  # fmt: skip
            freeze = r.step(wf, "freeze", "succeeded")
            cand = r.candidate(
                wf, freeze, n, [".claude/settings.json"] if n == 3 else []
            )
            validate = r.step(wf, "validate", "failed" if n == 1 else "succeeded")
            r.validation(cand, validate, failed=n == 1)
            if n > 1:
                r.verdict(cand, r.step(wf, "review", "succeeded"), approved=n == 3)
            last = cand
        r.step(wf, "publish", "succeeded")
        for kind, receipt in (
            ("push", {"sha": _sha(f"{last}-head")}),
            ("pr", {
                "number": 1, "url": f"https://github.com/{SLUG}/pull/1",
                "draft": True, "not_approved": False, "adopted": False,
                "head_sha": _sha(f"{last}-head"),
            }),
        ):  # fmt: skip
            r.ex(
                "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind,"
                " op_key, state, attempts, request_json, receipt_json, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, 'succeeded', 1, '{}', ?, ?, ?)",
                f"op_{kind}", wf, last, kind, f"{wf}:{kind}", json.dumps(receipt),
                AT, AT,
            )  # fmt: skip

        g = _Rows(core, "gate")
        gwf = g.workflow(gated.id, "waiting_operator", cycles=0)
        gplan = g.step(gwf, "plan", "succeeded")
        gout = g.output(
            gplan, "plan",
            {"summary_plain": "Add a CSV export", "acceptance_criteria": ["a CSV"],
             "risks": []},
            PLAN_TEXT, version=1,
        )  # fmt: skip
        gate = g.step(gwf, "plan_gate", "running")
        g.ex(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
            " body_json, status, created_at) VALUES (?, ?, ?, 'approval', ?,"
            " 'pending', ?)",
            "q_gate_e2e", gwf, gate,
            json.dumps({
                "gate": "plan", "plan_output_id": gout, "version": 1,
                "summary_plain": "Add a CSV export",
                "actions": ["approve", "request_changes", "cancel"],
            }),
            AT,
        )  # fmt: skip
    return {"delivered": shipped.id, "gate": gated.id}
