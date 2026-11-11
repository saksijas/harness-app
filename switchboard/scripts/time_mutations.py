"""075d: how long do the web API's mutations take? (p50 and p95, in ms)

Runs against the E2E world (the real daemon in-process: a throwaway state
dir, a bare "GitHub" remote and the fake gh, the fake runtime), so it times
Switchboard's own work plus the real git calls, not a live model, GitHub or
crew. Run (from switchboard/):

    PYTHONPATH=. uv run pytest scripts/time_mutations.py -s -q

Rows with `n/a` need a world this one does not build (crew, helpers, improve,
mcp-installs, the self-restart); the spec note classifies those by what they
call. Output is one table, `endpoint  n  p50  p95`.
"""

import json
import statistics
import time
from typing import Any

from tests.e2e.jam_harness import JamWorld

N = 12


def draft(kind: str, title: str, md: str) -> str:
    body = json.dumps(
        {
            "schema": "switchboard.jam_output/1",
            "kind": kind,
            "title": title,
            "slug": title.lower().replace(" ", "-"),
            "markdown": md,
        }
    )
    return f"```json\n{body}\n```"


def timed(w: JamWorld, make: Any, want: set[int]) -> list[float]:
    out = []
    for i in range(N):
        method, path, body = make(i)
        t0 = time.perf_counter()
        r = w.api(method, path, json=body)
        out.append((time.perf_counter() - t0) * 1000)
        assert r.status_code in want, (method, path, r.status_code, r.text)
    return out


def row(name: str, ms: list[float] | None) -> str:
    if not ms:
        return f"{name:<46} {'-':>3} {'n/a':>8} {'n/a':>8}"
    ms = sorted(ms)
    p95 = ms[min(len(ms) - 1, int(0.95 * len(ms)))]
    return f"{name:<46} {len(ms):>3} {statistics.median(ms):>8.1f} {p95:>8.1f}"


def test_time_mutations(tmp_path, monkeypatch):
    w = JamWorld(tmp_path, monkeypatch)
    w.start()
    rows: list[str] = []
    rows.append(
        row("POST /api/tasks",
            timed(w, lambda i: ("POST", "/api/tasks",
                  {"repo": "app", "title": f"t{i}", "body": "x"}), {201}))
    )  # fmt: skip
    j = w.jam("Timing")
    rows.append(
        row("POST /api/jams",
            timed(w, lambda i: ("POST", "/api/jams", {"repo": "app"}), {201}))
    )  # fmt: skip
    w.say(j, "Hello?")
    w.reply(j, "Hi.")
    rows.append(
        row("POST /api/jams/{id}/refresh",
            timed(w, lambda i: ("POST", f"/api/jams/{j}/refresh", None), {200}))
    )  # fmt: skip
    r = w.api("POST", f"/api/jams/{j}/distil", json={"kind": "spec"})
    assert r.status_code == 202
    w.reply(j, draft("spec", "Timing spec", "# Timing spec\n\nv1\n"))
    out = w.detail(j)["outputs"][-1]["output_id"]
    rows.append(
        row("POST /api/jams/{id}/outputs/{o}/publish",
            timed(w, lambda i: ("POST", f"/api/jams/{j}/outputs/{out}/publish",
                  {"version": 1}), {200}))
    )  # fmt: skip
    rows.append(
        row("POST /api/jams/{id}/outputs/{o}/send",
            timed(w, lambda i: ("POST", f"/api/jams/{j}/outputs/{out}/send",
                  {"version": 1}), {200}))
    )  # fmt: skip
    for name in (
        "POST /api/admin/restart",
        "POST /api/crew/{action}",
        "POST /api/mcp-installs/{id}/approve|retry",
        "POST /api/helpers/{id}/start|dismiss",
        "POST /api/improve/findings/{id}/start",
    ):
        rows.append(row(name, None))
    print("\n" + f"{'endpoint':<46} {'n':>3} {'p50 ms':>8} {'p95 ms':>8}")
    print("\n".join(rows))
