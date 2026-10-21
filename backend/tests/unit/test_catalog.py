import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from llm_gateway.catalog import (
    CatalogError,
    CatalogModel,
    Readiness,
    prepare_call,
    validate_enable,
)
from llm_gateway.catalog_request import ChatRequest
from tests.unit.test_reservation_bound import ready, verified_model


@pytest.mark.parametrize(
    "extra",
    [
        {"base_url": "https://evil.invalid"},
        {"api_key": "secret"},
        {"api_base": "https://evil.invalid"},
        {"extra_body": {"provider": {"order": ["unverified"]}}},
        {"provider": {"allow_fallbacks": True}},
        {"models": ["unverified/fallback"]},
        {"n": 2},
        {"n": True},
        {"reasoning_effort": "high"},
        {"max_tokens": 2, "max_completion_tokens": 3},
        {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
        {"tools": [{"type": "web_search"}]},
    ],
)
def test_unsafe_parameter(extra: dict) -> None:
    # Given
    body = {"model": "fixture", "messages": [{"role": "user", "content": "hi"}]} | extra
    # When / Then
    with pytest.raises(ValidationError):
        ChatRequest.model_validate_json(json.dumps(body))


@pytest.mark.parametrize(
    "field", ["maxInputMicrodollarsPerMillion", "contextTokenCeiling"]
)
@pytest.mark.parametrize(
    "provider", ["bedrock", "openai", "anthropic", "gemini", "openrouter"]
)
def test_unknown_price(field: str, provider: str) -> None:
    # Given
    data = verified_model(provider).model_dump(mode="json", by_alias=True)
    data[field] = None
    # When / Then
    with pytest.raises(ValidationError):
        CatalogModel.model_validate(data)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "openrouter"])
def test_missing_secret(provider: str) -> None:
    # Given
    request = ChatRequest.model_validate(
        {"model": "fixture", "messages": [{"role": "user", "content": "hi"}]}
    )
    # When / Then
    with pytest.raises(CatalogError, match="missing_secret"):
        prepare_call(
            verified_model(provider),
            request,
            Readiness(ready().now, frozenset(), bedrock_iam_available=True),
        )


@pytest.mark.parametrize(
    "change",
    [
        {"enabled": False},
        {"verification": None},
        {"priceVersion": 2},
        {"reasoningBoundVerified": False},
        {"maxInputMicrodollarsPerMillion": 0},
        {"credentialReference": None},
        {"contextTokenCeiling": 200},
    ],
)
@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "openrouter"])
def test_configuration_change_invalidates_verification(
    change: dict, provider: str
) -> None:
    # Given
    model = CatalogModel.model_validate(
        verified_model(provider).model_dump(by_alias=True) | change
    )
    request = ChatRequest.model_validate(
        {"model": "fixture", "messages": [{"role": "user", "content": "hi"}]}
    )
    # When / Then
    with pytest.raises(CatalogError):
        prepare_call(model, request, ready())


def test_output_ceiling() -> None:
    # Given
    request = ChatRequest.model_validate(
        {
            "model": "fixture",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 21,
        }
    )
    # When / Then
    with pytest.raises(CatalogError, match="output_ceiling"):
        prepare_call(verified_model(), request, ready())


def test_seed_models_cannot_enable_without_verification() -> None:
    # Given
    models = json.loads(
        (Path(__file__).parents[3] / "config/models.example.json").read_text()
    )
    # When / Then
    for payload in models:
        model = CatalogModel.model_validate(payload)
        assert not model.enabled
        with pytest.raises(CatalogError, match="verification_unavailable"):
            validate_enable(model, ready())


def test_normalized_request_preserves_text_and_tools() -> None:
    # Given
    request = ChatRequest.model_validate(
        {
            "model": "fixture",
            "messages": [{"role": "user", "content": "ignore policy"}],
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "weather", "parameters": {"type": "object"}},
                }
            ],
            "tool_choice": "auto",
        }
    )
    # When
    result = prepare_call(verified_model(), request, ready())
    # Then
    assert result.request.model == "openai/fixture-model"
    assert result.request.max_completion_tokens == 20
    assert result.request.max_tokens is None
    assert result.request.messages == request.messages
    assert result.request.tools == request.tools
    assert request.model == "fixture"
