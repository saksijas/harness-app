"""047 Task 4: reading a distil reply (switchboard/jams/distil.py, the pure
part; the turns, the retry and the versions are proven end to end in
tests/e2e/test_jam_distil.py).

Failure modes, written before the code (AGENTS.md):
1. a reply wrapped in prose or in a ```json fence is refused (agents do
   both), or the wrong object is taken when the text holds two;
2. a reply with another schema, an unknown kind, a missing field or an extra
   key is accepted;
3. the agent's title or slug reaches a path or a heading unchecked: `../`,
   control characters, 300 characters;
4. markdown over the cap is stored;
5. a revise reply that changes the kind is accepted (a spec draft would turn
   into a roadmap item).
"""

import json

import pytest

from switchboard.jams import distil


def reply(**over) -> dict:
    out = {
        "schema": "switchboard.jam_output/1",
        "kind": "spec",
        "title": "Queue priorities",
        "slug": "queue-priorities",
        "markdown": "# Queue priorities\n\nBody.",
    }
    out.update(over)
    return out


def test_reply_in_a_fence_or_after_prose():
    bare = json.dumps(reply())
    fenced = f"Here is the draft.\n\n```json\n{bare}\n```\n\nTell me what to change."
    two = f"First try: {json.dumps(reply(title='Old'))}\nFinal:\n{bare}"
    for text in (bare, fenced, two):
        got = distil.parse_output(text)
        assert (got.kind, got.title) == ("spec", "Queue priorities")


@pytest.mark.parametrize(
    "bad",
    [
        reply(schema="switchboard.plan/1"),
        reply(kind="brief"),
        {k: v for k, v in reply().items() if k != "markdown"},
        reply(extra="x"),
    ],
)
def test_wrong_schema_kind_or_fields(bad):
    with pytest.raises(ValueError):
        distil.parse_output(json.dumps(bad))


def test_no_json_at_all():
    with pytest.raises(ValueError, match="no jam_output/1"):
        distil.parse_output("I think we should add a column.")


def test_hostile_title_and_slug():
    got = distil.parse_output(
        json.dumps(
            reply(title="Pri\norities\x07 " + "x" * 300, slug="../../etc/passwd")
        )
    )
    title, slug, _ = distil.clean(got)
    assert "\n" not in title and "\x07" not in title and len(title) <= distil.TITLE_MAX
    assert slug == "etc-passwd"
    _, slug2, _ = distil.clean(
        distil.parse_output(json.dumps(reply(title="Queue", slug="!!")))
    )
    assert slug2 == "queue"  # from the title when the slug has nothing left
    _, slug3, _ = distil.clean(
        distil.parse_output(json.dumps(reply(title="", slug="")))
    )
    assert slug3 == "spec"  # the kind as the last resort


def test_markdown_over_cap_is_a_failure():
    big = distil.parse_output(
        json.dumps(reply(markdown="x" * (distil.MARKDOWN_MAX + 1)))
    )
    with pytest.raises(ValueError, match="over"):
        distil.clean(big)


def test_a_revise_must_keep_the_kind():
    got = distil.parse_output(json.dumps(reply(kind="roadmap")))
    with pytest.raises(ValueError, match="kind"):
        distil.check_kind(got, "spec")
    distil.check_kind(got, "roadmap")
