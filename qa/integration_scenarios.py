"""Local acceptance aggregation; component success never implies browser success."""

import hashlib
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Final

from pydantic import JsonValue, TypeAdapter

from qa.integration_receipts import (
    BROWSER_SCENARIOS,
    ROOT,
    command,
    source_digest,
    source_files,
    validate_browser,
    validate_junit,
)

FAULT_FILES: Final = (
    "qa/test_local_chain.py",
    "qa/test_runtime_kill.py",
    "qa/test_local_chain_intake.py",
    "backend/tests/integration/test_gateway_concurrency.py",
    "backend/tests/integration/test_gateway_ownership.py",
    "backend/tests/integration/test_playground_admin_races.py",
    "backend/tests/integration/test_usage_pipeline.py",
    "backend/tests/integration/test_pipeline_races.py",
    "backend/tests/integration/test_pipeline_retention.py",
    "backend/tests/integration/test_providers.py",
)
LOCAL_FILES: Final = FAULT_FILES + (
    "qa/test_sdk_examples.py",
    "qa/test_provider_api_stub.py",
    "qa/test_bedrock_wire.py",
    "backend/tests/integration/test_admin_runtime.py",
    "backend/tests/integration/test_playground_admin.py",
    "backend/tests/integration/test_model_admin.py",
    "backend/tests/integration/test_account_admin.py",
    "backend/tests/integration/test_account_budget.py",
    "backend/tests/integration/test_account_budget_pipeline.py",
    "backend/tests/integration/test_admin_usage.py",
    "backend/tests/integration/test_usage_summary.py",
    "backend/tests/integration/test_audit_wire.py",
    "backend/tests/integration/test_gemini_settlement.py",
    "backend/tests/integration/test_dsql.py",
    "backend/tests/integration/test_dsql_roles.py",
    "backend/tests/integration/test_dsql_connections.py",
)
CLI_SCENARIOS: Final = (
    "provider-stub-contract",
    "organization-lifecycle",
    "membership-revocation-race",
    "budget-reserve-settle",
    "budget-last-balance-race",
    "lifecycle-hooks",
    "stale-generation-and-expired-connection",
)


