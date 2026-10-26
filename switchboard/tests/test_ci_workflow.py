"""The GitHub Actions workflow (.github/workflows/ci.yml) against the checkout.

CI is the full gate, but it runs only when started by hand
(`workflow_dispatch`, `gh workflow run ci`): the pull_request and push triggers
are off by the operator's choice. What it runs must still not drift from what
exists: the pytest shards stay in step with `testsel shard --total`, every
`web-ui/playwright*.config.ts` on disk is in a Playwright group, the real-Chrome
test is deselected, lockfiles are frozen, caches are on, every job has a
timeout, and nothing is retried or allowed to fail.
"""

import re
from pathlib import Path
from typing import Any

import yaml

PROJECT = Path(__file__).resolve().parents[1]  # switchboard/
WORKFLOW = PROJECT.parent / ".github" / "workflows" / "ci.yml"


def load() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text())


def runs(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def uses(job: dict[str, Any], action: str) -> list[dict[str, Any]]:
    return [s for s in job["steps"] if s.get("uses", "").startswith(action + "@")]


def walk(node: Any):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


def test_triggers_concurrency_and_permissions() -> None:
    wf = load()
    on = wf.get("on", wf.get(True))  # YAML 1.1 reads a bare `on` as true
    assert "pull_request" not in on and "push" not in on, (
        "CI is manual-only by the operator's choice (t_c3bdd399a743)"
    )
    assert set(on) == {"workflow_dispatch"}
    assert wf["concurrency"]["cancel-in-progress"] is True
    assert "github.ref" in wf["concurrency"]["group"]
    assert wf["permissions"] == {"contents": "read"}
    assert wf["defaults"]["run"]["working-directory"] == "switchboard"


def test_every_job_is_linux_with_a_timeout() -> None:
    jobs = load()["jobs"]
    assert {"ruff", "pytest", "web", "playwright"} <= set(jobs)
    for name, job in jobs.items():
        assert job["runs-on"] == "ubuntu-latest", name
        assert 0 < job["timeout-minutes"] <= 20, name


def test_pytest_shards_match_the_shard_command() -> None:
    job = load()["jobs"]["pytest"]
    shards = job["strategy"]["matrix"]["shard"]
    assert job["strategy"]["fail-fast"] is False
    assert shards == list(range(1, len(shards) + 1))
    text = runs(job)
    total = re.search(
        r"python -m switchboard\.devtools\.testsel shard "
        r"--index \$\{\{ matrix\.shard \}\} --total (\d+)",
        text,
    )
    assert total and int(total.group(1)) == len(shards)
    assert "--deselect tests/test_mockup_render_chrome.py::test_a_real_browser" in text
    # The report goes outside the checkout, or the porcelain check would see it.
    assert '--junitxml="$RUNNER_TEMP/junit-${{ matrix.shard }}.xml"' in text
    assert "changes=$(git status --porcelain)\n" in text
    assert "uv sync --locked" in text


def test_every_playwright_config_is_in_a_group() -> None:
    jobs = load()["jobs"]
    job = jobs["playwright"]
    assert job["needs"] == "web" or "web" in job["needs"]
    groups = job["strategy"]["matrix"]["include"]
    listed = [c for g in groups for c in g["configs"].split()]
    on_disk = sorted(p.name for p in (PROJECT / "web-ui").glob("playwright*.config.ts"))
    assert sorted(listed) == on_disk, "a Playwright config is missing from CI"
    assert len(listed) == len(set(listed))
    assert job["strategy"]["fail-fast"] is False
    text = runs(job)
    assert "${{ matrix.configs }}" in text
    assert 'pnpm exec playwright test -c "$c" || rc=1' in text
    # Only the screenshots (committed, never compared) may change.
    assert "git status --porcelain -- . ':!web-ui/e2e/screens'" in text
    assert "pnpm install --frozen-lockfile" in text
    assert "uv sync --locked" in text


def test_ruff_and_web_checks() -> None:
    jobs = load()["jobs"]
    assert "uv run ruff check ." in runs(jobs["ruff"])
    web = runs(jobs["web"])
    for command in (
        "pnpm install --frozen-lockfile",
        "pnpm exec tsc --noEmit",
        "pnpm exec vitest run",
        "pnpm run build",
    ):
        assert command in web, command


def test_caches_are_on() -> None:
    jobs = load()["jobs"]
    for name, job in jobs.items():
        for step in uses(job, "astral-sh/setup-uv"):
            assert step["with"]["enable-cache"] is True, name
            assert step["with"]["cache-dependency-glob"] == "switchboard/uv.lock"
        for step in uses(job, "actions/setup-node"):
            assert step["with"]["cache"] == "pnpm", name
            assert (
                step["with"]["cache-dependency-path"]
                == "switchboard/web-ui/pnpm-lock.yaml"
            )
    for name in ("ruff", "pytest", "playwright"):
        assert uses(jobs[name], "astral-sh/setup-uv"), name
    for name in ("web", "playwright"):
        assert uses(jobs[name], "actions/setup-node"), name
        assert uses(jobs[name], "pnpm/action-setup"), name


def test_nothing_is_retried_or_allowed_to_fail() -> None:
    wf = load()
    assert not [k for k, _ in walk(wf) if k == "continue-on-error"]
    for name, job in wf["jobs"].items():
        for step in job["steps"]:
            assert "retry" not in step.get("uses", "").lower(), (name, step)
            run = step.get("run", "")
            for flag in ("--retries", "--reruns", "--last-failed", "--lf "):
                assert flag not in run, (name, flag)
