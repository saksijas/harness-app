from unittest.mock import Mock

from hermes_orchestrator.remote.views import (
    REDACTED_PLACEHOLDER,
    ProjectionViewService,
)


def test_owner_role_uses_the_free_text_redaction_guard() -> None:
    audit = Mock()
    service = ProjectionViewService(Mock(), audit)

    rendered = service._guard("projection_task", "owner_role", "token=abc123DEF")

    assert rendered == REDACTED_PLACEHOLDER
    event = audit.append.call_args.args[0]
    assert event.event_type == "redaction_applied"
    assert event.payload["field"] == "owner_role"
