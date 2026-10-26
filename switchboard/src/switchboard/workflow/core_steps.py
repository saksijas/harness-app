"""What is left of Deliver's Core steps (M4 Task 14) after B replaced it
(031 Task 14): the reads other modules still use.

- `allowed_by`: the operator's Allow of a candidate's agent-configuration
  change (the stuck-blocker and budget-cap questions read it);
- `open_config_errors` and `config_error_open`: the pending config-error
  questions (doctor reads them; Pair Task 18).

The freeze and validate steps, the verdict acceptor, the returns to the
builder and their recovery went with Deliver.
"""

import json
import logging
from typing import Any

from switchboard.core.service import Core
from switchboard.workflow.records import Candidate

log = logging.getLogger(__name__)


def allowed_by(core: Core, candidate: Candidate) -> str | None:
    """The id of an answered agent-config question about exactly this
    candidate whose answer was `allow` (the newest), or None. M4 Wave 3
    review A (M4): only the operator's answer counts, never the
    orchestrator's."""
    rows = core.conn.execute(
        "SELECT id, body_json, answer_json, answered_by FROM workflow_questions"
        " WHERE workflow_id = ? AND kind = 'approval' AND status = 'answered'"
        " ORDER BY created_at DESC, rowid DESC",
        (candidate.workflow_id,),
    ).fetchall()
    for row in rows:
        body = json.loads(row["body_json"])
        answer = json.loads(row["answer_json"] or "{}")
        if (
            body.get("gate") == "agent_config"
            and body.get("candidate_id") == candidate.id
            and answer.get("action") == "allow"
            and row["answered_by"] != "orchestrator"
        ):
            return str(row["id"])
    return None


# Pair Task 18 (ruling F11): the one open config error per key, and the
# deliveries waiting on it.
WAITING_CONFIG = "waiting_config"  # the stage reason of a waiting delivery


def config_error_open(core: Core, key: Any) -> bool:
    """A `config_error` failure question with this key is pending."""
    if not isinstance(key, str) or not key:
        return False
    row = core.conn.execute(
        "SELECT 1 FROM workflow_questions WHERE status = 'pending'"
        " AND kind = 'failure'"
        " AND json_extract(body_json, '$.error_kind') = 'config_error'"
        " AND json_extract(body_json, '$.config_key') = ?",
        (key,),
    ).fetchone()
    return row is not None


def open_config_errors(conn: Any) -> list[tuple[str, str]]:
    """(key, plain text) of every pending config error, oldest first, from
    `conn` (Core's, or doctor's read-only one; rows by column name)."""
    rows = conn.execute(
        "SELECT json_extract(body_json, '$.config_key') AS key,"
        " json_extract(body_json, '$.detail') AS text FROM workflow_questions"
        " WHERE status = 'pending' AND kind = 'failure'"
        " AND json_extract(body_json, '$.error_kind') = 'config_error'"
        " ORDER BY created_at, rowid"
    ).fetchall()
    return [(str(r["key"]), str(r["text"])) for r in rows]


# end Pair Task 18
