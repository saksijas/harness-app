"""016 salvage (Harness `plain_text.hygiene`): a composed task's PR body is
rewritten into plain language before it reaches GitHub, end to end.

The orchestrator writes the body for people outside Switchboard. Core runs
it through `workflow.plain_text.hygiene` in `publish.open_pr`, the one path
every composed PR (the orchestrator's `open_pr` and 013's plan tasks) takes.

The ways it can fail, written down before the code:

1. The body on GitHub is the orchestrator's text: "per Linear", "this
   thread", a bare task id or a bare ticket id reach the PR unchanged.
2. A reference the reader copies or clicks is altered: a fenced block (or
   an unterminated one, to the end), inline code, a URL, `path:line`.
3. A standards name (`UTF-8`, `SHA-256`, `RFC-9110`) is glossed as a ticket.
4. It is not idempotent: a second pass glosses again, or a second mention of
   the same id is glossed too.
5. Case is lost: "Per Linear" at a sentence start comes out lower-case.

`test_open_pr_body_is_plain` writes `pr_hygiene.e2e.json`.
"""

import json
import os
from pathlib import Path

import pytest

from switchboard.workflow.plain_text import hygiene
from tests.e2e.compose_harness import ComposeWorld, approved_task, outcome

ARTIFACT = Path(__file__).parent / "artifacts" / "pr_hygiene.e2e.json"

BODY = """Per Linear, ENG-42 asked for a login.
As noted in Linear, the builder
t_0123456789ab did it; see this thread. ENG-42 stays open.
Strings are UTF-8 and hashed with SHA-256 (RFC-9110 headers).

Run `per Linear ENG-1` or see https://example.com/per-Linear/ENG-2 and
app/login.py:12.

```
per Linear ENG-5 t_0123456789ab
```

~~~
this thread
"""

PLAIN = """Per the project tracker, ENG-42 (an internal work item) asked for a login.
As recorded in the project tracker, the builder
t_0123456789ab (a Switchboard task) did it; see this discussion. ENG-42 stays open.
Strings are UTF-8 and hashed with SHA-256 (RFC-9110 headers).

Run `per Linear ENG-1` or see https://example.com/per-Linear/ENG-2 and
app/login.py:12.

```
per Linear ENG-5 t_0123456789ab
```

~~~
this thread
"""


def test_hygiene_rules() -> None:
    assert hygiene(BODY) == PLAIN  # 1, 2, 3, 5
    assert hygiene(PLAIN) == PLAIN  # 4
    assert hygiene("") == ""
    assert hygiene("in this thread") == "in this discussion"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def test_open_pr_body_is_plain(w) -> None:
    a = w.agents
    t, agent = approved_task(w, a)
    a.commit(agent, {"app/login.py": "def login():\n    return True\n"})
    w.brain_task_wake(
        t,
        calls=[
            ("push_branch", {"task": t, "agent_id": agent}),
            ("open_pr", {"task": t, "title": "Login", "body": BODY}),
        ],
    )
    opened = outcome(w.brain_calls[-1])
    assert not opened.refused, opened
    pr = w.prs()[-1]
    assert pr["body"] == PLAIN
    rendered = json.dumps({"body": pr["body"].splitlines()}, indent=2) + "\n"
    rendered = rendered.replace(t, "<task>")
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1" or not ARTIFACT.exists():
        ARTIFACT.write_text(rendered)
    assert json.loads(ARTIFACT.read_text()) == json.loads(rendered), (
        "artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    )
