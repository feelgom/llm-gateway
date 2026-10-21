import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from qa import integration_receipts as runner
from qa import integration_scenarios


def junit(tmp_path: Path, *, child: str | None = None, name: str = "test_one") -> Path:
    suite = ET.Element("testsuite")
    case = ET.SubElement(suite, "testcase", classname="qa.test_sample", name=name)
    if child:
        ET.SubElement(case, child)
    path = tmp_path / "junit.xml"
    ET.ElementTree(suite).write(path)
    return path


@pytest.mark.parametrize("child", ["skipped", "failure", "error"])
def test_junit_rejects_nonpassing_cases(tmp_path: Path, child: str) -> None:
    with pytest.raises(AssertionError):
        runner.validate_junit(
            junit(tmp_path, child=child), ["qa/test_sample.py::test_one"]
        )


def test_junit_rejects_omitted_scenario(tmp_path: Path) -> None:
    with pytest.raises(AssertionError):
        runner.validate_junit(
            junit(tmp_path),
            ["qa/test_sample.py::test_one", "qa/test_sample.py::test_two"],
        )


def test_junit_accepts_exact_passed_collection(tmp_path: Path) -> None:
    assert runner.validate_junit(junit(tmp_path), ["qa/test_sample.py::test_one"]) == [
        "qa.test_sample::test_one"
    ]


@pytest.mark.parametrize("code", [1, 7])
def test_nonzero_child_cannot_override_exit_with_stdout(
    tmp_path: Path, code: int
) -> None:
    with pytest.raises(subprocess.CalledProcessError) as caught:
        runner.command(
            [
                sys.executable,
                "-c",
                f"print('all tests passed');raise SystemExit({code})",
            ],
            tmp_path,
            dict(os.environ),
        )
    assert caught.value.returncode == code
    assert json.loads((tmp_path / "command.json").read_text())["exit_code"] == code
    assert "all tests passed" in (tmp_path / "stdout.log").read_text()


def test_zero_exit_stdout_is_not_junit(tmp_path: Path) -> None:
    runner.command(
        [sys.executable, "-c", "print('999 passed')"], tmp_path, dict(os.environ)
    )
    with pytest.raises(FileNotFoundError):
        runner.validate_junit(tmp_path / "junit.xml", ["qa/test_sample.py::test_one"])


def test_timeout_records_owned_child_exit(tmp_path: Path) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        runner.command(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            tmp_path,
            dict(os.environ),
            timeout=1,
        )
    receipt = json.loads((tmp_path / "command.json").read_text())
    assert receipt["interrupted"] is True and receipt["exit_code"] != 0


@pytest.fixture
def browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    build = tmp_path / "web/dist"
    build.mkdir(parents=True)
    (build / "index.html").write_text("synthetic test build")
    artifact = tmp_path / "assertions.json"
    artifact.write_text(json.dumps({"synthetic_unit_fixture": True}))
    receipt = runner.BrowserReceipt(
        schema_version=1,
        source_sha256="current",
        build_sha256=runner.digest_files([build / "index.html"], build),
        finished_at=datetime.now(UTC).isoformat(),
        tool="ego-browser",
        cases=[
            runner.BrowserCase(
                scenario=name,
                task_space="unit-test-space",
                status="passed",
                assertions={"unit assertion": True},
                artifacts={
                    artifact.name: hashlib.sha256(artifact.read_bytes()).hexdigest()
                },
            )
            for name in runner.BROWSER_SCENARIOS
        ],
    )
    path = tmp_path / "browser.json"
    path.write_text(receipt.model_dump_json())
    return path


def test_browser_accepts_complete_source_bound_receipt(browser: Path) -> None:
    assert len(runner.validate_browser(browser, "current").cases) == len(
        runner.BROWSER_SCENARIOS
    )


@pytest.mark.parametrize(
    "defect",
    [
        "source",
        "future_time",
        "build",
        "scenario",
        "space",
        "incomplete",
        "assertion",
        "artifact_list",
        "artifact_missing",
        "artifact_changed",
    ],
)
def test_browser_rejects_incomplete_or_stale_receipts(
    browser: Path, defect: str
) -> None:
    data = json.loads(browser.read_text())
    match defect:
        case "source":
            data["source_sha256"] = "stale"
        case "future_time":
            data["finished_at"] = (datetime.now(UTC) + timedelta(days=2)).isoformat()
        case "build":
            data["build_sha256"] = "stale"
        case "scenario":
            data["cases"].pop()
        case "space":
            data["cases"][0]["task_space"] = "another"
        case "incomplete":
            data["cases"][0]["status"] = "incomplete"
        case "assertion":
            data["cases"][0]["assertions"] = {}
        case "artifact_list":
            data["cases"][0]["artifacts"] = {}
        case "artifact_missing":
            (browser.parent / "assertions.json").unlink()
        case "artifact_changed":
            (browser.parent / "assertions.json").write_text("different")
    browser.write_text(json.dumps(data))
    with pytest.raises(AssertionError):
        runner.validate_browser(browser, "current")


def test_missing_browser_receipt_fails_even_when_no_file_exists(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        runner.validate_browser(tmp_path / "absent.json", "current")


def test_mixed_qa_and_backend_collection_matches_real_junit(tmp_path: Path) -> None:
    for filename in ("qa/test_surface.py", "backend/tests/test_component.py"):
        file = tmp_path / filename
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("def test_actual():\n    assert 2 + 2 == 4\n")
    (tmp_path / "backend/pytest.ini").write_text("[pytest]\n")
    argv = [
        sys.executable,
        "-m",
        "pytest",
        "--rootdir=" + str(tmp_path),
        str(tmp_path / "qa/test_surface.py"),
        str(tmp_path / "backend/tests/test_component.py"),
    ]
    result = subprocess.run(
        argv + ["--collect-only", "-q"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    collected = [line for line in result.stdout.splitlines() if "::test_actual" in line]
    subprocess.run(
        argv + ["--junitxml=" + str(tmp_path / "actual.xml")],
        cwd=tmp_path,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert len(runner.validate_junit(tmp_path / "actual.xml", collected)) == 2


def test_source_binding_detects_runtime_change_but_not_unexecuted_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=10)
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    source = tmp_path / "backend/src/runtime.py"
    source.parent.mkdir(parents=True)
    source.write_text("version = 1\n")
    before = runner.source_digest()
    excluded = tmp_path / "scripts/cleanup.py"
    excluded.parent.mkdir()
    excluded.write_text("new_cleanup = True\n")
    assert runner.source_digest() == before
    source.write_text("version = 2\n")
    assert runner.source_digest() != before


def test_interrupted_child_never_writes_passed_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted(
        argv: list[str], directory: Path, env: dict[str, str], timeout: int = 900
    ) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(integration_scenarios, "command", interrupted)
    with pytest.raises(KeyboardInterrupt):
        integration_scenarios.run("cross-boundary-faults", tmp_path, None)
    manifest = json.loads((tmp_path / "local-manifest.json").read_text())
    assert manifest["status"] == "incomplete" and manifest["errors"] == ["interrupted"]
