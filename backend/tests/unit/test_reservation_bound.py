from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from llm_gateway.catalog import CatalogError, CatalogModel, Readiness, prepare_call
from llm_gateway.catalog_request import ChatRequest


def verified_model(
    provider: str = "openai", model_id: str = "fixture-model"
) -> CatalogModel:
    data = {
        "orgId": "org",
        "alias": "fixture",
        "provider": provider,
        "providerModelId": model_id,
        "enabled": False,
        "version": 1,
        "priceVersion": 1,
        "contextTokenCeiling": 100,
        "outputTokenCeiling": 20,
        "maxInputMicrodollarsPerMillion": 375001,
        "maxOutputMicrodollarsPerMillion": 2125000,
        "maxFixedMicrodollars": 1,
        "maxRequestMicrodollars": 1000,
        "priceDate": "2026-10-16",
        "reasoningBoundVerified": True,
        "credentialReference": None
        if provider == "bedrock"
        else "arn:aws:secretsmanager:ap-northeast-1:123456789012:secret:fixture-abcdef",
    }
    model = CatalogModel.model_validate(data)
    data.update(
        enabled=True,
        verification={
            "fingerprint": model.fingerprint(),
            "verifiedAt": "2026-10-16T00:00:00Z",
            "validUntil": "2026-10-17T00:00:00Z",
            "evidenceSha256": "a" * 64,
            "sources": ["https://fixture.invalid/pricing-and-capabilities"],
        },
    )
    return CatalogModel.model_validate(data)


def ready() -> Readiness:
    return Readiness(
        now=datetime(2026, 10, 16, 12, tzinfo=UTC),
        available_secrets=frozenset(
            {"arn:aws:secretsmanager:ap-northeast-1:123456789012:secret:fixture-abcdef"}
        ),
        bedrock_iam_available=True,
    )


@pytest.mark.parametrize(
    "provider", ["bedrock", "openai", "anthropic", "gemini", "openrouter"]
)
def test_supported_provider_bounds(provider: str) -> None:
    # Given
    model = verified_model(provider)
    request = ChatRequest.model_validate(
        {
            "model": "fixture",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 20,
        }
    )
    # When
    result = prepare_call(model, request, ready())
    # Then: every permitted cache/tier and output/reasoning category fits.
    assert result.reservation_microdollars == 82
    for input_rate in ["0.1", "0.25", "0.375001"]:
        for output_rate in ["1.125", "2.125"]:
            billed = 100 * Decimal(input_rate) + 20 * Decimal(output_rate) + 1
            assert billed <= result.reservation_microdollars
    assert result.model_stamp.version == result.price_version == 1


@pytest.mark.parametrize(
    "provider", ["bedrock", "openai", "anthropic", "gemini", "openrouter"]
)
def test_stale_price(provider: str) -> None:
    # Given
    state = ready()
    expired = Readiness(
        state.now + timedelta(days=2),
        state.available_secrets,
        bedrock_iam_available=True,
    )
    request = ChatRequest.model_validate(
        {
            "model": "fixture",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 20,
        }
    )
    # When / Then
    with pytest.raises(ValueError, match="verification_unavailable"):
        prepare_call(verified_model(provider), request, expired)


@pytest.mark.parametrize(
    "provider", ["bedrock", "openai", "anthropic", "gemini", "openrouter"]
)
def test_cost_ceiling_rejects_even_with_current_verification(provider: str) -> None:
    # Given
    data = verified_model(provider).model_dump(by_alias=True)
    data["maxRequestMicrodollars"] = 81
    changed = CatalogModel.model_validate(data)
    proof = changed.verification
    assert proof is not None
    data["verification"] = proof.model_dump() | {"fingerprint": changed.fingerprint()}
    model = CatalogModel.model_validate(data)
    request = ChatRequest.model_validate(
        {
            "model": "fixture",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 20,
        }
    )
    # When / Then
    with pytest.raises(CatalogError, match="request_cost_ceiling_exceeded"):
        prepare_call(model, request, ready())


def test_large_integer_bound_avoids_float_rounding() -> None:
    # Given
    data = verified_model().model_dump(by_alias=True)
    data.update(
        contextTokenCeiling=999999,
        maxInputMicrodollarsPerMillion=9007199254740991,
        maxOutputMicrodollarsPerMillion=1,
        maxRequestMicrodollars=9007199254740991,
    )
    changed = CatalogModel.model_validate(data)
    proof = changed.verification
    assert proof is not None
    data["verification"] = proof.model_dump() | {"fingerprint": changed.fingerprint()}
    model = CatalogModel.model_validate(data)
    request = ChatRequest.model_validate(
        {
            "model": "fixture",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 20,
        }
    )
    # When
    result = prepare_call(model, request, ready())
    # Then
    exact = (
        Decimal(999999) * Decimal(9007199254740991) / Decimal(1000000)
        + Decimal("0.000020")
        + 1
    )
    assert result.reservation_microdollars >= exact
    assert result.reservation_microdollars - exact < 1