def run(scenario: str, evidence: Path, browser_receipt: Path | None) -> None:
    evidence = evidence.resolve()
    source = source_digest()
    _ = (evidence / "source-files.json").write_text(
        json.dumps(
            {
                str(item.relative_to(ROOT)): hashlib.sha256(
                    item.read_bytes()
                ).hexdigest()
                for item in source_files()
            },
            indent=2,
        )
    )
    errors: list[str] = []
    manifest: dict[str, JsonValue] = {
        "schema_version": 1,
        "scenario": scenario,
        "source_sha256": source,
        "cli_backend": "failed",
        "browser": "not_run",
        "status": "incomplete",
        "required_browser_scenarios": list(BROWSER_SCENARIOS),
    }
    faults: dict[str, JsonValue] = {
        "status": "not_run",
        "canonical_suites": list(FAULT_FILES),
    }
    privacy: dict[str, JsonValue] = {
        "status": "not_run",
        "scope": "DDB/SQL/archive and provider/runtime error logs; browser separate",
    }
    exports, guide = evidence / "router-exports.mjs", evidence / "guide-examples.mjs"
    environment = os.environ | {
        "PYTHONPATH": str(ROOT) + ":" + str(ROOT / "backend"),
        "LOCAL_CHAIN_EVIDENCE": str(evidence),
        "PIPELINE_TEST_EVIDENCE": str(evidence),
        "GATEWAY_TEST_EVIDENCE": str(evidence),
        "LOCAL_ROUTER_EXPORTS": str(exports),
        "SDK_GUIDE_MODULE": str(guide),
        "AWS_EC2_METADATA_DISABLED": "true",
        "PYTEST_ADDOPTS": "",
    }
    try:
        command(
            ["pnpm", "--filter", "@llm-gateway/router", "build"],
            evidence / "build-router",
            environment,
        )
        command(
            [
                "pnpm",
                "--filter",
                "@llm-gateway/router",
                "exec",
                "esbuild",
                str(ROOT / "qa/local_router_exports.ts"),
                "--bundle",
                "--platform=node",
                "--target=node24",
                "--format=esm",
                '--banner:js=import { createRequire } from "node:module"; '
                + "const require = createRequire(import.meta.url);",
                "--outfile=" + str(exports),
            ],
            evidence / "bundle-router",
            environment,
        )
        if scenario == "all-local":
            command(
                [
                    "pnpm",
                    "--filter",
                    "@llm-gateway/router",
                    "exec",
                    "esbuild",
                    str(ROOT / "web/src/pages/Guide.tsx"),
                    "--bundle",
                    "--platform=node",
                    "--format=esm",
                    "--outfile=" + str(guide),
                ],
                evidence / "bundle-guide",
                environment,
            )
        required_cli = (
            CLI_SCENARIOS
            if scenario == "all-local"
            else (
                "membership-revocation-race",
                "stale-generation-and-expired-connection",
            )
        )
        for name in required_cli:
            output = evidence / name
            command(
                [
                    sys.executable,
                    str(ROOT / "qa/run_local.py"),
                    "--scenario",
                    name,
                    "--evidence",
                    str(output),
                ],
                evidence / ("invoke-" + name),
                environment,
            )
            receipt = TypeAdapter(dict[str, JsonValue]).validate_json(
                (output / "result.json").read_bytes()
            )
            assert receipt["status"] == "passed" and receipt["exit_code"] == 0
            artifacts = TypeAdapter(dict[str, str]).validate_python(
                receipt["artifacts"]
            )
            assert artifacts, f"{name}: no artifacts"
            for artifact, expected in artifacts.items():
                assert (
                    hashlib.sha256((output / artifact).read_bytes()).hexdigest()
                    == expected
                )
        files = LOCAL_FILES if scenario == "all-local" else FAULT_FILES
        command(
            [
                sys.executable,
                "-m",
                "pytest",
                "--rootdir=" + str(ROOT),
                *files,
                "--collect-only",
                "-q",
            ],
            evidence / "collection",
            environment,
        )
        collected = [
            line
            for line in (evidence / "collection/stdout.log").read_text().splitlines()
            if any(line.startswith(file + "::") for file in files)
        ]
        assert {node.split("::")[0] for node in collected} == set(files), (
            "suite omitted during collection"
        )
        _ = (evidence / "collected.json").write_text(json.dumps(collected, indent=2))
        faults["status"] = "incomplete"
        privacy["status"] = "unverified"
        command(
            [
                sys.executable,
                "-m",
                "pytest",
                "--rootdir=" + str(ROOT),
                *files,
                "--tb=short",
                "--basetemp=" + str(evidence / "pytest-tmp"),
                "--junitxml=" + str(evidence / "junit.xml"),
            ],
            evidence / "pytest",
            environment,
            3600,
        )
        passed = validate_junit(evidence / "junit.xml", collected)
        manifest["cli_backend"] = "passed"
        manifest["tests"] = list(passed)
        observations: list[Path] = []
        for item in evidence.glob("*.json"):
            data: JsonValue = TypeAdapter[JsonValue](JsonValue).validate_json(
                item.read_bytes()
            )
            if isinstance(data, dict) and "privacyMatches" in data:
                assert data["privacyMatches"] == 0, (
                    "durable-store privacy canary leaked"
                )
                assert data.get("requestId") and data.get("attemptId")
                observations.append(item)
        assert observations, "missing durable-store privacy observations"
        assert any(
            "test_provider_exception_content_is_private" in name for name in passed
        )
        assert any("test_errors_do_not_leak" in name for name in passed)
        privacy.update(
            status="passed",
            artifacts=[item.name for item in observations],
            assertions=[
                name
                for name in passed
                if "test_errors_do_not_leak" in name
                or "test_provider_exception_content_is_private" in name
            ],
        )
        faults["executed_tests"] = list(passed)
        assert any("test_sigkill_after_reserved" in name for name in passed)
        assert any("test_sigkill_after_dispatched" in name for name in passed)
        fault_assertions: dict[str, JsonValue] = {
            boundary: [name for name in passed if test in name]
            for boundary, test in (
                ("reserved_kill_release_provider0", "test_sigkill_after_reserved"),
                ("dispatched_kill_unknown_provider1", "test_sigkill_after_dispatched"),
                ("client_disconnect_unknown_provider1", "test_fault_client_disconnect"),
                ("settlement_failure_no_DONE_provider1", "test_fault_settlement_write"),
                (
                    "revoked_member_atomic_denial",
                    "test_revoked_member_before_key_commit_is_atomic",
                ),
                ("duplicate_sink_revision_fence", "test_replay_revision_out_of_order"),
                (
                    "stale_generation_provider0",
                    "test_stale_runtime_cannot_call_provider",
                ),
                (
                    "private_error_canary_absent",
                    "test_provider_exception_content_is_private",
                ),
            )
        }
        assert all(fault_assertions.values()), "required fault assertion omitted"
        faults["assertions"] = fault_assertions
        faults["status"] = "passed"
    except (
        AssertionError,
        OSError,
        ValueError,
        ET.ParseError,
        subprocess.SubprocessError,
    ) as error:
        errors.append(f"{type(error).__name__}: {error}")
    except KeyboardInterrupt:
        errors.append("interrupted")
        raise
    finally:
        stable = source_digest() == source
        manifest["source_stable"] = stable
        if not stable:
            errors.append("source changed during execution")
        if scenario == "all-local":
            try:
                assert browser_receipt is not None, (
                    "same-space Ego browser receipt required"
                )
                manifest["browser_receipt_path"] = str(browser_receipt.resolve())
                receipt = validate_browser(browser_receipt, source)
                manifest["browser"] = "passed"
                manifest["browser_receipt"] = receipt.model_dump()
            except (AssertionError, OSError, ValueError) as error:
                manifest["browser"] = "incomplete"
                errors.append(f"{type(error).__name__}: {error}")
        if (
            not errors
            and manifest["cli_backend"]
            == faults["status"]
            == privacy["status"]
            == "passed"
        ):
            manifest["status"] = "passed"
        manifest["errors"] = list(errors)
        _ = (evidence / "privacy-scan.json").write_text(json.dumps(privacy, indent=2))
        _ = (evidence / "fault-matrix.json").write_text(json.dumps(faults, indent=2))
        _ = (evidence / "local-manifest.json").write_text(
            json.dumps(manifest, indent=2)
        )
    assert not errors, "; ".join(errors)
