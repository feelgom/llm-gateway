"""Hermetic refusal regressions for local_service.py; no real Docker, Node or service."""

import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

Run = Callable[..., subprocess.CompletedProcess[str]]
FAKES = {
    "docker": 'echo "$*" >> "$CALLS"; exit "$DOCKER_EXIT"',
    "node": 'echo "$NODE_VERSION"',
    "pnpm": "exit 1",
}


@pytest.fixture
def run(tmp_path: Path) -> Run:
    """Run a private copy: ROOT, owned state and compose project all sit in tmp_path."""
    script = tmp_path / "qa/local_service.py"
    script.parent.mkdir()
    shutil.copy(Path(__file__).with_name("local_service.py"), script)
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, body in FAKES.items():
        (tools / name).write_text("#!/bin/sh\n" + body + "\n")
        (tools / name).chmod(0o755)

    def invoke(
        action: str, *, docker_exit: int = 0, node: str = "v24.0.0"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), action],
            cwd=tmp_path,
            env={
                "PATH": f"{tools}:/usr/bin:/bin",
                "CALLS": str(tmp_path / "docker-calls"),
                "DOCKER_EXIT": str(docker_exit),
                "NODE_VERSION": node,
                "E": str(tmp_path / "evidence"),
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    return invoke


def test_down_retains_owned_state_until_compose_down_succeeds(
    tmp_path: Path, run: Run
) -> None:
    exited = subprocess.Popen([sys.executable, "-c", ""])
    exited.wait()
    evidence = tmp_path / "evidence/local-service"
    evidence.mkdir(parents=True)
    state = tmp_path / ".omo/runtime/local-chain.json"
    state.parent.mkdir(parents=True)
    recorded = json.dumps({"pid": exited.pid, "evidence": str(evidence)})
    state.write_text(recorded)
    receipt = evidence / "service-cleanup.json"
    calls = tmp_path / "docker-calls"

    unreachable = run("down", docker_exit=1)

    assert unreachable.returncode == 1
    assert "Traceback" not in unreachable.stderr
    assert "owned state is retained" in unreachable.stderr
    assert "run local-down again" in unreachable.stderr
    assert state.read_text() == recorded
    assert not receipt.exists()

    assert run("up").returncode != 0
    assert " up " not in calls.read_text()
    assert state.read_text() == recorded

    assert run("down").returncode == 0
    assert not state.exists()
    assert json.loads(receipt.read_text()) == {
        "pid": exited.pid,
        "processExited": True,
        "composeDownExit": 0,
    }


def test_up_checks_node_major_before_starting_containers(
    tmp_path: Path, run: Run
) -> None:
    calls = tmp_path / "docker-calls"

    refused = run("up", node="v26.7.0")

    assert refused.returncode == 1
    assert len(refused.stderr.splitlines()) == 1
    assert "Expected Node 24.x, got v26.7.0" in refused.stderr
    assert "Expected Node 24.x, got v22.14.0" in run("up", node="v22.14.0").stderr
    assert not calls.exists()
    assert not (tmp_path / ".omo/runtime/local-chain.json").exists()

    run("up", node="v24.0.0")

    assert " up --detach --wait" in calls.read_text()
