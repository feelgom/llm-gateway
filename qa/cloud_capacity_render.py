"""Bind locally hashed QA inputs to exact remote JSON comparisons."""
# ruff: noqa: INP001

import hashlib
import json
import re
from pathlib import Path

from pydantic import JsonValue, TypeAdapter
from qa.paid_guard import GuardError
from scripts.cleanup import Manifest, validate
from scripts.deploy import dictionary, read
from scripts.preflight import Target

ROOT = Path(__file__).resolve().parents[1]
CAPACITY = (
    ROOT
    / ".omo/evidence/serverless-llm-gateway/resume-20261020"
    / "cloud-capacity-preparation"
)


def bind_target(source: str) -> str:
    """Bind archived remote QA code to the locally validated operator target."""
    target = Target()
    target.check()
    for name, value in (("ACCOUNT", target.account_id), ("REGION", target.region)):
        source, count = re.subn(
            rf"^{name} = [^\n]+$", f"{name} = {value!r}", source, flags=re.MULTILINE
        )
        if count != 1:
            raise GuardError(code="capacity_target_binding_missing")
    return source


def render_source(request: dict[str, JsonValue]) -> str:
    """Bind locally verified template and manifest to the MCP source."""
    candidate = read(CAPACITY / "candidate-h1/candidate.json")
    template = read(CAPACITY / "candidate-final/template.json")
    template_json = json.dumps(template, sort_keys=True)
    template_sha = hashlib.sha256(template_json.encode()).hexdigest()
    if template_sha != candidate["template_sha256"]:
        raise GuardError(code="template_changed")
    if "candidate" in request:
        supplied = dictionary(request["candidate"], "candidate")
        if supplied["template_sha256"] != template_sha:
            raise GuardError(code="candidate_template_changed")
        if (
            "create_input" in request
            and json.dumps(
                TypeAdapter(dict[str, JsonValue]).validate_json(
                    str(
                        dictionary(request["create_input"], "create_input")[
                            "TemplateBody"
                        ]
                    )
                ),
                sort_keys=True,
            )
            != template_json
        ):
            raise GuardError(code="create_template_changed")
    manifest_json = None
    manifest_sha = None
    if "manifest" in request:
        manifest = Manifest.model_validate(request["manifest"])
        validate(manifest, Target())
        if manifest.template_sha256 != template_sha:
            raise GuardError(code="manifest_template_changed")
        manifest_json = json.dumps(request["manifest"], sort_keys=True)
        manifest_sha = hashlib.sha256(manifest_json.encode()).hexdigest()
    bindings = (
        f"BOUND_TEMPLATE_JSON = {template_json!r}\n"
        f"BOUND_TEMPLATE_SHA256 = {template_sha!r}\n"
        f"BOUND_MANIFEST_JSON = {manifest_json!r}\n"
        f"BOUND_MANIFEST_SHA256 = {manifest_sha!r}\n"
    )
    return bindings + bind_target((CAPACITY / "candidate-h2/mcp_phases.py").read_text())
