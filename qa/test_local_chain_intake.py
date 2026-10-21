import json
import os
import time
from pathlib import Path

from qa import test_local_chain
from qa.local_chain_assertions import body, observe

chain = test_local_chain.chain
connection = test_local_chain.connection
database_endpoint = test_local_chain.database_endpoint
database_url = test_local_chain.database_url
pipeline = test_local_chain.pipeline
wire = test_local_chain.wire


def test_public_intake_boundaries(chain, wire):
    fixture = chain.pipeline[0]
    responses = [
        chain.public.post(
            "/v1/chat/completions",
            json=body(),
            headers={"Authorization": ""},
        ),
        chain.public.post(
            "/v1/chat/completions",
            json=body(),
            headers={"Authorization": "Bearer forged"},
        ),
        chain.public.post("/v1/chat/completions", content="{"),
        chain.public.post("/v1/chat/completions", content="x" * 1048577),
    ]
    assert [response.status_code for response in responses] == [401, 401, 400, 413]
    assert not wire.records
    assert not [
        row
        for row in fixture.ledger.scan()["Items"]
        if row["pk"].startswith("ATTEMPT#")
    ]
    response = chain.public.post(
        "/v1/chat/completions",
        json=body(),
        headers={
            "x-gateway-slot": "99",
            "x-gateway-permit": "99",
            "x-gateway-generation": "forged",
            "x-gateway-request-id": "forged",
            "x-gateway-attempt-id": "forged",
            "x-aws-proxy-auth": "forged",
            "x-aws-proxy-port": "9999",
            "host": "forged.invalid",
        },
    )
    assert response.status_code == 200
    event = observe(chain, response.headers["x-request-id"], "forged-headers")
    assert event.request_id != "forged" and event.attempt_id != "forged"
    assert event.status == "settled" and len(wire.records) == 1
    fixture.lifecycle.ready = False
    try:
        unavailable = chain.public.post("/v1/chat/completions", json=body())
        assert unavailable.status_code == 503
        assert unavailable.headers["content-type"].startswith("application/json")
        assert len(wire.records) == 1
    finally:
        fixture.lifecycle.ready = True
    current = fixture.pool.get_item(Key={"pk": "SLOT#0", "sk": "META"})["Item"]
    for slot in range(3):
        fixture.pool.put_item(Item=current | {"pk": f"SLOT#{slot}"})
        for permit in range(8):
            fixture.pool.put_item(
                Item={
                    "pk": f"SLOT#{slot}",
                    "sk": f"PERMIT#{permit}",
                    "generation": fixture.generation,
                    "requestId": f"busy-{slot}-{permit}",
                    "attemptId": f"busy-{slot}-{permit}",
                    "expiresAt": int(time.time()) + 960,
                }
            )
    full = chain.public.post("/v1/chat/completions", json=body())
    assert full.status_code == 429 and full.headers["retry-after"] == "5"
    assert len(wire.records) == 1
    assert (
        len(
            [
                row
                for row in fixture.ledger.scan()["Items"]
                if row["pk"].startswith("ATTEMPT#")
            ]
        )
        == 1
    )
    if directory := os.environ.get("LOCAL_CHAIN_EVIDENCE"):
        (Path(directory) / "intake-http.json").write_text(
            json.dumps(
                {
                    "rejections": [
                        {"status": r.status_code, "body": r.json()} for r in responses
                    ],
                    "forgedHeadersStatus": response.status_code,
                    "upstream503": {
                        "status": unavailable.status_code,
                        "body": unavailable.json(),
                    },
                    "requestId": event.request_id,
                    "fullPool": {
                        "status": full.status_code,
                        "body": full.json(),
                        "retryAfter": full.headers["retry-after"],
                    },
                    "providerCalls": len(wire.records),
                    "pool": fixture.pool.scan(ConsistentRead=True)["Items"],
                },
                default=str,
                indent=2,
            )
        )
