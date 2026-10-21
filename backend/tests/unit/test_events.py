from datetime import UTC, datetime

from llm_gateway.dsql_models import AuditEvent
from llm_gateway.events import outbox_put


def test_audit_outbox_retains_pending_metadata_without_ttl() -> None:
    event = AuditEvent(
        event_id="event",
        org_id="org",
        actor_user_sub="user",
        action="organization_created",
        target_id="org",
        created_at=datetime(2026, 10, 1, tzinfo=UTC),
        before=None,
        after=None,
        reason=None,
        evidence_reference=None,
    )
    put = outbox_put("ledger", event)["Put"]
    assert put["TableName"] == "ledger"
    assert put["Item"]["pendingPk"] == {"S": "PENDING"}
    assert "ttlEpochSeconds" not in put["Item"]
    assert AuditEvent.model_validate_json(put["Item"]["payload"]["S"]) == event
