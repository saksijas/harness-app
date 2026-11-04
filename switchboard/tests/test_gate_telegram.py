"""034 Task 4: Telegram `/gate` (spec 2026-11-03-034).

Failure modes, written before the code (AGENTS.md):
1. `/gate` shows something else than `gate.text` (the CLI's form);
2. `/gate <id> pass <link> <note>` records with the wrong check, link,
   note, `by` or `via`; ids are case-sensitive;
3. a refused record (no link on a pass, unknown check, bad result) writes a
   row or replies without the reason;
4. `/gate` is missing from the help.
"""

import pytest

from switchboard.channels.telegram import HELP
from switchboard.core import gate
from tests.telegram_fakes import CHAT, make_env

PR = "https://github.com/octo/app/pull/7"


@pytest.fixture
def env(tmp_path, config):
    return make_env(tmp_path, config)


async def say(env, text, uid=1):
    msg = {"message_id": 5 + uid, "chat": {"id": CHAT, "type": "private"},
           "from": {"id": CHAT}, "text": text}  # fmt: skip
    env.api.sent.clear()
    await env.channel.handle_update({"update_id": uid, "message": msg})
    await env.channel.flush()
    [sent] = env.api.sent
    return sent["text"]


def rows(env):
    return env.core.conn.execute("SELECT * FROM gate_results").fetchall()


async def test_gate_lists_the_checklist(env):
    text = await say(env, "/gate")
    assert text.startswith(gate.text(env.core))
    assert "Gate 0/8 (not passed)" in text
    assert gate.RECORD_HINT in text


async def test_gate_records_a_result(env):
    text = await say(env, f"/gate l3-030 pass {PR} no compact in 2 h")
    assert text.startswith("Recorded L3-030: pass")
    assert "Gate 1/8" in text
    [r] = rows(env)
    assert (r["check_id"], r["result"], r["evidence_url"], r["note"]) == (
        "L3-030",
        "pass",
        PR,
        "no compact in 2 h",
    )
    assert (r["by"], r["via"]) == ("operator", "telegram")
    await say(env, "/gate G1 fail jam did not resume", uid=2)
    r = rows(env)[-1]
    assert (r["result"], r["evidence_url"], r["note"]) == (
        "fail",
        None,
        "jam did not resume",
    )


@pytest.mark.parametrize(
    "text, why",
    [
        ("/gate G1 pass", "evidence link"),
        ("/gate G9 pass " + PR, "unknown check"),
        ("/gate G1 maybe", "pass or fail"),
    ],
)
async def test_refusals_say_why(env, text, why):
    reply = await say(env, text)
    assert why in reply and gate.RECORD_HINT in reply
    assert rows(env) == []


def test_help_names_gate():
    assert "/gate" in HELP
