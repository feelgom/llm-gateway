"""Collect metadata from the fixed 24-by-3 SSE scenario over native HTTP."""
# ruff: noqa: INP001

from __future__ import annotations

import time
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, ClassVar, Final
from uuid import uuid4

import anyio
import httpx
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError
from qa.paid_guard import GuardError
from scripts.preflight import atomic_json

if TYPE_CHECKING:
    from pathlib import Path

STREAMS: Final = 24
MINIMUM_STREAM_SECONDS: Final = 20


class Delta(BaseModel):
    """Parse only content presence, without persisting provider text."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    content: str | None = None


class Choice(BaseModel):
    """Require a completion marker independently from transport termination."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    delta: Delta = Delta()
    finish_reason: str | None = None


class Chunk(BaseModel):
    """Bound the structural SSE fields consumed by the collector."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    choices: tuple[Choice, ...]


@dataclass(frozen=True, slots=True)
class Collector:
    """Keep the bearer credential out of repr and persisted metadata."""

    url: str
    key: str = field(repr=False)
    evidence: Path

    async def run(self) -> dict[str, JsonValue]:
        """Persist partial observations even when a round fails or is cancelled."""
        results: list[JsonValue] = []
        overflow: list[JsonValue] = []
        passed = False
        self.evidence.mkdir(parents=True, exist_ok=True)
        try:
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(retries=0),
                timeout=httpx.Timeout(30, connect=5, read=900),
                follow_redirects=False,
                trust_env=False,
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=32),
                headers={"Authorization": "Bearer " + self.key},
            ) as client:
                for round_id in range(3):
                    await self.round(client, round_id, results, overflow)
            passed = True
        finally:
            atomic_json(
                self.evidence / "capacity-http.json",
                {
                    "passed": passed,
                    "cloud_verified": False,
                    "streams": results,
                    "overflow": overflow,
                },
            )
        return {
            "status": "http_capacity_passed",
            "streams": len(results),
            "rounds": 3,
            "cloud_verified": False,
        }

    async def round(
        self,
        client: httpx.AsyncClient,
        round_id: int,
        results: list[JsonValue],
        overflow: list[JsonValue],
    ) -> None:
        """Probe overflow only after every stream has delivered content."""
        events = [anyio.Event() for _ in range(STREAMS)]
        records: list[dict[str, JsonValue]] = []

        async def stream(index: int) -> None:
            started = time.monotonic()
            record: dict[str, JsonValue] = {
                "round": round_id,
                "index": index,
                "status": None,
                "done": False,
                "finished": False,
                "chunks": 0,
                "first_ms": None,
                "first_to_last_data_ms": None,
                "error": None,
            }
            records.append(record)
            results.append(record)
            try:
                async with client.stream(
                    "POST",
                    self.url.rstrip("/") + "/v1/chat/completions",
                    json={
                        "model": "fixture",
                        "messages": [
                            {
                                "role": "user",
                                "content": "qa-prompt-canary-" + uuid4().hex,
                            }
                        ],
                        "stream": True,
                        "max_completion_tokens": 512,
                    },
                ) as response:
                    record["status"] = response.status_code
                    await consume(response, record, events[index], started)
            except (httpx.HTTPError, GuardError, ValidationError) as error:
                record["error"] = (
                    str(error)
                    if isinstance(error, GuardError)
                    else type(error).__name__
                )
            finally:
                events[index].set()

        async def probe() -> None:
            for event in events:
                await event.wait()
            if any(
                record["error"] is not None or record["first_ms"] is None
                for record in records
            ):
                return
            response = await client.post(
                self.url.rstrip("/") + "/v1/chat/completions",
                json={
                    "model": "fixture",
                    "messages": [{"role": "user", "content": "qa-overflow"}],
                    "stream": True,
                    "max_completion_tokens": 512,
                },
            )
            overflow.append({"round": round_id, "status": response.status_code})

        async with anyio.create_task_group() as tasks:
            for index in range(STREAMS):
                _ = tasks.start_soon(stream, index)
            _ = tasks.start_soon(probe)
        if len(records) != STREAMS or any(row["error"] is not None for row in records):
            raise GuardError(code="capacity_round_failed")
        if not overflow or overflow[-1] != {"round": round_id, "status": 429}:
            raise GuardError(code="capacity_overflow_failed")


async def consume(
    response: httpx.Response,
    record: dict[str, JsonValue],
    event: anyio.Event,
    started: float,
) -> None:
    """Validate the wire stream while retaining timing and counts only."""
    if response.status_code != HTTPStatus.OK or "content-type" not in response.headers:
        raise GuardError(code="capacity_stream_headers")
    if response.headers["content-type"].split(";")[0] != "text/event-stream":
        raise GuardError(code="capacity_stream_type")
    first: float | None = None
    last_data: float | None = None
    done = False
    finished = False
    chunks = 0
    async for line in response.aiter_lines():
        if line.startswith("event: error") or (done and line.startswith("data: ")):
            raise GuardError(code="capacity_stream_error")
        if not line.startswith("data: "):
            continue
        if line == "data: [DONE]":
            done = True
            continue
        chunk = Chunk.model_validate_json(line[6:])
        last_data = time.monotonic()
        finished |= any(choice.finish_reason is not None for choice in chunk.choices)
        if any(choice.delta.content for choice in chunk.choices):
            chunks += 1
            first = first if first is not None else last_data
            record["chunks"] = chunks
            record["first_ms"] = round((first - started) * 1000)
            event.set()
    record.update(done=done, finished=finished)
    if first is None or last_data is None or not done or not finished:
        raise GuardError(code="capacity_incomplete_stream")
    record["first_to_last_data_ms"] = round((last_data - first) * 1000)
    if last_data - first < MINIMUM_STREAM_SECONDS:
        raise GuardError(code="capacity_stream_too_short")
