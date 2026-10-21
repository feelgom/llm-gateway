"""Idempotent operator seed with server-issued, artifact-bound model receipts."""

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Final

from pydantic import AwareDatetime, JsonValue, TypeAdapter, field_validator

from llm_gateway.admin_model_routes import save_model
from llm_gateway.admin_organizations import audit_event
from llm_gateway.admin_store import AdminStore, Mutation, Write
from llm_gateway.auth import Identity, require_permission
from llm_gateway.catalog import CatalogModel, Readiness, Verification, validate_enable
from llm_gateway.deployment_env import env_value
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    Membership,
    Policy,
    Record,
    ResourceScope,
    Team,
    TeamId,
    TeamMembership,
    VersionStamp,
)

REQUIRED_PROOFS: Final = frozenset(
    {
        ".omo/evidence/serverless-llm-gateway/minimum-deploy/task-2/official-pricing.txt",
        ".omo/evidence/serverless-llm-gateway/minimum-deploy/task-2/official-protojson-full.txt",
        ".omo/evidence/serverless-llm-gateway/minimum-deploy/task-4/sourceproof/gemini-output-bound.json",
        ".omo/evidence/serverless-llm-gateway/minimum-deploy/task-4/sourceproof/gemini.json",
        ".omo/evidence/serverless-llm-gateway/minimum-deploy/task-4/sourceproof/native-wire.xml",
        ".omo/evidence/serverless-llm-gateway/minimum-deploy/task-4/sourceproof/native-tools.xml",
        "backend/src/llm_gateway/providers.py",
        "backend/src/llm_gateway/provider_usage.py",
        "backend/src/llm_gateway/catalog.py",
        "backend/uv.lock",
    }
)


class SeedConfig(Record):
    """Repository-owned configuration, never an HTTP request schema."""

    model: CatalogModel
    model_fingerprint: str
    verified_at: AwareDatetime
    valid_until: AwareDatetime
    sources: tuple[str, ...]
    artifacts: dict[str, str]

    @field_validator("model", mode="before")
    @classmethod
    def resolve_credential_reference(cls, value: object) -> object:
        """Resolve only the operator placeholder before checking the fingerprint."""
        if isinstance(value, CatalogModel):
            return value
        data = TypeAdapter(dict[str, JsonValue]).validate_python(value)
        if data.get("credentialReference") == "${GATEWAY_GEMINI_SECRET_ARN}":
            reference = env_value("GATEWAY_GEMINI_SECRET_ARN")
            if not reference:
                msg = "verification_unavailable"
                raise AccessDeniedError(msg, 503)
            return {**data, "credentialReference": reference}
        return data


def verified_model(
    config_path: Path, org_id: str, *, bedrock_iam_available: bool = False
) -> CatalogModel:
    """Reject missing, expired, or drifted proofs before issuing an internal receipt."""
    config = SeedConfig.model_validate_json(config_path.read_bytes())
    root = config_path.resolve().parent.parent
    now = datetime.now(UTC)
    if (
        config.model.verification is not None
        or config.model.fingerprint() != config.model_fingerprint
        or not REQUIRED_PROOFS.issubset(config.artifacts)
        or not config.sources
        or not config.verified_at <= now < config.valid_until
    ):
        msg = "verification_unavailable"
        raise AccessDeniedError(msg, 503)
    for name, digest in config.artifacts.items():
        artifact = (root / name).resolve()
        if (
            not artifact.is_relative_to(root)
            or not artifact.is_file()
            or sha256(artifact.read_bytes()).hexdigest() != digest
        ):
            msg = "verification_unavailable"
            raise AccessDeniedError(msg, 503)
    model = config.model.model_copy(update={"org_id": org_id, "enabled": True})
    receipt = Verification(
        fingerprint=model.fingerprint(),
        verified_at=config.verified_at,
        valid_until=config.valid_until,
        sources=config.sources,
        evidence_sha256=sha256(config.model_dump_json().encode()).hexdigest(),
    )
    model = model.model_copy(update={"verification": receipt})
    validate_enable(
        model,
        Readiness(
            now,
            frozenset({model.credential_reference})
            if model.credential_reference
            else frozenset(),
            bedrock_iam_available=bedrock_iam_available,
        ),
    )
    return model


