"""Start/stop the owned loopback product chain, with explicit resource receipts."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".omo/runtime/local-chain.json"


class LocalServiceError(RuntimeError):
    """An owned service cannot start or stop under the current local state."""


COMPOSE = [
    "docker",
    "compose",
    "--project-name",
    "gateway-local-" + hashlib.sha256(str(ROOT).encode()).hexdigest()[:10],
    "-f",
    str(ROOT / "runtime/compose.yaml"),
]


def main() -> int:
    action = sys.argv[1]
    STATE.parent.mkdir(parents=True, exist_ok=True)
    ready = STATE.with_suffix(".ready.json")
    stop = ready.with_suffix(".stop")
    if action == "down":
        if not STATE.exists():
            print("No owned local chain state")
            return 0
        state = json.loads(STATE.read_text())
        stop.touch()
        deadline = time.monotonic() + 40
        while True:
            status = subprocess.run(
                ["ps", "-p", str(state["pid"]), "-o", "stat="],
                capture_output=True,
                text=True,
                check=False,
            )
            if status.returncode != 0 or status.stdout.strip().startswith("Z"):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    "owned service did not stop; containers retained for investigation"
                )
            time.sleep(0.1)
        try:
            subprocess.run([*COMPOSE, "down"], check=True, timeout=60)
        except subprocess.SubprocessError:
            raise SystemExit(
                "owned service stopped but compose down failed; containers may remain"
                " and owned state is retained; once Docker is reachable, run"
                " local-down again"
            ) from None
        Path(state["evidence"], "service-cleanup.json").write_text(
            json.dumps(
                {"pid": state["pid"], "processExited": True, "composeDownExit": 0}
            )
        )
        STATE.unlink()
        ready.unlink(missing_ok=True)
        stop.unlink(missing_ok=True)
        return 0
    if action != "up" or STATE.exists():
        raise LocalServiceError(
            "invalid action or existing owned state; run local-down first"
        )
    node = subprocess.check_output(["node", "--version"], text=True, timeout=10).strip()
    if not node.startswith("v24."):
        raise SystemExit(f"Expected Node 24.x, got {node}; no containers started")
    evidence = (
        Path(
            os.environ.get("E", str(ROOT / ".omo/evidence/local-chain-service"))
        ).resolve()
        / "local-service"
    )
    evidence.mkdir(parents=True, exist_ok=True)
    if any(evidence.iterdir()):
        raise LocalServiceError("local service evidence must be fresh")
    subprocess.run([*COMPOSE, "up", "--detach", "--wait"], check=True, timeout=90)

    def port(service: str, number: str) -> str:
        result = subprocess.check_output(
            [*COMPOSE, "port", service, number], text=True, timeout=10
        )
        return result.strip().rsplit(":", 1)[1]

    try:
        subprocess.run(
            ["pnpm", "--filter", "@llm-gateway/router", "build"], check=True, timeout=60
        )
        subprocess.run(
            ["pnpm", "--filter", "@llm-gateway/web", "build"], check=True, timeout=60
        )
        exports = evidence / "router-exports.mjs"
        subprocess.run(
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
                '--banner:js=import { createRequire } from "node:module"; const require = createRequire(import.meta.url);',
                "--outfile=" + str(exports),
            ],
            check=True,
            timeout=60,
        )
        environment = os.environ | {
            "PYTHONPATH": str(ROOT) + ":" + str(ROOT / "backend"),
            "LOCAL_ROUTER_EXPORTS": str(exports),
            "LOCAL_SERVICE_READY": str(ready),
            "LOCAL_DATABASE_ENDPOINT": "http://127.0.0.1:" + port("dynamodb", "8000"),
            "LOCAL_DATABASE_URL": "postgresql://postgres:local-synthetic-only@127.0.0.1:"
            + port("postgres", "5432")
            + "/gateway_local",
            "LOCAL_CHAIN_EVIDENCE": str(evidence),
            "PIPELINE_TEST_EVIDENCE": str(evidence),
        }
        environment.pop("AWS_PROFILE", None)
        ready.unlink(missing_ok=True)
        stop.unlink(missing_ok=True)
        with (evidence / "service.log").open("w") as log:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-s",
                    "qa/local_service_case.py",
                    "--tb=short",
                ],
                cwd=ROOT,
                env=environment,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        STATE.write_text(json.dumps({"pid": process.pid, "evidence": str(evidence)}))
        deadline = time.monotonic() + 30
        while not ready.exists():
            if process.poll() is not None:
                raise LocalServiceError("local service exited; inspect service.log")
            if time.monotonic() >= deadline:
                raise TimeoutError("local service readiness deadline; run local-down")
            time.sleep(0.05)
        print(ready.read_text())
        return 0
    except (OSError, RuntimeError, subprocess.SubprocessError):
        if not STATE.exists():
            subprocess.run([*COMPOSE, "down"], check=True, timeout=60)
        raise


if __name__ == "__main__":
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with STATE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise SystemExit(main())
