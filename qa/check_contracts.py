"""CLI: exit 0 only for matching verdicts; --evidence selects the task directory."""

import argparse
import hashlib
import json
import os
from pathlib import Path

from jsonschema import Draft202012Validator


def _main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--evidence",
        type=Path,
        default=Path(
            os.environ.get("E", root / ".omo/evidence/serverless-llm-gateway"),
        )
        / "task-1",
    )
    args = parser.parse_args()
    contracts = root / "contracts"
    case = os.environ.get("CASE", "all")
    rejection = case == "reject-secret-and-invalid-runtime"
    evidence = args.evidence
    (evidence / "contracts").mkdir(parents=True, exist_ok=True)
    name = "rejections" if rejection else "contracts"
    incomplete = (
        json.dumps(
            {
                "runtime": "python",
                "case": case,
                "passed": False,
                "status": "incomplete",
            },
        )
        + "\n"
    )
    (evidence / f"{name}.json").write_text(incomplete)
    (evidence / "contracts" / f"python-{name}.json").write_text(incomplete)
    if case not in {"all", "", "reject-secret-and-invalid-runtime"}:
        print("Unknown CASE")
        return 2
    fixtures = json.loads((contracts / "fixtures/cases.json").read_text())
    results = []
    for fixture in fixtures:
        if rejection and fixture["accepted"]:
            continue
        source = json.loads((contracts / fixture["schema"]).read_text())
        schema = source
        if "definition" in fixture:
            schema = {
                "$ref": f"#/components/schemas/{fixture['definition']}",
                "components": source["components"],
            }
        Draft202012Validator.check_schema(schema)
        payload = json.loads(json.dumps(fixture["payload"]))
        errors = sorted(
            error.validator
            for error in Draft202012Validator(schema).iter_errors(payload)
        )
        if (
            "currentRevision" in fixture
            and payload["revision"] <= fixture["currentRevision"]
        ):
            errors.append("staleRevision")
        accepted = not errors
        results.append(
            {
                "id": fixture["id"],
                "accepted": accepted,
                "expected": fixture["accepted"],
                "passed": accepted == fixture["accepted"],
                "errors": errors,
            },
        )
    passed = bool(results) and all(result["passed"] for result in results)
    sources = [*contracts.rglob("*"), root / "qa/check_contracts.py"]
    hashes = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(sources)
        if path.is_file()
    }
    report = {
        "runtime": "python",
        "case": case or "all",
        "passed": passed,
        "results": results,
        "sha256": hashes,
    }
    encoded = json.dumps(report, indent=2) + "\n"
    (evidence / "contracts" / f"python-{name}.json").write_text(encoded)
    (evidence / f"{name}.json").write_text(encoded)
    print(json.dumps({"runtime": "python", "passed": passed, "count": len(results)}))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(_main())
