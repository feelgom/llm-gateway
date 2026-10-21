"""Bounded, synthetic-only fault probes after the capacity lifecycle has finished."""

from __future__ import annotations

import argparse
import json
import runpy
from pathlib import Path
from uuid import UUID

import httpx

from llm_gateway.budget import BalanceChange, Budgets
from qa.cloud_capacity_http import Chunk
from qa.cloud_capacity_render import render_source
from scripts.cleanup import Manifest, validate
from scripts.preflight import Target, atomic_json

ROOT = Path(__file__).resolve().parents[1]
PREPARATION = ROOT / ".omo/evidence/serverless-llm-gateway/resume-20261020"
CAPACITY = PREPARATION / "cloud-capacity-preparation"
FAULTS = PREPARATION / "cloud-faults-preparation"


def budget_transaction(table: str) -> dict:
    """Use the production conditional write for one final microdollar."""

    class EmptyBalance:
        def get_item(self, **kwargs):
            return {}

    return Budgets(EmptyBalance(), table).change(
        "QA#FAULTS#LASTBALANCE",
        "BUDGET#account#faults#2026-10",
        BalanceChange(1, 0, 1, admission=True),
    )


def render(request: dict) -> str:
    """Reuse the reviewed immutable-stack guard; never execute AWS locally."""
    manifest = Manifest.model_validate(request["manifest"])
    validate(manifest, Target())
    if request["phase"] == "ddb100":
        request = request | {
            "budget_transaction": budget_transaction(manifest.run + "-ledger")
        }
    source = (
        render_source(request)
        + "\n"
        + (CAPACITY / "candidate-h2/mcp_faults.py").read_text()
    )
    return source + "\nresult = await faults(" + repr(request) + ")\nresult\n"


def http_probe(request: dict) -> dict:
    """Abort after first content, or issue exactly one post-revocation request."""
    local = runpy.run_path(str(CAPACITY / "local_phases.py"))
    manifest, key = local["http_inputs"](request)
    if request.get("lifecycleComplete") is not True:
        raise ValueError("lifecycle_not_complete")
    call_id = str(UUID(request["call_id"]))
    if request["phase"] not in {"abort", "revoked"}:
        raise ValueError("unknown_http_phase")
    result = {
        "phase": request["phase"],
        "call_id": call_id,
        "status": None,
        "closed_after_content": False,
        "request_id": None,
        "cloud_verified": False,
    }
    with httpx.Client(
        transport=httpx.HTTPTransport(retries=0),
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(40, connect=5),
    ) as client:
        with client.stream(
            "POST",
            request["url"].rstrip("/") + "/v1/chat/completions",
            headers={"Authorization": "Bearer " + key, "Idempotency-Key": call_id},
            json={
                "model": "fixture",
                "stream": True,
                "max_completion_tokens": 512,
                "messages": [
                    {"role": "user", "content": "qa-fault-prompt-canary-" + call_id}
                ],
            },
        ) as response:
            result["status"] = response.status_code
            if request["phase"] == "revoked":
                if response.status_code != 403:
                    raise ValueError("revoked_request_not_denied")
                return result
            if (
                response.status_code != 200
                or "text/event-stream" not in response.headers.get("content-type", "")
            ):
                raise ValueError("abort_stream_unavailable")
            result["request_id"] = str(UUID(response.headers.get("x-request-id", "")))
            for line in response.iter_lines():
                if line.startswith("event: error") or line == "data: [DONE]":
                    raise ValueError("abort_no_content")
                if line.startswith("data: "):
                    chunk = Chunk.model_validate_json(line[6:])
                    if any(choice.delta.content for choice in chunk.choices):
                        result["closed_after_content"] = True
                        break
            if not result["closed_after_content"]:
                raise ValueError("abort_no_content")
    return result


def check_abort(before: dict, after: dict, http: dict) -> dict:
    """Accept only unknown with retained reservation or exact native usage settlement."""
    if not http["closed_after_content"] or http["status"] != 200:
        raise ValueError("abort_transport_unproven")
    old = before["providers"]
    new = after["providers"]
    added = set(new) - set(old)
    if (
        len(added) != 1
        or any(new.get(k) != v for k, v in old.items())
        or new[next(iter(added))] != 1
    ):
        raise ValueError("provider_dispatch_not_exactly_once")
    events = [
        row for row in after["attempts"] if row["requestId"] == http["request_id"]
    ]
    if len(events) != 1:
        raise ValueError("abort_attempt_missing")
    event = events[0]
    if (
        event["reservedCost"] <= 0
        or [row for row in after["attempts"] if row != event] != before["attempts"]
    ):
        raise ValueError("abort_unrelated_attempt_changed")
    if event["status"] == "unknown":
        if event["knownCost"] is not None or event["confidence"] != "unknown":
            raise ValueError("unknown_cost_changed")
        used_delta, reserved_delta = 0, event["reservedCost"]
    elif event["status"] == "settled":
        # Fixed QA frames emit seven input and three output tokens: ceil(2.1 + 7.5) = 10.
        if (
            event["reservedCost"] < 10
            or event["knownCost"] != 10
            or event["confidence"] != "confirmed"
            or event["tokens"]["input"] != 7
            or event["tokens"]["output"] != 3
            or event["tokens"]["cacheRead"] != 0
            or event["tokens"]["reasoning"] != 0
        ):
            raise ValueError("settled_usage_not_exact")
        used_delta, reserved_delta = 10, 0
    else:
        raise ValueError("abort_terminal_state_invalid")
    scopes = ("organization#fixture", "team#team", "key#key", "account#user")
    for scope in scopes:
        key = "ORG#fixture|BUDGET#" + scope + "#" + event["billingMonth"]
        previous = before["budgets"].get(key, {"used": 0, "reserved": 0})
        current = after["budgets"][key]
        if (
            current["used"] - previous["used"],
            current["reserved"] - previous["reserved"],
        ) != (used_delta, reserved_delta):
            raise ValueError("abort_budget_refund_or_overcharge")
    return {
        "passed": True,
        "scenario": "client-abort",
        "status": event["status"],
        "provider_dispatches": 1,
        "provider_retries": 0,
        "incorrect_refund": 0,
    }


def check_revoke(before: dict, after: dict, http: dict) -> dict:
    if http["status"] != 403 or before["providers"] != after["providers"]:
        raise ValueError("revocation_provider_or_http_changed")
    if before["attempts"] != after["attempts"] or before["budgets"] != after["budgets"]:
        raise ValueError("revocation_financial_state_changed")
    return {
        "passed": True,
        "scenario": "membership-revoked-new-request",
        "http_status": 403,
        "provider_delta": 0,
        "new_attempts": 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action", choices=["render", "http", "check-abort", "check-revoke"]
    )
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.input.read_text())
    if args.output.exists():
        raise ValueError("evidence_exists")
    if args.action == "render":
        with args.output.open("x") as stream:
            stream.write(render(request))
    else:
        result = (
            http_probe(request)
            if args.action == "http"
            else (check_abort if args.action == "check-abort" else check_revoke)(
                request["before"], request["after"], request["http"]
            )
        )
        atomic_json(args.output, result)


if __name__ == "__main__":
    main()
