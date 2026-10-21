# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = []
# ///
# How to run: uv run --project backend --extra gateway --no-script python scripts/provider_smoke.py --help
"""Local server operator smoke; model verification remains mandatory."""

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import anyio
from llm_gateway.catalog import CatalogError, CatalogModel, Readiness, prepare_call
from llm_gateway.catalog_request import ChatRequest
from llm_gateway.providers import ProviderError, provider_call
from pydantic import SecretStr, ValidationError


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--credential-env", required=True)
    args = parser.parse_args()
    try:
        model = CatalogModel.model_validate_json(args.catalog.read_bytes())
        request = ChatRequest.model_validate_json(args.request.read_bytes())
        value = os.environ.get(args.credential_env, "")
        credential = SecretStr(value)
        ready = Readiness(
            datetime.now(UTC),
            frozenset({model.credential_reference})
            if model.credential_reference and value
            else frozenset(),
            model.provider.value == "bedrock",
        )
        call = prepare_call(model, request, ready)

        async def run() -> None:
            async with provider_call(call, credential) as result:
                async for chunk in result.chunks:
                    print(chunk.model_dump_json(), flush=True)
                print(json.dumps({"native_usage": result.usage.native}))

        anyio.run(run)
    except (ValidationError, OSError, CatalogError):
        print('{"error":{"code":"invalid_or_unavailable_configuration"}}')
        return 2
    except ProviderError as error:
        print(json.dumps({"error": {"code": error.code}}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
