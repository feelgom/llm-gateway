"""Paid QA reservations survive restart, malformed state and failed calls."""

import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest

from llm_gateway.catalog_request import ChatRequest
from llm_gateway.entities import AccessDeniedError
from tests.model_receipt import model_config

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from qa import run_cloud  # noqa: E402
from qa.paid_guard import (  # noqa: E402
    GuardError,
    initialize,
    inspect,
    reserve_and_call,
)
from qa.run_cloud import smoke_plan  # noqa: E402

CONFIG = ROOT / "config/models.playground.json"


@pytest.fixture
def journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        sys.modules[__name__], "CONFIG", model_config(tmp_path / "seed")
    )
    monkeypatch.setattr(run_cloud, "CONFIG", CONFIG)
    path = tmp_path / "paid"
    initialize(path)
    return path


def submit(journal: Path, *, authorized: bool = True, limit: int = 5_000_000) -> int:
    return reserve_and_call(
        journal,
        CONFIG,
        uuid4(),
        "nonstream",
        smoke_plan()[0].request,
        lambda request: 1,
        authorized=authorized,
        maximum=limit,
    )


def test_exact_reservation_persists_when_call_succeeds(journal: Path) -> None:
    # Given: a synthetic verified model receipt and a 512-output smoke request.
    # When
    result = submit(journal)
    # Then: ceil((1048576 * 540000 + 512 * 4500000) / 1000000).
    assert result == 1
    assert inspect(journal).total == 568_536


def test_no_invocation_when_not_authorized(journal: Path) -> None:
    # Given / When
    with pytest.raises(GuardError, match="not_authorized"):
        submit(journal, authorized=False)
    # Then
    assert inspect(journal).total == 0


@pytest.mark.parametrize("limit", [0, -1, 5_000_001, True, 1.5])
def test_limit_cannot_increase_or_coerce(journal: Path, limit: int) -> None:
    # Given / When
    with pytest.raises(GuardError, match="invalid_limit"):
        submit(journal, limit=limit)
    # Then
    assert inspect(journal).total == 0


def test_budget_remains_spent_after_restart(journal: Path) -> None:
    # Given
    for _ in range(8):
        submit(journal)
    # When
    with pytest.raises(GuardError, match="budget_exhausted"):
        submit(Path(str(journal)))
    # Then
    assert inspect(journal).total == 4_548_288


def test_unknown_outcome_never_refunds(journal: Path) -> None:
    # Given
    def disconnected(request: ChatRequest) -> None:
        raise TimeoutError

    # When
    with pytest.raises(TimeoutError):
        reserve_and_call(
            journal,
            CONFIG,
            uuid4(),
            "owner-stream",
            smoke_plan()[3].request,
            disconnected,
            authorized=True,
        )
    # Then
    assert inspect(journal).total == 568_536


def test_duplicate_call_id_does_not_dispatch_twice(journal: Path) -> None:
    # Given
    call_id = uuid4()
    request = smoke_plan()[0].request
    reserve_and_call(
        journal,
        CONFIG,
        call_id,
        "nonstream",
        request,
        lambda request: 1,
        authorized=True,
    )
    # When
    with pytest.raises(GuardError, match="duplicate_call"):
        reserve_and_call(
            journal,
            CONFIG,
            call_id,
            "sse",
            request,
            lambda request: pytest.fail("duplicate invoked"),
            authorized=True,
        )
    # Then
    assert inspect(journal).total == 568_536


@pytest.mark.parametrize("damage", ["partial", "truncate", "head", "missing", "extra"])
def test_corrupt_or_interrupted_journal_fails_closed(
    journal: Path, damage: str
) -> None:
    # Given
    submit(journal)
    if damage == "missing":
        (journal / "reservations.jsonl").unlink()
    elif damage == "head":
        (journal / "head.json").write_text("{}")
    elif damage == "extra":
        with (journal / "reservations.jsonl").open("ab") as stream:
            stream.write(b'{"prompt":"private"}\n')
    else:
        (journal / "reservations.jsonl").write_bytes(
            b"{" if damage == "partial" else b""
        )
    # When / Then
    with pytest.raises((GuardError, OSError)):
        submit(journal)


def test_existing_state_cannot_be_reinitialized(journal: Path) -> None:
    # Given
    submit(journal)
    # When
    with pytest.raises(FileExistsError):
        initialize(journal)
    # Then
    assert inspect(journal).total == 568_536


