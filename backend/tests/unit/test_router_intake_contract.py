from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.stub import Stubber
from pydantic import BaseModel, ConfigDict, JsonValue

from llm_gateway.auth import Authority
from llm_gateway.entities import AccessDeniedError


class Case(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str
    status: int
    target: Literal["key", "org", "member", "team"] | None = None
    remove: bool = False
    changes: dict[str, JsonValue] = {}


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True)
    secret: str
    now: int
    records: dict[str, dict[str, JsonValue]]
    cases: tuple[Case, ...]


CONTRACT = Contract.model_validate_json(
    (
        Path(__file__).resolve().parents[3] / "contracts/fixtures/router-intake.json"
    ).read_text()
)


@pytest.mark.parametrize("case", CONTRACT.cases, ids=lambda case: case.name)
def test_python_authority_matches_router_contract(case: Case) -> None:
    # Given: the same persisted rows and instant consumed by the Node suite.
    credential = "synthetic"
    table = boto3.resource(
        "dynamodb",
        region_name="ap-northeast-1",
        aws_access_key_id="synthetic",
        aws_secret_access_key=credential,
    ).Table("control")
    serializer = TypeSerializer()
    rows = {name: dict(row) for name, row in CONTRACT.records.items()}
    if case.target:
        rows[case.target].update(case.changes)
    with Stubber(table.meta.client) as stubber:
        identities = (
            ("key", f"KEY#{CONTRACT.records['key']['digest']}", "META"),
            ("org", "ORG#org", "META"),
            ("member", "ORG#org", "MEMBER#user"),
            ("team", "ORG#org", "TEAM#team"),
        )
        for name, pk, sk in identities:
            response = {}
            if not (case.remove and case.target == name):
                response["Item"] = {
                    key: serializer.serialize(value)
                    for key, value in rows[name].items()
                }
            stubber.add_response(
                "get_item",
                response,
                {
                    "TableName": "control",
                    "Key": {"pk": pk, "sk": sk},
                    "ConsistentRead": True,
                },
            )
        # When
        status = 200
        try:
            Authority(table).virtual_key(
                CONTRACT.secret, datetime.fromtimestamp(CONTRACT.now, UTC)
            )
        except AccessDeniedError as error:
            status = error.status
        # Then
        assert status == case.status