def seed_playground(
    store: AdminStore, identity: Identity, config_path: Path, *, org_id: str
) -> None:
    """Create missing seed records; preserve all existing policy limits and owners."""
    model = verified_model(config_path, org_id)
    scope = ResourceScope.model_validate({"orgId": org_id})
    context = store.authority.current(identity, scope)
    require_permission(context.membership, Action.ORGANIZATION, scope)
    team = Team(
        org_id=scope.org_id,
        team_id=TeamId("playground"),
        name="Playground",
        enabled=True,
        version=1,
    )
    policy = Policy(
        org_id=scope.org_id,
        scope="team",
        subject_id=team.team_id,
        monthly_budget_microdollars=0,
        rpm=None,
        version=1,
    )
    pk = f"ORG#{org_id}"
    writes: list[Write] = []
    fences = list(context.versions)
    for sk, record in (
        ("TEAM#playground", team),
        ("POLICY#team#playground", policy),
        (f"MODEL#{model.alias}", model),
    ):
        response = store.table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True)
        item = response.get("Item")
        if item is None:
            writes.append(Write(VersionStamp(pk, sk, 0), record))
        else:
            existing = type(record).model_validate(
                {k: v for k, v in item.items() if k not in {"pk", "sk"}}
            )
            if existing.org_id != org_id:
                raise AccessDeniedError
            fences.append(VersionStamp(pk, sk, existing.version))
            if isinstance(existing, CatalogModel) and existing != model:
                msg = "version_conflict"
                raise AccessDeniedError(msg, 409)
    member = context.membership
    assignment = next(
        (t for t in member.team_memberships if t.team_id == team.team_id), None
    )
    if assignment is None:
        proposed = Membership.model_validate(
            member.model_dump()
            | {
                "version": member.version + 1,
                "team_memberships": (
                    *member.team_memberships,
                    TeamMembership(
                        team_id=team.team_id, is_admin=True, enabled=True, version=1
                    ),
                ),
            }
        )
        writes.append(
            Write(
                VersionStamp(pk, f"MEMBER#{identity.user_sub}", member.version),
                proposed,
            )
        )
    elif not assignment.enabled:
        msg = "version_conflict"
        raise AccessDeniedError(msg, 409)
    if writes:
        store.commit(
            Mutation(
                tuple(writes),
                tuple(fences),
                audit_event(
                    identity.user_sub, context.organization, "organization_updated"
                ),
            )
        )


def approve_model(
    store: AdminStore,
    identity: Identity,
    config_path: Path,
    *,
    org_id: str,
    expected_version: int,
) -> CatalogModel:
    """Install artifact-backed approval only on the matching disabled revision."""
    scope = ResourceScope.model_validate({"orgId": org_id})
    context = store.authority.current(identity, scope)
    require_permission(context.membership, Action.ORGANIZATION, scope)
    # Approval stays disabled; HTTP enable separately checks deployed runtime IAM.
    approved = verified_model(config_path, org_id, bedrock_iam_available=True)
    current = store.authority.read(
        (f"ORG#{org_id}", f"MODEL#{approved.alias}"), CatalogModel
    )
    if current.version != expected_version or current.enabled:
        msg = "version_conflict"
        raise AccessDeniedError(msg, 409)
    excluded = {"enabled", "version", "verification", "reasoning_bound_verified"}
    if current.model_dump(exclude=excluded) != approved.model_dump(exclude=excluded):
        msg = "verification_unavailable"
        raise AccessDeniedError(msg, 503)
    proposed = approved.model_copy(
        update={"enabled": False, "version": current.version + 1}
    )
    proof = approved.verification
    if proof is None:
        msg = "verification_unavailable"
        raise AccessDeniedError(msg, 503)
    proposed = proposed.model_copy(
        update={
            "verification": proof.model_copy(
                update={"fingerprint": proposed.fingerprint()}
            )
        }
    )
    save_model(store, context, proposed, current.version)
    return proposed
