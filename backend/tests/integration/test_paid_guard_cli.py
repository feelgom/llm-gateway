"""Real CLI exits distinguish dry-run from unimplemented or rejected execution."""

import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from qa.paid_guard import CAP, Head, Reservation, initialize

from tests.model_receipt import model_config

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def journal(tmp_path: Path) -> Path:
    path = tmp_path / "journal"
    initialize(path)
    return path


@pytest.fixture
def cli(journal: Path) -> list[str]:
    model_config(journal.parent / "seed")
    code = """
import runpy, sys
from pathlib import Path
import qa.cloud_scenarios as scenarios
def audit(event, args):
    if event in {'socket.connect', 'socket.getaddrinfo'}:
        raise AssertionError('dry-run attempted network')
sys.addaudithook(audit)
scenarios.JOURNAL = Path(sys.argv[1])
scenarios.CONFIG = scenarios.JOURNAL.parent / 'seed/config/models.playground.json'
sys.argv = ['qa/run_cloud.py', *sys.argv[2:]]
runpy.run_path('qa/run_cloud.py', run_name='__main__')
"""
    return [sys.executable, "-c", code, str(journal)]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--scenario", "gemini-smoke"],
        ["--scenario", "deployment-state", "--dry-run"],
        ["--scenario", "deployment-denials", "--dry-run"],
        ["--scenario", "capacity-lifecycle-privacy", "--dry-run"],
        ["--dry-run", "--max-reservation-usd", "5.000001"],
        ["--dry-run", "--max-reservation-usd", "NaN"],
        ["--dry-run", "--max-reservation-usd", "1"],
        ["--dry-run", "--max-reservation-usd", "0.0000001"],
        ["--dry-run", "--profile", "default"],
        ["--dry-run", "--region", "us-east-1"],
        ["--dry-run", "--account-id", "000000000000"],
        ["--dry-run", "--initialize-journal"],
    ],
)
def test_rejected_cli_never_reports_cloud_success(
    arguments: list[str], tmp_path: Path, cli: list[str]
) -> None:
    # Given / When
    result = subprocess.run(  # noqa: S603 - fixed interpreter and local fixture args
        [*cli, *arguments, "--evidence", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    # Then
    assert result.returncode == 2
    output = json.loads(result.stdout)
    assert output["status"] == "rejected"
    assert output["invocations"] == 0
    assert output["cloud_verified"] is False
    assert json.loads((tmp_path / "manifest.json").read_text()) == output


def test_dry_run_has_exact_plan_and_cannot_connect_network(
    tmp_path: Path, cli: list[str]
) -> None:
    # When
    result = subprocess.run(  # noqa: S603 - fixed interpreter and local fixture args
        [*cli, "--dry-run", "--max-reservation-usd", "5", "--evidence", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    # Then
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["planned_call_count"] == 4
    assert output["planned_microdollars"] == 2_274_144
    assert output["maximum_microdollars"] == 5_000_000
    assert output["invocations"] == 0
    assert output["cloud_verified"] is False


@pytest.mark.parametrize(
    "invalid",
    [
        ["--unknown-flag"],
        ["--profile"],
        ["--max-reservation-usd"],
        ["--dry-run=private-argument-sentinel"],
    ],
)
def test_parse_failure_replaces_prior_success_evidence(
    tmp_path: Path, invalid: list[str], cli: list[str]
) -> None:
    # Given: a genuine successful dry-run and an unrelated file in the same directory.
    command = [*cli, "--dry-run"]
    initial = subprocess.run(  # noqa: S603 - fixed interpreter and local CLI args
        [*command, "--evidence", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert initial.returncode == 0
    previous = json.loads((tmp_path / "manifest.json").read_text())
    assert previous["planned_microdollars"] == 2_274_144
    note = tmp_path / "unrelated.txt"
    note.write_text("preserve")
    # When: invalid options precede --evidence and fail before that path is parsed.
    failed = subprocess.run(  # noqa: S603 - fixed interpreter and local CLI args
        [*command, *invalid, "--evidence", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    # Then: the current invocation cannot be mistaken for the previous success.
    assert failed.returncode == 2
    current = json.loads((tmp_path / "manifest.json").read_text())
    assert current == {
        "status": "rejected",
        "invocations": 0,
        "cloud_verified": False,
        "error": "invalid_arguments",
    }
    assert json.loads(failed.stdout) == current
    assert "private-argument-sentinel" not in failed.stdout + failed.stderr
    assert note.read_text() == "preserve"


@pytest.mark.parametrize("prior", [CAP - 1, CAP])
def test_dry_run_rejects_exhausted_fixture_journal(
    tmp_path: Path, journal: Path, cli: list[str], prior: int
) -> None:
    record = Reservation(
        sequence=1,
        call_id=UUID(int=1),
        scenario="nonstream",
        fingerprint="a" * 64,
        receipt="b" * 64,
        bound=prior,
        total=prior,
    )
    raw = (record.model_dump_json() + "\n").encode()
    (journal / "reservations.jsonl").write_bytes(raw)
    (journal / "head.json").write_text(
        Head(sha256=sha256(raw).hexdigest()).model_dump_json()
    )
    result = subprocess.run(  # noqa: S603 - isolated journal and fixed local CLI
        [*cli, "--dry-run", "--evidence", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 2
    output = json.loads(result.stdout)
    assert output["error"] == "budget_exhausted"
    assert output["prior_microdollars"] == prior
    assert output["combined_microdollars"] > CAP
    assert output["invocations"] == 0
    assert output["cloud_verified"] is False
    assert json.loads((tmp_path / "manifest.json").read_text()) == output
    assert (journal / "reservations.jsonl").read_bytes() == raw
