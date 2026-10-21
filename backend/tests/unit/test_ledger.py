from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from llm_gateway.budget import Bucket, billing_month
from llm_gateway.dsql_models import Tokens, UsageEvent
from llm_gateway.entities import AccessDeniedError
from llm_gateway.events import Admission, Transition, transition_cost
from llm_gateway.ledger import Ledger


def test_budget_reduction_preserves_spent_and_reserved() -> None:
    original = Bucket(limit=100, used=40, reserved=50)
    reduced = Bucket.model_validate(original.model_dump() | {"limit": 30})
    assert (reduced.used, reduced.reserved, reduced.available) == (40, 50, -60)


def test_month_is_utc() -> None:
    assert billing_month(datetime(2026, 11, 1, tzinfo=UTC)) == "2026-11"


@pytest.mark.parametrize("value", ["", "x" * 129])
def test_idempotency_rejects_unbounded_input(value: str) -> None:
    with pytest.raises(ValidationError):
        Admission(
            attempt_id="a", request_id="r", body_hash="a" * 64, idempotency_key=value
        )


@pytest.fixture
def dispatched() -> UsageEvent:
    return UsageEvent(
        schema_version=1,
        event_id="event",
        attempt_id="attempt",
        request_id="request",
        revision=2,
        org_id="org",
        team_id="team",
        key_id="key",
        user_id="user",
        provider="openai",
        model="model",
        price_version=1,
        tokens=Tokens(
            input=None, output=None, cache_read=None, cache_write=None, reasoning=None
        ),
        known_cost=None,
        reserved_cost=100,
        confidence="unknown",
        status="dispatched",
        created_at=datetime(2026, 10, 1, tzinfo=UTC),
        updated_at=datetime(2026, 10, 1, tzinfo=UTC),
        billing_month="2026-10",
        latency_ms=None,
        ttft_ms=None,
        error_code=None,
    )


@pytest.mark.parametrize("cost", [None, 101])
def test_settlement_rejects_missing_or_excessive_cost(
    dispatched: UsageEvent, cost: int | None
) -> None:
    with pytest.raises(AccessDeniedError):
        transition_cost(dispatched, Transition(status="settled", known_cost=cost))


def test_unknown_preserves_absent_cost(dispatched: UsageEvent) -> None:
    assert transition_cost(dispatched, Transition(status="unknown")) is None


def test_expected_revision_rejects_already_terminal(
    dispatched: UsageEvent, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminal = dispatched.model_copy(
        update={"status": "settled", "revision": 4, "known_cost": 1}
    )
    monkeypatch.setattr(Ledger, "read", lambda _self, _attempt: terminal)
    ledger = Ledger.__new__(Ledger)
    with pytest.raises(AccessDeniedError, match="version_conflict"):
        ledger.transition(
            "attempt",
            Transition(status="settled", known_cost=2),
            datetime.now(UTC),
            expected_revision=3,
        )


def test_dispatched_cannot_release_reservation(dispatched: UsageEvent) -> None:
    with pytest.raises(AccessDeniedError):
        transition_cost(dispatched, Transition(status="released"))


@pytest.mark.parametrize("cost", [-1, 0.5, True])
def test_settlement_rejects_non_integer_money(cost: float) -> None:
    with pytest.raises(ValidationError):
        Transition(status="settled", known_cost=cost)
