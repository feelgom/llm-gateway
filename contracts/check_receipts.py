"""Exercise current-receipt failures after successful cross-language validation."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser()
    parser.add_argument("--evidence", type=Path, required=True)
    evidence = parser.parse_args().evidence
    evidence.mkdir(parents=True, exist_ok=True)
    observations = []
    with tempfile.TemporaryDirectory(prefix="receipt-check-") as temporary:
        copy = Path(temporary)
        shutil.copytree(root / "contracts", copy / "contracts")
        (copy / "qa").mkdir()
        shutil.copy2(root / "qa/check_contracts.py", copy / "qa/check_contracts.py")
        (copy / "node_modules").symlink_to(
            root / "node_modules",
            target_is_directory=True,
        )
        receipts = copy / "receipts"
        commands = {
            "python": [sys.executable, str(copy / "qa/check_contracts.py")],
            "node": ["node", str(copy / "contracts/verify.mjs")],
        }
        fixture = copy / "contracts/fixtures/cases.json"
        original = fixture.read_text()
        for scenario, runtime, exit_code in [
            ("unknown-case", "python", 2),
            ("unknown-case", "node", 1),
            ("malformed-json", "python", 1),
            ("malformed-json", "node", 1),
            ("stale-hash", "node", 1),
        ]:
            fixture.write_text(original)
            for command in commands.values():
                subprocess.run(
                    [*command, "--evidence", str(receipts)],
                    env={**os.environ, "CASE": "all"},
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            before = json.loads((receipts / "contracts.json").read_text())
            if before.get("passed") is not True or not before.get("crossLanguage"):
                message = "Successful baseline missing"
                raise RuntimeError(message)
            if scenario == "malformed-json":
                fixture.write_text("{broken")
            if scenario == "stale-hash":
                fixture.write_text(original + "\n")
            command = [*commands[runtime], "--evidence", str(receipts)]
            case = "nonexistent" if scenario == "unknown-case" else "all"
            result = subprocess.run(
                command,
                env={**os.environ, "CASE": case},
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            current = json.loads((receipts / "contracts.json").read_text())
            own = json.loads(
                (receipts / "contracts" / f"{runtime}-contracts.json").read_text(),
            )
            log = evidence / f"{scenario}-{runtime}.log"
            log.write_text(result.stdout + result.stderr)
            observations.append(
                {
                    "scenario": scenario,
                    "runtime": runtime,
                    "command": command,
                    "case": case,
                    "exit_code": result.returncode,
                    "expected_exit_code": exit_code,
                    "prior_success": before["passed"],
                    "current_receipt": current,
                    "runtime_receipt": own,
                    "passed": result.returncode == exit_code
                    and current.get("passed") is False
                    and own.get("passed") is False,
                    "artifact": str(log),
                },
            )
    passed = all(row["passed"] for row in observations)
    (evidence / "receipt-regression.json").write_text(
        json.dumps({"passed": passed, "results": observations}, indent=2) + "\n",
    )
    print(json.dumps({"passed": passed, "scenarios": len(observations)}))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(_main())
