"""Account marker survives real relay, worker, SQL and archive boundaries."""

import json

from llm_gateway import relay, worker
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.events import Transition
from tests.integration import dsql_fixture, gateway_fixture, pipeline_fixture
from tests.integration.pipeline_fixture import Pipeline, queue, stream

database_url = dsql_fixture.database_url
connection = dsql_fixture.connection
database_endpoint = gateway_fixture.database_endpoint
pipeline = pipeline_fixture.pipeline


def test_account_marker_projection(pipeline: Pipeline) -> None:
    _, ledger, wire, connection, reserve, _, now = pipeline
    first = reserve()
    assert first.account_budget_applied
    event = ledger.transition(first.attempt_id, Transition(status="released"), now)
    assert relay.handler(stream(event), None) == {"batchItemFailures": []}
    assert worker.handler(queue(event), None) == {"batchItemFailures": []}
    row = connection.execute("SELECT payload FROM usage_events").fetchone()
    assert row is not None
    assert UsageEvent.model_validate_json(row[0]).account_budget_applied
    assert all(
        json.loads(body)["accountBudgetApplied"] for body in wire.objects.values()
    )
    assert wire.objects
