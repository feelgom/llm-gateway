"""Projection delay is bounded; access failure and mismatches never become success."""

from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import JsonValue
from qa import cloud_scenarios
from qa.cloud_http import CallMetadata
from qa.paid_guard import GuardError
from scripts.preflight import DeploymentError, Target

from tests.unit.test_cloud_runner_ledger import event_for


@pytest.mark.parametrize("mode", ["delay", "pending", "denied", "mismatch"])
def test_archive_projection_waits_only_for_missing_metadata(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # Given: real UsageEvent serialized to the existing terminal archive key format.
    event = event_for(
        CallMetadata(uuid4(), uuid4(), stream=False, tool_call=False),
        str(uuid4()),
        "settled",
    )
    reads: list[str] = []
    pauses: list[int] = []

    def aws(target: Target, *args: str) -> dict[str, JsonValue]:
        reads.append(args[1])
        if mode == "denied":
            message = "aws_failed:s3api:list-objects-v2"
            raise DeploymentError(message)
        if args[1] == "list-objects-v2":
            if mode == "pending" or len(reads) == 1:
                return {}
            return {
                "Contents": [
                    {
                        "Key": f"terminal/{event.org_id}/{event.attempt_id}/"
                        f"{event.revision}/{event.event_id}.json"
                    }
                ]
            }
        projected = (
            event.model_copy(update={"request_id": str(uuid4())})
            if mode == "mismatch"
            else event
        )
        Path(args[-1]).write_text(projected.model_dump_json())
        return {}

    monkeypatch.setattr(cloud_scenarios, "aws", aws)
    monkeypatch.setattr(cloud_scenarios, "sleep", pauses.append)
    # When / Then: retries are metadata reads only, never model callbacks.
    if mode == "delay":
        cloud_scenarios.archive_check("fixture", event)
        assert reads == ["list-objects-v2", "list-objects-v2", "get-object"]
        assert pauses == [1]
    else:
        with pytest.raises((GuardError, DeploymentError)):
            cloud_scenarios.archive_check("fixture", event)
        assert len(reads) == {"pending": 6, "denied": 1, "mismatch": 3}[mode]
