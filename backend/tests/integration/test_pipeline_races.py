"""Actual concurrent sinks, exact permit ownership and delayed runtime dispatch."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Unpack

from llm_gateway import reconcile, relay, worker
from llm_gateway.events import Admission, Transition
from llm_gateway.ledger import Ledger
from tests.integration import (
    dsql_fixture,
    gateway_fixture,
    pipeline_fixture,
    test_providers,
)
from tests.integration.pipeline_fixture import Pipeline, queue, stream

if TYPE_CHECKING:
    import pytest
    from mypy_boto3_dynamodb.type_defs import (
        DeleteItemInputTypeDef,
        DeleteItemOutputTypeDef,
    )
    from qa.provider_api_stub import ProviderAPIStub

    from llm_gateway.catalog import PreparedCall
    from llm_gateway.dsql_models import UsageEvent
    from llm_gateway.entities import AuthContext
    from tests.integration.gateway_seed import GatewayFixture

database_url = dsql_fixture.database_url
connection = dsql_fixture.connection
database_endpoint = gateway_fixture.database_endpoint
pipeline = pipeline_fixture.pipeline
gateway = gateway_fixture.gateway
wire = test_providers.wire


def test_overlapping_terminal_movers_and_late_delivery(pipeline: Pipeline) -> None:
    # Given: a terminal mover is paused on the real S3 CopyObject HTTP request.
    _, ledger, wire, connection, reserve, _, now = pipeline
    first = reserve()
    terminal = ledger.transition(first.attempt_id, Transition(status="released"), now)
    relay.handler(stream(first), None)
    relay.handler(stream(terminal), None)
    wire.paused = "copy"
    with ThreadPoolExecutor(max_workers=2) as pool:
        moving = pool.submit(worker.handler, queue(terminal), None)
        assert wire.entered.wait(10)
        try:
            # When: a delayed nonterminal event writes while the move is in progress.
            assert pool.submit(worker.handler, queue(first), None).result(15) == {
                "batchItemFailures": []
            }
        finally:
            wire.resume.set()
        assert moving.result(15) == {"batchItemFailures": []}
    # Then: both workers converge on one latest row and both terminal archive keys.
    assert connection.execute(
        "SELECT revision,known_cost FROM usage_events"
    ).fetchall() == [(2, 0)]
    assert len(wire.objects) == 2
    assert all(key.startswith("terminal/") for key in wire.objects)


def test_replay_after_purge_cannot_resurrect_unknown(pipeline: Pipeline) -> None:
    # Given: terminal metadata expired after 90 days, but its oldest outbox remains.
    fixture, ledger, wire, connection, reserve, _, now = pipeline
    old = reserve(age=91 * 86400)
    ledger.transition(
        old.attempt_id, Transition(status="released"), now - timedelta(days=91)
    )
    fixture.ledger.delete_item(Key={"pk": "ATTEMPT#" + old.attempt_id, "sk": "META"})
    # When: the historical reserved delivery is replayed after SQL/source expiration.
    result = worker.handler(queue(old), None)
    # Then: unresolved source absence fails closed and no financial row reappears.
    assert result["batchItemFailures"] == [{"itemIdentifier": old.event_id}]
    assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (0,)
    assert all(key.startswith("unresolved/") for key in wire.objects)


def test_stale_candidate_cannot_release_dispatched_reservation(
    pipeline: Pipeline,
) -> None:
    # Given: GSI observation is reserved but a real dispatcher already won its CAS.
    _, ledger, _, _, reserve, _, now = pipeline
    old = reserve(age=961)
    dispatched = ledger.transition(old.attempt_id, Transition(status="dispatched"), now)
    # When: recovery uses its stale revision observation.
    reconcile.recover_attempt(ledger, old, now)
    # Then: no release or monetary refund can overwrite dispatch.
    assert ledger.read(old.attempt_id) == dispatched


def test_expired_terminal_source_cannot_recreate_projection(pipeline: Pipeline) -> None:
    # Given: SQL expired but DynamoDB TTL deletion has not happened yet.
    _, ledger, wire, connection, reserve, _, now = pipeline
    event = reserve(age=91 * 86400)
    ledger.transition(
        event.attempt_id, Transition(status="released"), now - timedelta(days=91)
    )
    # When: old nonterminal metadata is redelivered.
    result = worker.handler(queue(event), None)
    # Then: neither expired financial state nor an expiring archive is recreated.
    assert result["batchItemFailures"]
    assert connection.execute("SELECT count(*) FROM usage_events").fetchone() == (0,)
    assert not wire.objects


def test_sql_failure_never_acknowledges_or_archives(pipeline: Pipeline) -> None:
    # Given: the actual SQL role lacks INSERT permission for this invocation.
    _, _, wire, connection, reserve, _, _ = pipeline
    event = reserve()
    connection.execute("REVOKE INSERT ON usage_events FROM gateway_worker")
    # When: projection encounters the real database privilege failure.
    result = worker.handler(queue(event), None)
    # Then: no sink success or acknowledgement is claimed.
    assert result["batchItemFailures"] == [{"itemIdentifier": event.event_id}]
    assert not wire.objects


def test_pending_delivery_mark_race_requires_retry(pipeline: Pipeline) -> None:
    # Given: SQS becomes visible before its relay delivery mark commits.
    fixture, ledger, _, _, reserve, _, now = pipeline
    first = reserve()
    terminal = ledger.transition(first.attempt_id, Transition(status="released"), now)
    assert worker.handler(queue(terminal), None)["batchItemFailures"]
    row = fixture.ledger.get_item(
        Key={"pk": "OUTBOX#" + terminal.event_id, "sk": "META"}
    )["Item"]
    assert "ttlEpochSeconds" not in row
    # When: relay finishes marking and SQS retries the sink-complete delivery.
    assert relay.handler(stream(terminal), None) == {"batchItemFailures": []}
    result = worker.handler(queue(terminal), None)
    # Then: the delivered record receives TTL only after completion.
    assert result == {"batchItemFailures": []}
    assert (
        "ttlEpochSeconds"
        in fixture.ledger.get_item(
            Key={"pk": "OUTBOX#" + terminal.event_id, "sk": "META"}
        )["Item"]
    )


def test_expired_permit_exact_generation_fence(
    pipeline: Pipeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: query observed an expired owner but a replacement wins before DeleteItem.
    fixture, ledger, _, _, _, _, now = pipeline
    item = {
        "pk": "SLOT#0",
        "sk": "PERMIT#0",
        "generation": "old",
        "requestId": "request",
        "attemptId": "attempt",
        "expiresAt": int(now.timestamp()) - 1,
    }
    fixture.pool.put_item(Item=item)
    original = ledger.client.delete_item

    def replace_then_delete(
        **kwargs: Unpack[DeleteItemInputTypeDef],
    ) -> DeleteItemOutputTypeDef:
        fixture.pool.put_item(
            Item=item
            | {
                "generation": "new",
                "requestId": "new-request",
                "attemptId": "new-attempt",
            }
        )
        return original(**kwargs)

    monkeypatch.setattr(ledger.client, "delete_item", replace_then_delete)
    # When: the actual DynamoDB conditional deletion sees replacement ownership.
    reconcile.reclaim_permits(ledger.client, fixture.pool.name, now)
    # Then: expired time alone cannot remove the replacement permit.
    assert (
        fixture.pool.get_item(Key={"pk": "SLOT#0", "sk": "PERMIT#0"})["Item"][
            "generation"
        ]
        == "new"
    )


def test_delayed_dispatch_after_reconciler_release(
    gateway: GatewayFixture, wire: ProviderAPIStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: real recovery wins immediately after admission, before provider dispatch.
    original = Ledger.reserve

    def recover_before_dispatch(
        self: Ledger,
        context: AuthContext,
        prepared: PreparedCall,
        admission: Admission,
        now: datetime,
    ) -> UsageEvent:
        event = original(self, context, prepared, admission, now)
        reconcile.recover_attempt(self, event, now + timedelta(seconds=961))
        return event

    monkeypatch.setattr(Ledger, "reserve", recover_before_dispatch)
    # When: a client uses the actual runtime HTTP listener.
    response = gateway.http.post(
        "/v1/chat/completions",
        headers=gateway.headers(),
        json={"model": "fixture", "messages": [{"role": "user", "content": "hello"}]},
    )
    # Then: released admission is denied and the HTTP provider stub observes zero calls.
    assert response.status_code == 409
    assert gateway.attempt()["status"] == "released"
    assert not wire.requests


def test_recovery_reclaims_only_expired_permits(pipeline: Pipeline) -> None:
    # Given: expired and still-live leases coexist without any TTL deletion.
    fixture, _, _, _, _, _, now = pipeline
    for permit, offset in ((0, -1), (1, 960)):
        fixture.pool.put_item(
            Item={
                "pk": "SLOT#0",
                "sk": f"PERMIT#{permit}",
                "generation": "same",
                "requestId": "request",
                "attemptId": "attempt",
                "expiresAt": int(now.timestamp()) + offset,
            }
        )
    # When: the public scheduled handler reclaims exact expired owners.
    reconcile.handler({}, None)
    # Then: the active permit survives and only the expired one disappears.
    assert "Item" not in fixture.pool.get_item(Key={"pk": "SLOT#0", "sk": "PERMIT#0"})
    assert "Item" in fixture.pool.get_item(Key={"pk": "SLOT#0", "sk": "PERMIT#1"})
