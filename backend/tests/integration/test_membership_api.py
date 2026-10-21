"""Management HTTP scenarios against isolated DynamoDB Local."""

import sys
from functools import partial
from pathlib import Path

import anyio

from llm_gateway.admin import create_app


def test_organization_lifecycle_when_http_and_database_are_real(tmp_path: Path) -> None:
    # Given
    assert callable(create_app)
    root = Path(__file__).resolve().parents[3]
    # When
    result = anyio.run(
        partial(
            anyio.run_process,
            [
                sys.executable,
                str(root / "qa/run_local.py"),
                "--scenario",
                "organization-lifecycle",
                "--evidence",
                str(tmp_path / "lifecycle"),
            ],
            cwd=root,
            check=False,
        )
    )
    # Then
    assert result.returncode == 0, result.stdout + result.stderr


def test_revocation_when_authority_changes_before_commit(tmp_path: Path) -> None:
    # Given
    root = Path(__file__).resolve().parents[3]
    # When
    result = anyio.run(
        partial(
            anyio.run_process,
            [
                sys.executable,
                str(root / "qa/run_local.py"),
                "--scenario",
                "membership-revocation-race",
                "--evidence",
                str(tmp_path / "race"),
            ],
            cwd=root,
            check=False,
        )
    )
    # Then
    assert result.returncode == 0, result.stdout + result.stderr
