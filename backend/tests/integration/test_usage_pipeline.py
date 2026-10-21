"""Public Lambda boundaries exercised against real DBs and HTTP sink faults."""

import json
from datetime import timedelta

import httpx
import pytest

from llm_gateway import reconcile, relay, worker
from llm_gateway.dsql import StorageConflictError
from llm_gateway.dsql_models import AuditEvent
from llm_gateway.events import Transition
from tests.integration import dsql_fixture, gateway_fixture, pipeline_fixture
from tests.integration.pipeline_fixture import Pipeline, queue, stream

database_url = dsql_fixture.database_url
connection = dsql_fixture.connection
database_endpoint = gateway_fixture.database_endpoint
pipeline = pipeline_fixture.pipeline
owner_http = pipeline_fixture.owner_http


def test_replay_revision_out_of_order(pipeline: Pipeline) -> None:
    # Given: durable three-revision ledger history and an already terminal attempt.
    _, ledger, wire, connection, reserve, _, now = pipeline
    first = reserve()
    second = ledger.transition(first.attempt_id, Transition(status="dispatched"), now)
    third = ledger.transition(
        first.attempt_id, Transition(status="settled", known_cost=30), now
    )
    for event in (first, second, third):
        assert relay.handler(stream(event), None) == {"batchItemFailures": []}
    # When: newest first, duplicate and older messages reach the public worker.
    result = worker.handler(queue(third, *([first, third, second] * 10)), None)
    # Then: one latest SQL row, deterministic archive history and exact used amount.
    assert result == {"batchItemFailures": []}
    assert connection.execute(
        "SELECT revision,known_cost FROM usage_events"
    ).fetchall() == [(3, 30)]
    assert len(wire.objects) == 3
    assert all(key.startswith("terminal/") for key in wire.objects)
    assert all("prompt" not in body.decode() for body in wire.objects.values())


@pytest.mark.parametrize("failure", ["put", "copy", "delete"])
def test_crash_between_sinks_replay(pipeline: Pipeline, failure: str) -> None:
    # Given: SQL can commit but an HTTP archive operation fails.
    _, ledger, wire, connection, reserve, _, now = pipeline
    first = reserve()
    event = ledger.transition(first.attempt_id, Transition(status="released"), now)
    relay.handler(stream(event), None)
    wire.fail = failure
    assert worker.handler(queue(event), None) == {
        "batchItemFailures": [{"itemIdentifier": event.event_id}]
    }
    assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (1,)
    wire.fail = ""
    # When: SQS redelivers after the failed sink recovers.
    result = worker.handler(queue(event), None)
    # Then: ack only after both sinks and move complete; no duplicate charge or archive.
    assert result == {"batchItemFailures": []}
    assert len(wire.objects) == 1
    assert next(iter(wire.objects)).startswith("terminal/")


def test_pending_failed_send_recovery(pipeline: Pipeline) -> None:
    # Given: an actual SQS HTTP failure leaves the source pending.
    fixture, _, wire, _, reserve, _, _ = pipeline
    event = reserve()
    wire.fail = "send"
    assert relay.handler(stream(event), None)["batchItemFailures"]
    row = fixture.ledger.get_item(Key={"pk": "OUTBOX#" + event.event_id, "sk": "META"})[
        "Item"
    ]
    assert row["status"] == "PENDING"
    assert "ttlEpochSeconds" not in row
    wire.fail = ""
    # When: the scheduled public recovery handler runs.
    reconcile.handler({}, None)
    # Then: the original immutable body is sent and the pending index disappears.
    row = fixture.ledger.get_item(Key={"pk": "OUTBOX#" + event.event_id, "sk": "META"})[
        "Item"
    ]
    assert row["status"] == "DELIVERED"
    assert "pendingPk" not in row
    assert len(wire.messages) == 1


def test_stale_unknown_and_reserved_release_retention(pipeline: Pipeline) -> None:
    # Given: reserved and dispatched attempts exceeded the complete 960s lease.
    fixture, ledger, wire, _, reserve, _, now = pipeline
    reserved = reserve("reserved", age=961)
    dispatched = reserve("dispatched", age=961)
    ledger.transition(
        dispatched.attempt_id,
        Transition(status="dispatched"),
        now - timedelta(seconds=960),
    )
    # When: recovery runs twice.
    reconcile.handler({}, None)
    reconcile.handler({}, None)
    # Then: reserved releases once; unknown retains its reservation indefinitely.
    assert ledger.read(reserved.attempt_id).status == "released"
    assert ledger.read(dispatched.attempt_id).status == "unknown"
    assert ledger.read(dispatched.attempt_id).known_cost is None
    rows = {
        row["pk"]: row
        for row in fixture.ledger.scan()["Items"]
        if row["pk"].startswith("ATTEMPT#")
    }
    assert "ttlEpochSeconds" not in rows["ATTEMPT#dispatched"]
    assert (
        int(rows["ATTEMPT#reserved"]["ttlEpochSeconds"])
        >= int(now.timestamp()) + 90 * 86400 - 1
    )
    assert worker.handler(queue(ledger.read(dispatched.attempt_id)), None) == {
        "batchItemFailures": []
    }
    assert all(key.startswith("unresolved/") for key in wire.objects)


