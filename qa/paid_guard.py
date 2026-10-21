"""Local, append-only paid QA ceiling; every dispatched attempt stays reserved."""
# ruff: noqa: INP001 - qa is an existing implicit namespace, not a distribution

from __future__ import annotations

import fcntl
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, ClassVar, Final, Literal, final
from uuid import UUID  # noqa: TC003 - Pydantic resolves UUID fields at runtime

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from llm_gateway.admin_seed import verified_model
from llm_gateway.catalog import Readiness, prepare_call
from llm_gateway.catalog_request import ChatRequest

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

CAP: Final = 5_000_000
type Scenario = Literal["nonstream", "sse", "tool-call", "owner-stream"]
type Amount = Annotated[int, Field(ge=0, le=CAP)]
type Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


@final
class GuardError(ValueError):
    """Safe rejection code without request, credential or filesystem contents."""

    def __init__(self, code: str) -> None:
        """Carry a safe machine-readable code."""
        self.code = code
        super().__init__(code)


class Metadata(BaseModel):
    """No coercion or extensible fields at the disk boundary."""

    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, strict=True, extra="forbid"
    )


class Reservation(Metadata):
    """A reservation is permanent regardless of the unknown downstream outcome."""

    sequence: Annotated[int, Field(ge=1)]
    call_id: UUID
    scenario: Scenario
    fingerprint: Digest
    receipt: Digest
    bound: Amount
    total: Amount


class Head(Metadata):
    """A separately fsynced head detects interrupted writes and tail truncation."""

    sha256: Digest


@dataclass(frozen=True, slots=True)
class State:
    """Validated journal bytes and cumulative metadata."""

    records: tuple[Reservation, ...]
    raw: bytes

    @property
    def total(self) -> int:
        """Return all previously reserved money without refunds."""
        return self.records[-1].total if self.records else 0


def validate_limit(maximum: int) -> None:
    """Allow a lower ceiling but never increase the approved USD5."""
    if type(maximum) is not int or not 0 < maximum <= CAP:
        raise GuardError(code="invalid_limit")


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def initialize(path: Path) -> None:
    """Explicit first-use only; an existing or partially initialized path rejects."""
    path.mkdir(mode=0o700)
    for name, raw in (
        ("lock", b""),
        ("reservations.jsonl", b""),
        ("head.json", Head(sha256=sha256(b"").hexdigest()).model_dump_json().encode()),
    ):
        with os.fdopen(
            os.open(path / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as stream:
            _ = stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    _sync_directory(path)
    _sync_directory(path.parent)


@contextmanager
def _locked(path: Path) -> Generator[None]:
    if path.is_symlink() or not stat.S_ISDIR(path.stat().st_mode):
        raise GuardError(code="invalid_journal_directory")
    with os.fdopen(os.open(path / "lock", os.O_RDWR | os.O_NOFOLLOW), "rb") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise GuardError(code="journal_busy") from error
        for name in ("lock", "reservations.jsonl", "head.json"):
            info = (path / name).lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_mode & 0o077
            ):
                raise GuardError(code="invalid_journal_file")
        if os.fstat(lock.fileno()).st_ino != (path / "lock").stat().st_ino:
            raise GuardError(code="journal_lock_replaced")
        yield


def _read(path: Path) -> State:
    raw = (path / "reservations.jsonl").read_bytes()
    try:
        head = Head.model_validate_json((path / "head.json").read_bytes())
        if head.sha256 != sha256(raw).hexdigest() or (raw and not raw.endswith(b"\n")):
            raise GuardError(code="journal_corrupt")
        records = tuple(
            Reservation.model_validate_json(line) for line in raw.splitlines()
        )
    except ValidationError as error:
        raise GuardError(code="journal_corrupt") from error
    total = 0
    ids: set[UUID] = set()
    for sequence, record in enumerate(records, 1):
        total += record.bound
        if (
            record.sequence != sequence
            or record.total != total
            or record.call_id in ids
        ):
            raise GuardError(code="journal_corrupt")
        ids.add(record.call_id)
    return State(records, raw)


def inspect(path: Path) -> State:
    """Read the cumulative reservation, never implicitly create or repair state."""
    with _locked(path):
        return _read(path)


def reserve_and_call[T](  # noqa: PLR0913, PLR0917 - explicit paid-call boundary
    path: Path,
    config: Path,
    call_id: UUID,
    scenario: Scenario,
    request: ChatRequest,
    invoke: Callable[[ChatRequest], T],
    *,
    authorized: bool,
    maximum: int = CAP,
) -> T:
    """Call HTTP or owner submit once, only after both reservation and head fsync."""
    if authorized is not True:
        raise GuardError(code="not_authorized")
    validate_limit(maximum)
    public_request = ChatRequest.model_validate_json(request.model_dump_json())
    with _locked(path):
        state = _read(path)
        if call_id in {record.call_id for record in state.records}:
            raise GuardError(code="duplicate_call")
        model = verified_model(config, "seed")
        ready = Readiness(
            datetime.now(UTC),
            frozenset({model.credential_reference})
            if model.credential_reference
            else frozenset(),
            bedrock_iam_available=False,
        )
        call = prepare_call(model, public_request, ready)
        proof = model.verification
        if proof is None:
            raise GuardError(code="missing_receipt")
        total = state.total + call.reservation_microdollars
        if total > maximum:
            raise GuardError(code="budget_exhausted")
        reservation = Reservation(
            sequence=len(state.records) + 1,
            call_id=call_id,
            scenario=scenario,
            fingerprint=model.fingerprint(),
            receipt=proof.evidence_sha256,
            bound=call.reservation_microdollars,
            total=total,
        )
        line = (reservation.model_dump_json() + "\n").encode()
        with (path / "reservations.jsonl").open("ab") as stream:
            _ = stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        # Interrupted head replacement leaves a mismatch and blocks all calls.
        with (path / "head.next").open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            _ = stream.write(
                Head(sha256=sha256(state.raw + line).hexdigest())
                .model_dump_json()
                .encode()
            )
            stream.flush()
            os.fsync(stream.fileno())
        _ = (path / "head.next").replace(path / "head.json")
        _sync_directory(path)
    return invoke(public_request)