@pytest.mark.parametrize("failure_at", [1, 2, 3])
def test_failed_fsync_never_enters_caller(
    journal: Path, monkeypatch: pytest.MonkeyPatch, failure_at: int
) -> None:
    # Given: only the OS durability seam is fault-injected.
    syncs: list[int] = []
    real_fsync = os.fsync

    def failed_sync(fd: int) -> None:
        syncs.append(fd)
        if len(syncs) == failure_at:
            message = "injected fsync failure"
            raise OSError(message)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", failed_sync)
    # When / Then
    with pytest.raises(OSError, match="injected fsync failure"):
        reserve_and_call(
            journal,
            CONFIG,
            uuid4(),
            "nonstream",
            smoke_plan()[0].request,
            lambda request: pytest.fail("fsync failure dispatched"),
            authorized=True,
        )


def test_journal_contains_only_metadata(journal: Path) -> None:
    # Given
    request = smoke_plan()[0].request.model_copy(deep=True)
    request.messages[0] = request.messages[0].model_copy(
        update={"content": "private-sentinel"}
    )
    # When
    reserve_and_call(
        journal,
        CONFIG,
        uuid4(),
        "nonstream",
        request,
        lambda request: "response-sentinel",
        authorized=True,
    )
    # Then
    raw = (journal / "reservations.jsonl").read_text()
    assert "private-sentinel" not in raw
    assert "response-sentinel" not in raw
    assert set(json.loads(raw)) == {
        "sequence",
        "call_id",
        "scenario",
        "fingerprint",
        "receipt",
        "bound",
        "total",
    }


@pytest.mark.parametrize("damage", ["expired", "fingerprint", "artifact"])
def test_stale_receipt_never_dispatches(
    journal: Path, tmp_path: Path, damage: str
) -> None:
    # Given: an isolated receipt with either stale metadata or missing source files.
    data = json.loads(CONFIG.read_bytes())
    if damage == "expired":
        data["validUntil"] = "2026-10-16T00:00:00Z"
    elif damage == "fingerprint":
        data["modelFingerprint"] = "0" * 64
    config = tmp_path / "config" / "models.playground.json"
    config.parent.mkdir()
    config.write_text(json.dumps(data))
    # When
    with pytest.raises(AccessDeniedError):
        reserve_and_call(
            journal,
            config,
            uuid4(),
            "nonstream",
            smoke_plan()[0].request,
            lambda request: pytest.fail("stale receipt dispatched"),
            authorized=True,
        )
    # Then
    assert inspect(journal).total == 0


@pytest.mark.parametrize(
    "mutation", ["negative", "float", "sequence", "total", "extra"]
)
def test_structurally_invalid_record_rejects_even_with_matching_head(
    journal: Path, mutation: str
) -> None:
    # Given: matching checksum alone cannot make malformed money/schema valid.
    submit(journal)
    data = json.loads((journal / "reservations.jsonl").read_bytes())
    changes = {
        "negative": {"bound": -1},
        "float": {"bound": 1.0},
        "sequence": {"sequence": 2},
        "total": {"total": 0},
        "extra": {"prompt": "private"},
    }
    raw = (json.dumps(data | changes[mutation]) + "\n").encode()
    (journal / "reservations.jsonl").write_bytes(raw)
    (journal / "head.json").write_text(json.dumps({"sha256": sha256(raw).hexdigest()}))
    # When / Then
    with pytest.raises(GuardError, match="journal_corrupt"):
        submit(journal)


def test_missing_journal_never_initializes(tmp_path: Path) -> None:
    # Given / When
    with pytest.raises(FileNotFoundError):
        submit(tmp_path / "missing")
    # Then
    assert not (tmp_path / "missing").exists()


def test_dry_run_includes_existing_reservations(
    journal: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Given: five prior calls leave less than the complete four-call plan requires.
    for _ in range(5):
        submit(journal)
    monkeypatch.setattr(run_cloud, "JOURNAL", journal)
    monkeypatch.setattr(sys, "argv", ["run_cloud.py", "--dry-run"])
    # When
    status = run_cloud.main()
    # Then
    output = json.loads(capsys.readouterr().out)
    assert status == 2
    assert output["prior_microdollars"] == 2_842_680
    assert output["combined_microdollars"] == 5_116_824
    assert output["error"] == "budget_exhausted"
    assert inspect(journal).total == 2_842_680