def test_malformed_partial_batch_and_payload_conflict(pipeline: Pipeline) -> None:
    # Given: malformed raw-content injection and a forged same revision delivery.
    _, _, wire, connection, reserve, _, _ = pipeline
    event = reserve()
    batch = queue(event)
    batch["Records"].extend(
        [
            {
                "messageId": "raw",
                "body": event.model_dump_json()[:-1] + ',"prompt":"private"}',
            },
            {
                "messageId": "forged",
                "body": event.model_copy(
                    update={"reserved_cost": 999}
                ).model_dump_json(),
            },
        ]
    )
    # When: records share a public batch with a valid neighbor.
    result = worker.handler(batch, None)
    # Then: only valid metadata reaches sinks and only invalid items retry.
    assert result == {
        "batchItemFailures": [{"itemIdentifier": "raw"}, {"itemIdentifier": "forged"}]
    }
    assert connection.execute("SELECT reserved_cost FROM usage_events").fetchone() == (
        100,
    )
    assert len(wire.objects) == 1


def test_missing_attempt_preserves_unresolved_archive(pipeline: Pipeline) -> None:
    # Given: an old pending event outlives its authoritative attempt.
    fixture, _, wire, connection, reserve, _, _ = pipeline
    event = reserve()
    fixture.ledger.delete_item(Key={"pk": "ATTEMPT#" + event.attempt_id, "sk": "META"})
    # When: the original event is recovered.
    result = worker.handler(queue(event), None)
    # Then: no terminal inference, archive expiration or success acknowledgement.
    assert result["batchItemFailures"] == [{"itemIdentifier": event.event_id}]
    assert all(key.startswith("unresolved/") for key in wire.objects)
    assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (0,)


def test_owner_resolve_audit_once(pipeline: Pipeline, owner_http: httpx.Client) -> None:
    # Given: actual unknown reservation previously archived without expiration.
    fixture, ledger, wire, connection, reserve, _, now = pipeline
    event = reserve()
    ledger.transition(event.attempt_id, Transition(status="dispatched"), now)
    unknown = ledger.transition(event.attempt_id, Transition(status="unknown"), now)
    assert worker.handler(queue(unknown), None) == {"batchItemFailures": []}
    body = {
        "knownCost": 25,
        "expectedRevision": unknown.revision,
        "reason": "verified synthetic charge",
        "evidenceReference": "fixture-receipt",
    }
    path = f"/admin/organizations/fixture/attempts/{event.attempt_id}/resolve"
    # When: the owner resolves through actual localhost HTTP and repeats its command.
    assert owner_http.post(path, json=body).status_code == 200
    assert owner_http.post(path, json=body).status_code == 409
    reconcile.handler({}, None)
    delivered = [json.loads(message) for message in wire.messages]
    audits = [
        AuditEvent.model_validate(value) for value in delivered if "action" in value
    ]
    terminal = ledger.read(event.attempt_id)
    result = worker.handler(queue(terminal, *audits, terminal, *audits), None)
    # Then: one adjustment, one audit, and all prior archives are terminal.
    assert result == {"batchItemFailures": []}
    assert len(audits) == 1
    assert connection.execute("SELECT count(*) FROM audit_events").fetchone() == (1,)
    assert connection.execute("SELECT known_cost FROM usage_events").fetchone() == (25,)
    budgets = [
        row for row in fixture.ledger.scan()["Items"] if row["sk"].startswith("BUDGET#")
    ]
    assert {row["sk"].split("#")[1] for row in budgets} == {
        "organization",
        "team",
        "key",
        "account",
    }
    assert all(row["used"] == 25 and row["reserved"] == 0 for row in budgets)
    assert not any(key.startswith("unresolved/") for key in wire.objects)


def test_poison_pending_does_not_starve_valid_delivery(pipeline: Pipeline) -> None:
    # Given: an invalid durable payload sorts before valid pending metadata.
    fixture, _, wire, _, reserve, _, _ = pipeline
    poisoned = reserve("poison")
    valid = reserve("valid")
    fixture.ledger.update_item(
        Key={"pk": "OUTBOX#" + poisoned.event_id, "sk": "META"},
        UpdateExpression="SET payload=:bad",
        ExpressionAttributeValues={":bad": "{}"},
    )
    # When: scheduled recovery scans both pending entries.
    with pytest.raises(StorageConflictError, match="retry"):
        reconcile.handler({}, None)
    # Then: the poison remains pending while its valid neighbor is delivered.
    assert [json.loads(body)["eventId"] for body in wire.messages] == [valid.event_id]
    row = fixture.ledger.get_item(
        Key={"pk": "OUTBOX#" + poisoned.event_id, "sk": "META"}
    )["Item"]
    assert row["status"] == "PENDING"
    assert "ttlEpochSeconds" not in row
