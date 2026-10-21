import hashlib
import json
import os
import signal
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Final

from pydantic import BaseModel, ConfigDict, JsonValue

ROOT: Final = Path(__file__).resolve().parents[1]
BROWSER_SCENARIOS: Final = (
    "ui-shell",
    "session-expired",
    "organization-ui",
    "organization-ui-denials",
    "key-model-budget-ui",
    "policy-ui-errors",
    "usage-dashboard",
    "usage-dashboard-errors",
    "playground-stream",
    "playground-errors-and-stop",
    "all-local-ui",
)


class BrowserCase(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, strict=True, extra="forbid"
    )
    scenario: str
    task_space: str
    status: str
    assertions: dict[str, bool]
    artifacts: dict[str, str]


class BrowserReceipt(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, strict=True, extra="forbid"
    )
    schema_version: int
    source_sha256: str
    build_sha256: str
    finished_at: str
    tool: str
    cases: list[BrowserCase]


def digest_files(paths: list[Path], base: Path) -> str:
    return hashlib.sha256(
        json.dumps(
            {
                str(path.relative_to(base)): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in sorted(paths)
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


def source_files() -> list[Path]:
    names = (
        subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=ROOT,
        )
        .decode()
        .split("\0")
    )
    prefixes = (
        "backend/src/",
        "backend/tests/",
        "router/src/",
        "web/src/",
        "qa/",
        "contracts/",
        "config/",
    )
    excluded = ("test_cloud", "test_paid", "cloud_", "run_cloud", "paid_guard")
    return sorted(
        ROOT / name
        for name in set(names)
        if name
        and (
            name.startswith(prefixes)
            or name == "scripts/bootstrap.py"
            or (
                name.startswith(("backend/", "router/", "web/"))
                and name.count("/") == 1
            )
            or "/" not in name
        )
        and not Path(name).name.startswith(excluded)
        and (ROOT / name).is_file()
    )


def source_digest() -> str:
    return digest_files(source_files(), ROOT)


def validate_browser(path: Path, source: str) -> BrowserReceipt:
    receipt = BrowserReceipt.model_validate_json(path.read_bytes())
    assert receipt.schema_version == 1 and receipt.tool == "ego-browser"
    assert receipt.source_sha256 == source, "browser source is stale"
    build = list((ROOT / "web/dist").rglob("*"))
    build = [item for item in build if item.is_file()]
    assert build and receipt.build_sha256 == digest_files(build, ROOT / "web/dist"), (
        "browser build is stale"
    )
    finished = datetime.fromisoformat(receipt.finished_at)
    assert finished.tzinfo is not None
    assert finished <= datetime.now(UTC), "browser receipt is from the future"
    assert Counter(case.scenario for case in receipt.cases) == Counter(
        BROWSER_SCENARIOS
    ), "browser scenarios missing or duplicated"
    assert len({case.task_space for case in receipt.cases}) == 1
    for case in receipt.cases:
        assert case.task_space and case.status == "passed"
        assert case.assertions and all(case.assertions.values()), (
            "browser assertions incomplete"
        )
        assert case.artifacts, "browser evidence missing"
        for name, expected in case.artifacts.items():
            artifact = (path.parent / name).resolve()
            assert artifact.is_relative_to(path.parent.resolve()), (
                "artifact outside receipt directory"
            )
            assert artifact.is_file() and artifact.stat().st_size > 0, (
                "browser artifact absent"
            )
            assert hashlib.sha256(artifact.read_bytes()).hexdigest() == expected, (
                "browser artifact changed"
            )
    return receipt


def validate_junit(path: Path, collected: list[str]) -> list[str]:
    cases = ET.parse(path).getroot().findall(".//testcase")
    expected = [
        node.rsplit("::", 1)[0].removesuffix(".py").replace("/", ".").replace("::", ".")
        + "::"
        + node.rsplit("::", 1)[1]
        for node in collected
    ]
    actual = [
        case.attrib.get("classname", "") + "::" + case.attrib.get("name", "")
        for case in cases
    ]
    assert expected and Counter(actual) == Counter(expected), (
        "JUnit omitted or duplicated collected tests"
    )
    assert all(
        not list(case)
        or all(child.tag not in {"skipped", "failure", "error"} for child in case)
        for case in cases
    ), "JUnit failure/error/skip"
    return actual


def command(
    argv: list[str], directory: Path, env: dict[str, str], timeout: int = 900
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, JsonValue] = {
        "argv": list(argv),
        "exit_code": None,
        "status": "failed",
        "started_at": datetime.now(UTC).isoformat(),
    }
    try:
        with (directory / "stdout.log").open("w") as log:
            process = subprocess.Popen(
                argv, cwd=ROOT, env=env, stdout=log, stderr=log, start_new_session=True
            )
            try:
                code = process.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                receipt["interrupted"] = True
                os.killpg(process.pid, signal.SIGINT)
                try:
                    _ = process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    _ = process.wait(timeout=10)
                receipt["exit_code"] = process.returncode
                raise
        receipt["exit_code"] = code
        if code != 0:
            raise subprocess.CalledProcessError(code, argv)
        receipt["status"] = "passed"
    finally:
        receipt["finished_at"] = datetime.now(UTC).isoformat()
        _ = (directory / "command.json").write_text(json.dumps(receipt, indent=2))
