import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from llm_gateway.catalog import CatalogError, Readiness, prepare_call
from llm_gateway.catalog_request import ChatRequest
from llm_gateway.dsql_models import UsageEvent
from tests.unit.test_reservation_bound import ready, verified_model


@pytest.mark.parametrize(
    ("provider", "model_id", "route"),
    [
        ("bedrock", "fixture-model", "bedrock/fixture-model"),
        ("openai", "fixture-model", "openai/fixture-model"),
        ("anthropic", "fixture-model", "anthropic/fixture-model"),
        ("gemini", "fixture-model", "gemini/fixture-model"),
        ("openrouter", "vendor/fixture-model", "openrouter/vendor/fixture-model"),
    ],
)
def test_route_when_verified(provider: str, model_id: str, route: str) -> None:
    # Given
    model = verified_model(provider, model_id)
    request = ChatRequest(model="fixture", messages=[{"role": "user", "content": "hi"}])
    # When
    result = prepare_call(model, request, ready())
    # Then
    assert result.provider_model == result.request.model == route
    assert result.credential_reference == model.credential_reference


def test_bedrock_when_only_direct_secret_is_available() -> None:
    # Given
    state = ready()
    request = ChatRequest(model="fixture", messages=[{"role": "user", "content": "hi"}])
    readiness = Readiness(
        state.now, state.available_secrets, bedrock_iam_available=False
    )
    # When / Then
    with pytest.raises(CatalogError, match="missing_secret"):
        prepare_call(verified_model("bedrock"), request, readiness)


@pytest.mark.parametrize(
    "provider", ["bedrock", "openai", "anthropic", "gemini", "openrouter"]
)
def test_usage_when_roundtripped(provider: str) -> None:
    # Given
    contracts = Path(__file__).parents[3] / "contracts"
    cases = json.loads((contracts / "fixtures/cases.json").read_text())
    payload = next(
        case["payload"] for case in cases if case["id"] == "event-settled-roundtrip"
    )
    payload["provider"] = provider
    schema = json.loads((contracts / "usage-event.schema.json").read_text())
    # When
    result = UsageEvent.model_validate_json(json.dumps(payload)).model_dump(
        mode="json", by_alias=True
    )
    # Then
    Draft202012Validator(schema).validate(result)
    assert result == payload


@pytest.mark.parametrize("provider", ["claude", "google", "unknown"])
def test_catalog_when_provider_is_not_canonical(provider: str) -> None:
    # Given / When / Then
    with pytest.raises(ValidationError):
        verified_model(provider)
