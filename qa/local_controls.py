"""Loopback-only UI QA controls mutate actual authority and native provider state."""

import socket
from collections.abc import Generator, Iterator
from functools import partial
from threading import Event
from typing import Literal
from urllib.parse import urlsplit

import pytest
from anyio.from_thread import start_blocking_portal
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from tests.integration.gateway_fixture import ReadyServer
from tests.integration.pipeline_fixture import Pipeline

from qa import provider_api_stub
from qa.provider_api_payloads import Protocol
from qa.provider_api_stub import ProviderAPIStub


class Control(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    mode: Literal["normal", "denied", "budget", "unknown", "delay"]


@pytest.fixture(autouse=True)
def controls(
    pipeline: Pipeline, wire: ProviderAPIStub, monkeypatch: pytest.MonkeyPatch
) -> Generator[None]:
    fixture = pipeline[0]
    rows = fixture.control.scan(ConsistentRead=True)["Items"]
    for org in ("fixture", "fixture-second"):
        for row in rows:
            if row["pk"] == "ORG#fixture" and not row["sk"].startswith(
                ("KEY#", "MODEL#", "POLICY#key")
            ):
                fixture.control.put_item(Item=row | {"pk": "ORG#" + org, "orgId": org})
        fixture.control.put_item(
            Item={"pk": "USER#user", "sk": "ORG#" + org, "orgId": org, "version": 1}
        )
        member = fixture.control.get_item(
            Key={"pk": "ORG#" + org, "sk": "MEMBER#user"}
        )["Item"]
        member["teamMemberships"].append(
            {"teamId": "team-two", "enabled": True, "isAdmin": False, "version": 1}
        )
        fixture.control.put_item(Item=member)
        team = fixture.control.get_item(Key={"pk": "ORG#" + org, "sk": "TEAM#team"})[
            "Item"
        ]
        fixture.control.put_item(
            Item=team
            | {"sk": "TEAM#team-two", "teamId": "team-two", "name": "두 번째 팀"}
        )
        policy = fixture.control.get_item(
            Key={"pk": "ORG#" + org, "sk": "POLICY#team#team"}
        )["Item"]
        fixture.control.put_item(
            Item=policy | {"sk": "POLICY#team#team-two", "subjectId": "team-two"}
        )
        model = fixture.model.model_copy(update={"org_id": org})
        assert model.verification is not None
        model = model.model_copy(
            update={
                "verification": model.verification.model_copy(
                    update={"fingerprint": model.fingerprint()}
                )
            }
        )
        fixture.control.put_item(
            Item={
                "pk": "ORG#" + org,
                "sk": "MODEL#fixture",
                **model.model_dump(mode="json", by_alias=True),
            }
        )
    original = provider_api_stub.payloads
    release = Event()
    release.set()

    def delayed(
        protocol: Protocol, *, tools: bool, usage: bool, stream: bool
    ) -> Iterator[str]:
        for index, payload in enumerate(
            original(protocol, tools=tools, usage=usage, stream=stream)
        ):
            yield payload
            if stream and index == 0 and not release.wait(60):
                return

    monkeypatch.setattr(provider_api_stub, "payloads", delayed)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/__fixture/control")
    def control(body: Control, request: Request) -> Control:
        origin = request.headers.get("origin")
        if (
            request.client is None
            or request.client.host != "127.0.0.1"
            or (origin and urlsplit(origin).hostname != "127.0.0.1")
        ):
            raise HTTPException(status_code=403)
        wire.configure("missing_usage" if body.mode == "unknown" else "success")
        release.clear() if body.mode == "delay" else release.set()
        for org in ("fixture", "fixture-second"):
            member = fixture.control.get_item(
                Key={"pk": "ORG#" + org, "sk": "MEMBER#user"}, ConsistentRead=True
            )["Item"]
            member["version"] += 1
            for team in member["teamMemberships"]:
                team["enabled"] = body.mode != "denied"
                team["version"] += 1
            fixture.control.put_item(Item=member)
            policy = fixture.control.get_item(
                Key={"pk": "ORG#" + org, "sk": "POLICY#organization#" + org},
                ConsistentRead=True,
            ).get("Item")
            if policy is None:
                policy = fixture.control.get_item(
                    Key={"pk": "ORG#" + org, "sk": "POLICY#organization#fixture"}
                )["Item"]
                policy = policy | {"sk": "POLICY#organization#" + org, "subjectId": org}
            policy["version"] += 1
            policy["monthlyBudgetMicrodollars"] = (
                0 if body.mode == "budget" else 10000000
            )
            fixture.control.put_item(Item=policy)
        return body

    # Normalize the cloned organization policy subject before the first UI request.
    fixture.control.update_item(
        Key={"pk": "ORG#fixture-second", "sk": "POLICY#organization#fixture"},
        UpdateExpression="SET subjectId=:subject",
        ExpressionAttributeValues={":subject": "fixture-second"},
    )
    policy = fixture.control.get_item(
        Key={"pk": "ORG#fixture-second", "sk": "POLICY#organization#fixture"}
    )["Item"]
    fixture.control.put_item(Item=policy | {"sk": "POLICY#organization#fixture-second"})
    fixture.control.delete_item(
        Key={"pk": "ORG#fixture-second", "sk": "POLICY#organization#fixture"}
    )
    with socket.socket() as sock, start_blocking_portal() as portal:
        sock.bind(("127.0.0.1", 0))
        server = ReadyServer(app)
        future = portal.start_task_soon(partial(server.serve, sockets=[sock]))
        assert server.ready.wait(10)
        monkeypatch.setenv(
            "LOCAL_CONTROL_URL", f"http://127.0.0.1:{sock.getsockname()[1]}"
        )
        try:
            yield
        finally:
            release.set()
            server.should_exit = True
            future.result(timeout=15)
