from collections.abc import Mapping
from typing import Any

from switchboard.core.models import Question


def form_to_answer(question: Question, form: Mapping[str, str]) -> dict[str, Any]:
    if question.kind in ("permission", "approval"):
        return {
            "allow": form.get("decision") == "allow",
            "message": form.get("message", ""),
        }
    if question.kind == "failure":
        return {"action": form.get("action", "")}  # missing: rejected, not "stop"
    answers: dict[str, str] = {}
    for i, q in enumerate(question.body.get("questions", [])):
        other = form.get(f"q{i}_other", "").strip()
        answers[q["question"]] = other or form.get(f"q{i}", "")
    return {"answers": answers}
