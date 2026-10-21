"""Wire-level assertions for the synthetic fixture, invoked by run_local.py."""

import argparse
import json
import socket
import subprocess
import time
from pathlib import Path
from typing import IO, ClassVar

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class FunctionDelta(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    arguments: str


class ToolDelta(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    function: FunctionDelta


class Delta(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    content: str | None = None
    tool_calls: tuple[ToolDelta, ...] = ()


class Choice(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    message: Delta | None = None
    delta: Delta = Field(default_factory=Delta)


class Completion(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    choices: tuple[Choice, ...]
    usage: dict[str, int] | None = None


class Arguments(argparse.Namespace):
    url: str = ""
    evidence: Path = Path()


def curl_probe(url: str, evidence: Path, name: str, *, body: str = '{"stream":false}',
               mode: str = "success", streaming: bool = False,
               deadline: str = "4") -> tuple[int, str]:
    command = ["curl", "--silent", "--show-error", "--noproxy", "*", "--include",
               "--max-time", deadline, "--no-buffer", "--request", "POST",
               "--header", "Content-Type: application/json",
               "--header", f"X-Fixture-Mode: {mode}", "--data-binary", "@-",
               f"{url}/v1/chat/completions"]
    started = time.monotonic()
    timeline: list[dict[str, float | str]] = []
    process: subprocess.Popen[str]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        assert process.stdin is not None and process.stdout is not None
        stdout: IO[str] = process.stdout
        _ = process.stdin.write('{"stream":true}' if streaming else body)
        process.stdin.close()
        lines: list[str] = []
        for line in iter(stdout.readline, ""):
            lines.append(line)
            if line.startswith("data: "):
                timeline.append({"elapsed_seconds": time.monotonic() - started, "event": line.strip()})
        _ = process.wait(timeout=5)
        assert process.stderr is not None
        stderr_stream: IO[str] = process.stderr
        stderr = stderr_stream.read()
    output = "".join(lines)
    _ = (evidence / f"{name}.http").write_text(output)
    _ = (evidence / f"{name}.json").write_text(json.dumps({
        "invocation": command, "stdin_kind": "synthetic", "exit_code": process.returncode,
        "elapsed_seconds": time.monotonic() - started, "events": timeline, "stderr": stderr,
    }, indent=2))
    return process.returncode, output


def run_contract(url: str, evidence: Path) -> None:
    passed: list[str] = []
    code, output = curl_probe(url, evidence, "nonstream")
    assert code == 0 and "HTTP/1.1 200" in output
    first_body = output.split("\n\n", 1)[1]
    payload = Completion.model_validate_json(first_body)
    assert payload.choices[0].message is not None
    assert payload.choices[0].message.content == "fixture hello"
    assert payload.usage is not None and payload.usage["total_tokens"] == 10
    passed.append("nonstream")

    code, output = curl_probe(url, evidence, "nonstream-missing-usage", mode="missing-usage")
    assert code == 0 and "HTTP/1.1 200" in output
    assert "usage" not in json.loads(output.split("\n\n", 1)[1])
    passed.append("nonstream-missing-usage")

    for mode in ("success", "tool-fragments", "missing-usage", "stream-error", "disconnect"):
        code, output = curl_probe(url, evidence, mode, mode=mode, streaming=True)
        assert "HTTP/1.1 200" in output and "text/event-stream" in output
        events = [line[6:] for line in output.splitlines() if line.startswith("data: ")]
        assert events
        if mode == "disconnect":
            assert code == 18 and len(events) == 1 and "[DONE]" not in output
        else:
            assert code == 0
            if mode == "stream-error":
                assert "synthetic_stream_failure" in output and "[DONE]" not in output
            else:
                assert events[-1] == "[DONE]" and events.count("[DONE]") == 1
        if mode == "success":
            timeline = TypeAdapter(dict[str, list[dict[str, float | str]] | str | float | list[str]]).validate_json(
                (evidence / f"{mode}.json").read_bytes())["events"]
            assert isinstance(timeline, list)
            first, last = timeline[0], timeline[-1]
            assert isinstance(first, dict) and isinstance(last, dict)
            assert float(last["elapsed_seconds"]) - float(first["elapsed_seconds"]) >= 0.25
        if mode == "tool-fragments":
            fragments = [call.function.arguments for event in events[:-1]
                         for choice in Completion.model_validate_json(event).choices
                         for call in choice.delta.tool_calls]
            assert len(fragments) == 2 and json.loads("".join(fragments)) == {"city": "Seoul"}
            for fragment in fragments:
                try:
                    json.loads(fragment)
                except json.JSONDecodeError:
                    continue
                raise AssertionError("tool fragment unexpectedly forms complete JSON")
        if mode == "missing-usage":
            assert all("usage" not in json.loads(event) for event in events[:-1])
        passed.append(mode)

    for name, body, mode, status in (
        ("provider-error", "{}", "provider-error", 503),
        ("malformed-json", "{", "success", 400),
        ("invalid-shape", "[]", "success", 400),
        ("invalid-stream", '{"stream":"true"}', "success", 400),
        ("body-limit", "x" * 65_537, "success", 413),
        ("unknown-mode", "{}", "unknown", 400),
    ):
        code, output = curl_probe(url, evidence, name, body=body, mode=mode)
        assert code == 0 and f"HTTP/1.1 {status}" in output
        assert "error" in json.loads(output.split("\n\n", 1)[1])
        passed.append(name)

    code, output = curl_probe(url, evidence, "cancel", streaming=True, deadline="0.05")
    assert code == 28 and "[DONE]" not in output
    code, output = curl_probe(url, evidence, "after-cancel")
    assert code == 0 and output.split("\n\n", 1)[1] == first_body
    passed.append("cancel-followed-by-fresh-request")

    port = int(url.rsplit(":", 1)[1])
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
        client.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nContent-Length: 12\r\n\r\n{")
        response = b""
        while chunk := client.recv(4096):
            response += chunk
    elapsed = time.monotonic() - started
    _ = (evidence / "incomplete-body.http").write_bytes(response)
    assert b"408 Request Timeout" in response and elapsed < 3
    passed.append("bounded-incomplete-body")
    _ = (evidence / "assertions.json").write_text(json.dumps({
        "passed": passed, "count": len(passed), "fixture_only": True,
        "incomplete_body_seconds": elapsed,
    }, indent=2))
    print(f"{len(passed)} fixture assertion groups passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--url", required=True)
    _ = parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args(namespace=Arguments())
    if not __debug__:
        parser.error("fixture assertions require Python without -O")
    run_contract(args.url, args.evidence)
