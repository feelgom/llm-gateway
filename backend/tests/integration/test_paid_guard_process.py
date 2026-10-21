"""Real competing processes and abrupt termination exercise the OS journal lock."""

import fcntl
import json
import subprocess
import sys
from pathlib import Path

from tests.model_receipt import model_config

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa.paid_guard import initialize, inspect  # noqa: E402

CHILD = """
import os, sys
from pathlib import Path
from uuid import UUID
from qa.paid_guard import GuardError, reserve_and_call
from qa.run_cloud import smoke_plan
path = Path(sys.argv[1])
CONFIG = path.parent / 'seed/config/models.playground.json'
if sys.argv[3] == 'crash':
    real = os.fsync
    def stop(fd):
        real(fd)
        os._exit(17)
    os.fsync = stop
sys.stdin.readline()
try:
    reserve_and_call(path, CONFIG, UUID(sys.argv[2]), 'nonstream',
                     smoke_plan()[0].request,
                     lambda request: print('invoked', flush=True),
                     authorized=True)
except (GuardError, OSError) as error:
    print(type(error).__name__, flush=True)
    sys.exit(2)
"""


def start(path: Path, number: int, mode: str = "call") -> subprocess.Popen[str]:
    if not (path.parent / "seed/config/models.playground.json").exists():
        model_config(path.parent / "seed")
    return subprocess.Popen(  # noqa: S603 - fixed interpreter and local fixture args
        [
            sys.executable,
            "-c",
            CHILD,
            str(path),
            f"00000000-0000-0000-0000-{number:012d}",
            mode,
        ],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish(process: subprocess.Popen[str]) -> tuple[int, str]:
    try:
        output, error = process.communicate("go\n", timeout=10)
        assert error == ""
        return process.returncode, output.strip()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_competing_processes_cannot_overspend(tmp_path: Path) -> None:
    # Given
    path = tmp_path / "paid"
    initialize(path)
    processes = [start(path, number) for number in range(16)]
    # When: release all blocked workers before collecting their outcomes.
    try:
        for process in processes:
            assert process.stdin is not None
            process.stdin.write("go\n")
            process.stdin.flush()
        outcomes = [finish(process) for process in processes]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    # Then: no lost reservation and no callback without a durable record.
    successes = sum(code == 0 for code, _ in outcomes)
    assert 0 < successes <= 8
    assert all(output == "invoked" for code, output in outcomes if code == 0)
    assert inspect(path).total == successes * 568_536


def test_os_lock_denies_other_process(tmp_path: Path) -> None:
    # Given
    path = tmp_path / "paid"
    initialize(path)
    with (path / "lock").open("rb") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        # When
        outcome = finish(start(path, 1))
    # Then
    assert outcome == (2, "GuardError")
    assert inspect(path).total == 0


def test_process_killed_after_journal_fsync_cannot_resume(tmp_path: Path) -> None:
    # Given
    path = tmp_path / "paid"
    initialize(path)
    interrupted = finish(start(path, 1, "crash"))
    assert interrupted == (17, "")
    # When
    resumed = finish(start(path, 2))
    # Then: the old head cannot validate the fsynced reservation, and no caller ran.
    assert resumed == (2, "GuardError")
    record = json.loads((path / "reservations.jsonl").read_bytes())
    assert record["bound"] == 568_536


def test_new_process_preserves_previous_reservations(tmp_path: Path) -> None:
    # Given
    path = tmp_path / "paid"
    initialize(path)
    for number in range(8):
        assert finish(start(path, number)) == (0, "invoked")
    # When
    outcome = finish(start(path, 9))
    # Then
    assert outcome == (2, "GuardError")
    assert inspect(path).total == 4_548_288
