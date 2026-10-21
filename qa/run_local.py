"""Run only implemented local scenarios; exit 0 means recorded assertions passed."""

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError


class FixtureReady(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True)
    pid: int
    url: str


class Scenario(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True)
    status: str
    task: int
    description: str


class Arguments(argparse.Namespace):
    list: bool = False
    scenario: str | None = None
    evidence: Path | None = None
    browser_receipt: Path | None = None


class UiRuntime(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, strict=True)
    pid: int
    port: int
    fixture: list[str]


def ui_fixture(evidence: Path) -> None:
    config = Path('.omo/runtime/qa.json').resolve()
    if config.exists():
        current = UiRuntime.model_validate_json(config.read_bytes())
        if current.fixture != ['local-identity', 'local-admin-api']:
            raise RuntimeError('existing config belongs to a different QA fixture')
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex(('127.0.0.1', current.port)) != 0:
                raise RuntimeError('stale QA runtime config requires owned-process cleanup')
        _ = (evidence / 'startup-reused.json').write_text(json.dumps({
            'pid': current.pid, 'port': current.port, 'fixture': current.fixture,
            'status': 'ready_for_browser_not_passed', 'reused': True,
        }, indent=2))
        return
    config.parent.mkdir(parents=True, exist_ok=True)
    with (evidence / 'ui-fixture.log').open('w') as log:
        process = subprocess.Popen(['node', str(Path(__file__).with_name('ui_fixture.mjs')), str(config)],
                                   stdout=log, stderr=log, start_new_session=True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError('UI fixture exited before readiness')
        if config.exists():
            _ = (evidence / 'startup.json').write_text(json.dumps({
                'pid': process.pid, 'fixture': ['local-identity', 'local-admin-api'],
                'configPath': str(config), 'status': 'ready_for_browser_not_passed',
            }, indent=2))
            return
        time.sleep(0.02)
    process.terminate()
    _ = process.wait(timeout=3)
    raise TimeoutError('UI fixture readiness exceeded five seconds')


def provider_contract(evidence: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="provider-fixture-") as temporary:
        ready = Path(temporary) / "ready.json"
        command = [sys.executable, str(Path(__file__).with_name("provider_stub.py")),
                   "--port", "0", "--ready-file", str(ready)]
        with (evidence / "provider.log").open("w") as log:
            process = subprocess.Popen(command, stdout=log, stderr=log)
            config = None
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise RuntimeError("fixture exited before readiness")
                    if ready.exists():
                        try:
                            config = FixtureReady.model_validate_json(ready.read_bytes())
                            break
                        except ValidationError:
                            pass
                    time.sleep(0.02)
                if config is None:
                    raise TimeoutError("fixture readiness exceeded five seconds")
                if config.pid != process.pid:
                    raise RuntimeError("fixture ownership mismatch")
                _ = (evidence / "startup.json").write_text(json.dumps({
                    "pid": process.pid, "url": config.url, "fixture": True,
                    "ready_file_mode": oct(ready.stat().st_mode & 0o777),
                }, indent=2))
                with (evidence / "assertion-process.log").open("w") as checks:
                    _ = subprocess.run([sys.executable, str(Path(__file__).with_name("test_provider_stub.py")),
                                    "--url", config.url, "--evidence", str(evidence)],
                                   stdout=checks, stderr=checks, check=True, timeout=30)
            finally:
                process.terminate()
                forced = False
                try:
                    _ = process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    forced = True
                    process.kill()
                    _ = process.wait(timeout=3)
                port_closed = True
                if config is not None:
                    port = int(config.url.rsplit(":", 1)[1])
                    with socket.socket() as probe:
                        probe.settimeout(1)
                        port_closed = probe.connect_ex(("127.0.0.1", port)) != 0
                _ = (evidence / "cleanup.json").write_text(json.dumps({
                    "pid": process.pid, "returncode": process.returncode,
                    "forced_kill": forced, "port_closed": port_closed,
                    "temporary_directory": temporary,
                }, indent=2))
                if not port_closed:
                    raise RuntimeError("owned fixture port remains open")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--list", action="store_true")
    _ = parser.add_argument("--scenario")
    _ = parser.add_argument("--evidence", type=Path)
    _ = parser.add_argument("--browser-receipt", type=Path)
    args = parser.parse_args(namespace=Arguments())
    if not __debug__:
        parser.error("QA requires Python assertions; remove -O / PYTHONOPTIMIZE")
    scenarios = TypeAdapter(dict[str, Scenario]).validate_json(
        Path(__file__).with_name("scenarios.json").read_bytes())
    if args.list:
        print(json.dumps({name: scenario.model_dump() for name, scenario in scenarios.items()}, indent=2))
        return 0
    if not args.scenario or args.evidence is None:
        parser.error("--scenario and --evidence are required unless --list is used")
    evidence: Path = args.evidence
    evidence.mkdir(parents=True, exist_ok=True)
    if args.scenario in {'ui-shell', 'session-expired'}:
        ui_fixture(evidence)
        print('Local identity/admin fixture ready; Ego browser assertions still required.')
        return 0
    if any(evidence.iterdir()):
        parser.error("evidence directory must be empty; old results cannot prove a new run")
    result: dict[str, str | int | list[str] | dict[str, str]] = {
              "scenario": args.scenario, "started_at": datetime.now(UTC).isoformat(),
              "fixture": ["loopback-provider-stub"], "status": "failed", "exit_code": 1}
    exit_code = 1
    try:
        if args.scenario not in scenarios:
            raise ValueError("unknown scenario")
        if scenarios[args.scenario].status != "implemented":
            raise ValueError("scenario is not implemented")
        if args.scenario in {"all-local", "cross-boundary-faults"}:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from qa.integration_scenarios import run
            result["fixture"] = ["local canonical suites; browser receipt separately required"]
            run(args.scenario, evidence, args.browser_receipt)
        elif args.scenario in {"organization-lifecycle", "membership-revocation-race"}:
            from admin_scenarios import run
            run(args.scenario, evidence)
            result["fixture"] = ["DynamoDB Local", "synthetic Cognito JWKS/directory"]
        elif args.scenario in {"lifecycle-hooks", "stale-generation-and-expired-connection"}:
            from lifecycle_scenarios import run
            run(args.scenario, evidence)
            result["fixture"] = ["DynamoDB Local", "synthetic runtime credential file"]
        elif args.scenario == "provider-stub-contract":
            provider_contract(evidence)
        elif args.scenario in {"budget-reserve-settle", "budget-last-balance-race"}:
            from ledger_scenarios import run
            run(args.scenario, evidence)
            result["fixture"] = ["DynamoDB Local", "synthetic authority/model; no provider calls"]
        elif args.scenario in {"playground-minimum", "playground-minimum-faults", "sdk-examples"}:
            root = Path(__file__).resolve().parents[1]
            selection = "test_success" if args.scenario == "playground-minimum" else "test_fault"
            exports = evidence.resolve() / "router-exports.mjs"
            commands = [
                ["pnpm", "--filter", "@llm-gateway/router", "build"],
                ["pnpm", "--filter", "@llm-gateway/router", "exec", "esbuild",
                 str(root / "qa/local_router_exports.ts"), "--bundle", "--platform=node", "--target=node24",
                 "--format=esm", '--banner:js=import { createRequire } from "node:module"; const require = createRequire(import.meta.url);',
                 "--outfile=" + str(exports)],
                [sys.executable, "-m", "pytest", "qa/test_local_chain.py", "-k", selection,
                 "--tb=short", "--junitxml=" + str(evidence.resolve() / "junit.xml")],
            ]
            if args.scenario == "sdk-examples":
                guide = evidence.resolve() / "guide-examples.mjs"
                commands.insert(2, [
                    "pnpm", "--filter", "@llm-gateway/router", "exec", "esbuild",
                    str(root / "web/src/pages/Guide.tsx"), "--bundle", "--platform=node",
                    "--format=esm", "--outfile=" + str(guide),
                ])
                commands[-1] = [
                    sys.executable, "-m", "pytest", "qa/test_sdk_examples.py",
                    "--tb=short", "--junitxml=" + str(evidence.resolve() / "junit.xml"),
                ]
            environment = os.environ | {"PYTHONPATH": str(root) + ":" + str(root / "backend"),
                "LOCAL_CHAIN_EVIDENCE": str(evidence.resolve()), "PIPELINE_TEST_EVIDENCE": str(evidence.resolve()),
                "GATEWAY_TEST_EVIDENCE": str(evidence.resolve()), "LOCAL_ROUTER_EXPORTS": str(exports)}
            if args.scenario == "sdk-examples":
                environment["SDK_GUIDE_MODULE"] = str(guide)
            receipts = []
            for index, command in enumerate(commands):
                with (evidence / f"command-{index}.log").open("w") as output:
                    completed = subprocess.run(command, cwd=root, env=environment, stdout=output,
                                               stderr=output, timeout=240, check=False)
                receipts.append({"argv": command, "exitCode": completed.returncode})
                (evidence / "commands.json").write_text(json.dumps(receipts, indent=2))
                completed.check_returncode()
            result["fixture"] = ["DynamoDB Local", "PostgreSQL", "synthetic JWT/Secrets/MicroVM", "native Gemini HTTP", "SQS/S3 HTTP"]
        else:
            raise ValueError("scenario has no executable assertions")
        result["status"] = "passed"
        exit_code = 0
    except (AssertionError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        result["error"] = f"{type(error).__name__}: {error}"
    except KeyboardInterrupt:
        result["error"] = "interrupted"
        exit_code = 130
    finally:
        result["exit_code"] = exit_code
        result["finished_at"] = datetime.now(UTC).isoformat()
        result["artifacts"] = {
            str(item.relative_to(evidence)): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in evidence.rglob("*") if item.is_file() and item != evidence / "result.json"
        }
        _ = (evidence / "result.json").write_text(json.dumps(result, indent=2))
        if args.scenario in {"playground-minimum", "playground-minimum-faults"}:
            _ = (evidence / "manifest.json").write_text(json.dumps(result, indent=2))
    print(f"{args.scenario}: {result['status']}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
