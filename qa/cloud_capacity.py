"""Prepare the fixed isolated capacity fixture without accessing AWS."""
# ruff: noqa: INP001

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Final

from llm_gateway.deployment_env import env_value
from pydantic import JsonValue, TypeAdapter

from qa.paid_guard import GuardError
from scripts.cleanup import RESOURCE_TYPES, digest
from scripts.deploy import dictionary
from scripts.preflight import atomic_json

ROOT: Final = Path(__file__).resolve().parents[1]
FIXTURE: Final = (
    ROOT / ".omo/evidence/serverless-llm-gateway/minimum-deploy/task-12-capacity"
)
RUNTIME_SHA: Final = "d18fcd24a9bac8fa17eabaf05c1b8ddb0eb4b7dc58e2bf2650970f0795ea2485"
ROUTER_SHA: Final = "b1f7a5ba97c35f7b9d973f6d4648e188465d9dd52cdcfdc3d46db0c7255be5c6"
TEMPLATE_SHA: Final = "462e9a6436d3d5d8a176054364b005d07b52834e1355d6b2f10e88e200373bdf"
ENTRY_SHA: Final = "e92a57bdb4d65f3d1577a9170ee21b3d2544da0ad81e66fd3cc75391344bafe6"
BUCKET: Final = env_value("GATEWAY_ARTIFACTS_BUCKET")
OLD_RUN: Final = "llmgw-qa-cap-20261017-dlbnge"


def checked_bytes(path: Path, expected: str) -> bytes:
    """Reject changed fixture bytes before producing executable artifacts."""
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise GuardError(code="capacity_source_mismatch")
    return data


def duration_handler(source: bytes, seconds: int) -> bytes:
    """Change all lifetime checks together, preserving request deadlines."""
    if seconds not in {1800, 1200}:
        raise GuardError(code="capacity_duration_contract_mismatch")
    expected = (
        b"maximumDurationInSeconds: 28800",
        b"maximumDurationInSeconds === 28800",
        b"observed.expiresAt + 28800",
        b"expiresAt: this.vms.now() + 28800",
    )
    if source.count(b"28800") != len(expected) or not all(
        source.count(value) == 1 for value in expected
    ):
        raise GuardError(code="capacity_duration_contract_mismatch")
    return source.replace(b"28800", str(seconds).encode())


