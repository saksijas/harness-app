"""075d: jam publish and refresh as jobs (slow_calls_as_jobs on), end to end.

Ways it can fail: the endpoint answers inline with the flag on; the job
finishes with something other than the inline answer; a refusal (a secret in
the draft) loses its 409 detail; refresh as a job moves nothing.
"""

import json

from switchboard.security.published import canaries
from tests.e2e.jam_harness import JamWorld


def output(kind, title, md):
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


def distilled(w, j, md, title="Queue priorities"):
    r = w.api("POST", f"/api/jams/{j}/distil", json={"kind": "spec"})
    assert r.status_code == 202, r.text
    w.reply(j, output("spec", title, md))
    return w.detail(j)["outputs"][-1]


def job_of(w, response):
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]

    def done():
        got = w.api("GET", f"/api/jobs/{job_id}").json()
        return got if got["status"] in ("done", "failed") else None

    return w.wait(done, f"job {job_id}")


def test_publish_and_refresh_as_jobs(tmp_path, monkeypatch):
    w = JamWorld(tmp_path, monkeypatch)
    w.start()
    j = w.jam("Priorities")
    w.say(j, "Should the queue have priorities?")
    w.reply(j, "Two levels would do.")
    spec = distilled(w, j, "# Queue priorities\n\nv1\n")
    leak = distilled(w, j, f"# Leaky\n\ntoken: {canaries()[0]}\n", "Leaky")
    w.manager.config.settings.slow_calls_as_jobs = True

    r = w.api(
        "POST",
        f"/api/jams/{j}/outputs/{spec['output_id']}/publish",
        json={"version": 1},
    )
    got = job_of(w, r)
    assert got["status"] == "done" and got["kind"] == "jam.publish"
    assert got["result"]["status"] == "published" and got["result"]["pr_url"]

    r = w.api(
        "POST",
        f"/api/jams/{j}/outputs/{leak['output_id']}/publish",
        json={"version": 1},
    )
    got = job_of(w, r)
    assert got["status"] == "failed"
    assert got["result"]["status"] == 409
    assert "pre-PR scan" in got["error"]
    assert canaries()[0] not in json.dumps(got)

    got = job_of(w, w.api("POST", f"/api/jams/{j}/refresh"))
    assert got["status"] == "done" and got["kind"] == "jam.refresh"
    assert got["result"]["jam_id"] == j

    # unknown jam: a plain 404, no job
    assert w.api("POST", "/api/jams/jam_nope/refresh").status_code == 404
