"""Direct HTTP proof for the UI fixture controls; does not claim browser QA."""

import base64
import hashlib
import json
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx


def main() -> None:
    base = json.loads(Path(".omo/runtime/local-chain.ready.json").read_text())["uiUrl"]
    evidence = Path(sys.argv[1])
    assert not evidence.exists()
    checks = []
    with httpx.Client(base_url=base, timeout=20) as client:
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        redirect = client.get(
            "/oauth2/authorize",
            params={
                "redirect_uri": base + "/callback",
                "code_challenge_method": "S256",
                "code_challenge": challenge,
                "state": "local-probe",
            },
        )
        assert redirect.status_code == 302
        code = parse_qs(urlsplit(redirect.headers["location"]).query)["code"][0]
        token = client.post(
            "/oauth2/token",
            data={
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": base + "/callback",
            },
        )
        assert token.status_code == 200
        client.headers["Authorization"] = "Bearer " + token.json()["access_token"]
        organizations = client.get("/admin/organizations").json()["items"]
        assert {item["orgId"] for item in organizations} == {
            "fixture",
            "fixture-second",
        }
        memberships = client.get("/admin/me").json()["memberships"]
        assert len(memberships) == 2
        for member in memberships:
            assert {item["teamId"] for item in member["teamMemberships"]} == {
                "team",
                "team-two",
            }
            assert (
                len(
                    client.get(f"/admin/organizations/{member['orgId']}/teams").json()[
                        "items"
                    ]
                )
                == 2
            )
        checks.append("two_current_organizations_and_two_teams")
        primary = None
        for member in memberships:
            issued = client.post(
                f"/admin/organizations/{member['orgId']}/keys",
                json={
                    "name": "control-probe",
                    "teamId": "team",
                    "ownerUserSub": "user",
                    "allowedModels": ["fixture"],
                    "expiresAt": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                    "policyVersion": 1,
                    "expectedVersion": member["version"],
                },
            )
            assert issued.status_code == 201
            headers = {"Authorization": "Bearer " + issued.json()["secret"]}
            assert client.get("/v1/models", headers=headers).status_code == 200
            response = client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "fixture",
                    "messages": [{"role": "user", "content": "synthetic"}],
                    "max_completion_tokens": 30,
                },
            )
            assert response.status_code == 200
            if member["orgId"] == "fixture":
                primary = headers
        assert primary is not None
        checks.append("both_organizations_issue_real_keys_and_complete_native_calls")
        assert (
            client.post(
                "/__fixture/control",
                headers={"Origin": "https://untrusted.invalid"},
                json={"mode": "normal"},
            ).status_code
            == 403
        )
        assert (
            client.post("/__fixture/control", json={"mode": "invalid"}).status_code
            == 422
        )
        checks.append("control_origin_and_mode_denied")
        try:
            for mode, expected in (("denied", 403), ("budget", 429)):
                assert (
                    client.post("/__fixture/control", json={"mode": mode}).status_code
                    == 200
                )
                response = client.post(
                    "/v1/chat/completions",
                    headers=primary,
                    json={
                        "model": "fixture",
                        "messages": [{"role": "user", "content": "synthetic"}],
                        "max_completion_tokens": 30,
                    },
                )
                assert response.status_code == expected
                checks.append(mode + "_real_public_" + str(expected))
                assert (
                    client.post(
                        "/__fixture/control", json={"mode": "normal"}
                    ).status_code
                    == 200
                )
            assert (
                client.post("/__fixture/control", json={"mode": "unknown"}).status_code
                == 200
            )
            response = client.post(
                "/v1/chat/completions",
                headers=primary,
                json={
                    "model": "fixture",
                    "messages": [{"role": "user", "content": "synthetic"}],
                    "max_completion_tokens": 30,
                    "stream": True,
                },
            )
            assert "[DONE]" not in response.text and "event: error" in response.text
            unknown_request = response.headers["x-request-id"]
            checks.append("native_missing_usage_has_error_without_done")
            assert (
                client.post("/__fixture/control", json={"mode": "delay"}).status_code
                == 200
            )
            with client.stream(
                "POST",
                "/v1/chat/completions",
                headers=primary,
                json={
                    "model": "fixture",
                    "messages": [{"role": "user", "content": "synthetic"}],
                    "max_completion_tokens": 30,
                    "stream": True,
                },
            ) as response:
                assert next(
                    line for line in response.iter_lines() if line.startswith("data: ")
                )
                stopped_request = response.headers["x-request-id"]
            deadline = time.monotonic() + 30
            while True:
                metadata = client.get("/__fixture/projection").json()
                terminal = [
                    item
                    for item in metadata["sql"]
                    if item["requestId"] in (unknown_request, stopped_request)
                ]
                if len(terminal) == 2 and all(
                    item["status"] == "unknown" for item in terminal
                ):
                    break
                if time.monotonic() >= deadline:
                    evidence.with_suffix(".failure.json").write_text(
                        json.dumps(metadata, indent=2)
                    )
                    raise TimeoutError("metadata projection deadline")
                time.sleep(0.1)
            checks.append("delayed_native_stream_stop_projects_unknown")
        finally:
            assert (
                client.post("/__fixture/control", json={"mode": "normal"}).status_code
                == 200
            )
        assert client.get("/v1/models", headers=primary).status_code == 200
        checks.append("normal_restores_current_authority")
    evidence.write_text(
        json.dumps(
            {
                "checks": checks,
                "passed": True,
                "browserExecuted": False,
                "projection": terminal,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