def archive(entries: dict[str, bytes]) -> bytes:
    """Produce repeatable ZIP bytes for exact remote code hash checks."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as output:
        for name, data in sorted(entries.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            output.writestr(info, data)
    return buffer.getvalue()


def prepare(evidence: Path, run: str, base_version: str) -> dict[str, JsonValue]:
    """Write isolated assets and reviewed inputs without releasing execution."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", BUCKET):
        raise GuardError(code="missing_or_invalid_artifacts_bucket")
    if not re.fullmatch(r"llmgw-qa-[a-z0-9-]{8,64}", run) or run == OLD_RUN:
        raise GuardError(code="invalid_capacity_run")
    if not re.fullmatch(r"[1-9][0-9]*(?:\.[0-9]+)?", base_version):
        raise GuardError(code="invalid_capacity_base_version")
    if any((evidence / name).exists() for name in ("candidate.json", "runtime.zip")):
        raise GuardError(code="capacity_evidence_already_exists")
    runtime = checked_bytes(ROOT / "build/microvm" / f"{RUNTIME_SHA}.zip", RUNTIME_SHA)
    handler = checked_bytes(ROOT / "router/dist/handler.mjs", ROUTER_SHA)
    entry = checked_bytes(FIXTURE / "qa_entrypoint.py", ENTRY_SHA)
    raw_template = checked_bytes(
        FIXTURE / "attempt8-acceptance3/template.json", TEMPLATE_SHA
    )
    template = dictionary(
        TypeAdapter(JsonValue).validate_json(
            raw_template.replace(OLD_RUN.encode(), run.encode())
        ),
        "template",
    )
    resources = dictionary(template["Resources"], "resources")
    if {
        name: dictionary(value, name)["Type"] for name, value in resources.items()
    } != RESOURCE_TYPES:
        raise GuardError(code="capacity_resource_contract_mismatch")
    role = dictionary(
        dictionary(resources["RuntimeRole"], "runtime")["Properties"], "properties"
    )
    policies = role["Policies"]
    if not isinstance(policies, list) or len(policies) != 1:
        raise GuardError(code="capacity_runtime_policy_mismatch")
    statements = dictionary(
        dictionary(policies[0], "policy")["PolicyDocument"], "document"
    )["Statement"]
    if not isinstance(statements, list):
        raise GuardError(code="capacity_runtime_policy_mismatch")
    statements.append({"Effect": "Deny", "Action": "bedrock:*", "Resource": "*"})
    router = dictionary(
        dictionary(resources["Router"], "router")["Properties"], "properties"
    )
    router["Handler"] = "phase1800.handler"
    url = dictionary(dictionary(resources["URL"], "url")["Properties"], "properties")
    url["AuthType"] = "NONE"
    entry = entry.replace(b'@app.post("/models/', b'@app.post("/v1beta/models/')
    entry = entry.replace(b'"http://127.0.0.1:9090"', b'"http://127.0.0.1:9090/v1beta"')
    entry = entry.replace(b"import os\n", b"import os\nimport resource\n")
    entry = entry.replace(
        b'UpdateExpression="ADD #count :one"',
        b"".join((
            b'UpdateExpression="SET rssHighWaterKiBAtDispatch = :rss, ',
            b'microvmId = :vm ADD #count :one"',
        )),
    )
    entry = entry.replace(
        b'ExpressionAttributeValues={":one": 1}',
        b"".join((
            b'ExpressionAttributeValues={":one": 1, ":rss": ',
            b"resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, ",
            b'":vm": os.environ["QA_VM_ID"]}',
        )),
    )
    entry = entry.replace(
        b"if lifecycle.ready:\n",
        b"".join((
            b"if lifecycle.ready:\n",
            b'                os.environ["QA_VM_ID"] = lifecycle.microvm_id\n',
        )),
    )
    with zipfile.ZipFile(io.BytesIO(runtime)) as source:
        names = source.namelist()
        if len(names) != len(set(names)) or "qa_entrypoint.py" in names:
            raise GuardError(code="capacity_runtime_layout_mismatch")
        entries = {name: source.read(name) for name in names}
    original_entries: dict[str, JsonValue] = {
        name: hashlib.sha256(data).hexdigest() for name, data in entries.items()
    }
    entries["Dockerfile"] += (
        b"\nCOPY qa_entrypoint.py /app/qa_entrypoint.py\n"
        b'CMD ["python3.12", "/app/qa_entrypoint.py"]\n'
    )
    entries["qa_entrypoint.py"] = entry
    assets = {
        "runtime.zip": archive(entries),
        "router.zip": archive(
            {
                "handler.mjs": handler,
                "phase1800.mjs": duration_handler(handler, 1800),
                "phase1200.mjs": duration_handler(handler, 1200),
            }
        ),
    }
    evidence.mkdir(parents=True, exist_ok=True)
    for name, data in assets.items():
        _ = (evidence / name).write_bytes(data)
    atomic_json(evidence / "template.json", template)
    token = run + "-create"
    create: dict[str, JsonValue] = {
        "StackName": run,
        "ClientRequestToken": token,
        "TemplateBody": json.dumps(template),
        "Parameters": [{"ParameterKey": "BaseVersion", "ParameterValue": base_version}],
        "Capabilities": ["CAPABILITY_NAMED_IAM"],
        "Tags": [
            {"Key": "qa-run", "Value": run},
            {"Key": "project", "Value": "llm-gateway-qa"},
        ],
        "OnFailure": "ROLLBACK",
        "TimeoutInMinutes": 10,
    }
    atomic_json(evidence / "create-stack-input.json", create)
    result: dict[str, JsonValue] = {
        "status": "prepared_not_executed",
        "cloud_verified": False,
        "run": run,
        "creation_token": token,
        "template_sha256": digest(template),
        "runtime_source_sha256": RUNTIME_SHA,
        "router_source_sha256": ROUTER_SHA,
        "fixture_template_sha256": TEMPLATE_SHA,
        "fixture_entry_sha256": ENTRY_SHA,
        "implementation_sha256": {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (
                ROOT / "qa/run_cloud.py",
                ROOT / "qa/cloud_capacity.py",
                ROOT / "qa/cloud_capacity_http.py",
                ROOT / "qa/cloud_capacity_state.py",
                ROOT / "scripts/cleanup.py",
            )
        },
        "original_runtime_entries": original_entries,
        "artifact_sha256": {
            name: hashlib.sha256(data).hexdigest() for name, data in assets.items()
        },
        "uploads": [
            {
                "Bucket": BUCKET,
                "Key": f"qa-capacity/{run}/{name}",
                "local_file": str(evidence / name),
            }
            for name in assets
        ],
        "phase1_seconds": 1800,
        "phase2_seconds": 1200,
        "maximum_live_vms": 3,
        "prior_usd": "3.404736",
        "qa_planning_usd": "3.3928410248",
        "runtime_release_planning_usd": "1.3434093984",
        "combined_planning_usd": "8.1409864232",
        "current_authorized_usd": "10",
        "execution_authorized": False,
        "phase2_update": {"FunctionName": run, "Handler": "phase1200.handler"},
        "required_order": [
            "upload_exact_versions",
            "create_stack",
            "capture_creation",
            "seed_and_readback",
            "warm_three",
            "load",
            "idle300_resume",
            "terminate_phase1_readback",
            "switch_phase1200",
            "natural_expiry_replacement",
            "cleanup_plan",
            "cleanup_execute",
        ],
    }
    atomic_json(evidence / "candidate.json", result)
    return result
