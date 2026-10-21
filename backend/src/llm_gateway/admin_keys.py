"""Atomic key issuance and revocation under current team authority."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Query, Request, Response

from llm_gateway.admin_models import KeyCreate, KeyCreated, KeyPatch, Page
from llm_gateway.admin_store import AdminStore, Mutation, Write
from llm_gateway.admin_store import Query as StoreQuery
from llm_gateway.auth import Identity, issue_key, require_permission
from llm_gateway.catalog import CatalogError, CatalogModel, Readiness, validate_enable
from llm_gateway.dsql_models import AuditEvent, AuditValues
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    Key,
    KeyId,
    Membership,
    OrgId,
    Policy,
    ResourceScope,
    Role,
    StoredKey,
    TeamId,
    UserSub,
    VersionStamp,
)


def key_audit(context: AuthContext, key: StoredKey, *, revoked: bool) -> AuditEvent:
    """Persist versions and identifiers, never credentials or arbitrary names."""
    return AuditEvent(
        event_id=uuid4().hex,
        org_id=key.org_id,
        actor_user_sub=context.membership.user_sub,
        action="key_revoked" if revoked else "key_created",
        target_id=key.key_id,
        created_at=datetime.now(UTC),
        before=AuditValues(version=key.version - 1) if revoked else None,
        after=AuditValues(version=key.version),
        reason=None,
        evidence_reference=None,
    )


@dataclass(frozen=True, slots=True)
class Keys:
    """The organization key copy and bearer lookup change in one transaction."""

    store: AdminStore

    def create(self, context: AuthContext, body: KeyCreate) -> KeyCreated:
        """Issue under current actor, target membership, team and model authority."""
        member = context.membership
        scope = ResourceScope(
            org_id=member.org_id,
            team_id=TeamId(body.team_id),
            owner_user_sub=UserSub(body.owner_user_sub),
        )
        require_permission(member, Action.KEYS, scope)
        target = member
        if body.owner_user_sub != member.user_sub:
            if member.role not in {Role.OWNER, Role.ADMIN}:
                raise AccessDeniedError
            if body.target_membership_version is None:
                msg = "invalid_request"
                raise AccessDeniedError(msg, 400)
            target = self.store.authority.read(
                (f"ORG#{member.org_id}", f"MEMBER#{body.owner_user_sub}"), Membership
            )
            if target.version != body.target_membership_version:
                msg = "version_conflict"
                raise AccessDeniedError(msg, 409)
        if (
            target.org_id != member.org_id
            or target.user_sub != body.owner_user_sub
            or not target.enabled
            or not any(
                t.team_id == body.team_id and t.enabled for t in target.team_memberships
            )
        ):
            raise AccessDeniedError
        if body.expected_version != member.version:
            msg = "version_conflict"
            raise AccessDeniedError(msg, 409)
        fences = list(context.versions)
        fences.append(
            VersionStamp(
                f"ORG#{member.org_id}", f"MEMBER#{target.user_sub}", target.version
            )
        )
        fences.extend(
            self.model_fences(member.org_id, body.allowed_models, body.expires_at)
        )
        issued = issue_key(
            Key(
                key_id=KeyId(uuid4().hex),
                org_id=member.org_id,
                team_id=TeamId(body.team_id),
                owner_user_sub=UserSub(body.owner_user_sub),
                name=body.name,
                allowed_models=body.allowed_models,
                expires_at=body.expires_at.astimezone(UTC),
                enabled=True,
                policy_version=1,
                version=1,
            )
        )
        key = issued.record
        policy = Policy(
            org_id=key.org_id,
            scope="key",
            subject_id=key.key_id,
            monthly_budget_microdollars=None,
            rpm=None,
            version=1,
        )
        self.store.commit(
            Mutation(
                (
                    Write(VersionStamp(f"KEY#{key.digest}", "META", 0), key),
                    Write(
                        VersionStamp(f"ORG#{key.org_id}", f"KEY#{key.key_id}", 0), key
                    ),
                    Write(
                        VersionStamp(
                            f"ORG#{key.org_id}", f"POLICY#key#{key.key_id}", 0
                        ),
                        policy,
                    ),
                ),
                tuple(fences),
                key_audit(context, key, revoked=False),
            )
        )
        return KeyCreated.model_validate(
            key.model_dump(exclude={"digest"})
            | {"secret": issued.secret.get_secret_value()}
        )

    def model_fences(
        self, org_id: OrgId, allowed_models: tuple[str, ...], expires_at: datetime
    ) -> tuple[VersionStamp, ...]:
        """Validate readiness once for creation and metadata edits."""
        now = datetime.now(UTC)
        if expires_at <= now or len(set(allowed_models)) != len(allowed_models):
            msg = "invalid_request"
            raise AccessDeniedError(msg, 400)
        fences: list[VersionStamp] = []
        for alias in allowed_models:
            model = self.store.authority.read(
                (f"ORG#{org_id}", f"MODEL#{alias}"), CatalogModel
            )
            if model.org_id != org_id or model.alias != alias or not model.enabled:
                msg = "model_unavailable"
                raise AccessDeniedError(msg, 503)
            try:
                validate_enable(
                    model,
                    Readiness(
                        now,
                        frozenset({model.credential_reference})
                        if model.credential_reference
                        else frozenset(),
                        bedrock_iam_available=False,
                    ),
                )
            except CatalogError as error:
                raise AccessDeniedError(str(error), 503) from error
            fences.append(
                VersionStamp(f"ORG#{org_id}", f"MODEL#{alias}", model.version)
            )
        return tuple(fences)

    def update(self, context: AuthContext, key: StoredKey, body: KeyPatch) -> Key:
        """Atomically update both enabled key copies without disclosing credentials."""
        member = context.membership
        require_permission(
            member,
            Action.KEYS,
            ResourceScope(
                org_id=key.org_id,
                team_id=key.team_id,
                owner_user_sub=key.owner_user_sub,
            ),
        )
        if member.role == Role.MEMBER and not any(
            t.team_id == key.team_id and t.enabled and t.is_admin
            for t in member.team_memberships
        ):
            raise AccessDeniedError
        if key.version != body.expected_version:
            msg = "version_conflict"
            raise AccessDeniedError(msg, 409)
        if not key.enabled:
            raise AccessDeniedError
        updated = key.model_copy(
            update=body.model_dump(exclude_unset=True, exclude={"expected_version"})
            | {"version": key.version + 1}
        )
        fences = self.model_fences(
            key.org_id, updated.allowed_models, updated.expires_at
        )
        audit = key_audit(context, updated, revoked=True).model_copy(
            update={"action": "key_updated"}
        )
        self.store.commit(
            Mutation(
                (
                    Write(
                        VersionStamp(f"KEY#{key.digest}", "META", key.version), updated
                    ),
                    Write(
                        VersionStamp(
                            f"ORG#{key.org_id}", f"KEY#{key.key_id}", key.version
                        ),
                        updated,
                    ),
                ),
                (*context.versions, *fences),
                audit,
            )
        )
        return Key.model_validate(updated.model_dump(exclude={"digest"}))

    def revoke(self, context: AuthContext, key: StoredKey, expected: int) -> None:
        """Fence both copies and the actor's current authority before revocation."""
        require_permission(
            context.membership,
            Action.KEYS,
            ResourceScope(
                org_id=key.org_id,
                team_id=key.team_id,
                owner_user_sub=key.owner_user_sub,
            ),
        )
        if key.version != expected:
            msg = "version_conflict"
            raise AccessDeniedError(msg, 409)
        updated = key.model_copy(update={"enabled": False, "version": key.version + 1})
        self.store.commit(
            Mutation(
                (
                    Write(VersionStamp(f"KEY#{key.digest}", "META", expected), updated),
                    Write(
                        VersionStamp(
                            f"ORG#{key.org_id}", f"KEY#{key.key_id}", expected
                        ),
                        updated,
                    ),
                ),
                context.versions,
                key_audit(context, updated, revoked=True),
            )
        )


def register(
    app: FastAPI, store: AdminStore, identity: Callable[[Request], Identity]
) -> None:
    """Expose creation-only secrets with cache prevention."""
    keys = Keys(store)

    @app.get("/admin/organizations/{org_id}/keys")
    def list_keys(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Page[Key]:
        context = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        page = store.page(StoreQuery(f"ORG#{org_id}", "KEY#", limit, cursor), StoredKey)
        teams = {
            t.team_id
            for t in context.membership.team_memberships
            if t.enabled and t.is_admin
        }
        return Page(
            items=tuple(
                Key.model_validate(k.model_dump(exclude={"digest"}))
                for k in page.items
                if context.membership.role != Role.MEMBER
                or k.owner_user_sub == actor.user_sub
                or k.team_id in teams
            ),
            next_cursor=page.next_cursor,
        )

    @app.post("/admin/organizations/{org_id}/keys", status_code=201)
    def create_key(
        org_id: str,
        body: KeyCreate,
        response: Response,
        actor: Annotated[Identity, Depends(identity)],
    ) -> KeyCreated:
        response.headers["Cache-Control"] = "no-store"
        return keys.create(
            store.authority.current(
                actor, ResourceScope(org_id=OrgId(org_id), team_id=TeamId(body.team_id))
            ),
            body,
        )

    @app.patch("/admin/organizations/{org_id}/keys/{key_id}")
    def update_key(
        org_id: str,
        key_id: str,
        body: KeyPatch,
        actor: Annotated[Identity, Depends(identity)],
    ) -> Key:
        context = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        key = store.authority.read((f"ORG#{org_id}", f"KEY#{key_id}"), StoredKey)
        if key.org_id != org_id or key.key_id != key_id:
            raise AccessDeniedError
        context = store.authority.current(
            actor, ResourceScope(org_id=OrgId(org_id), team_id=key.team_id)
        )
        return keys.update(context, key, body)

    @app.delete("/admin/organizations/{org_id}/keys/{key_id}", status_code=204)
    def revoke_key(
        org_id: str,
        key_id: str,
        actor: Annotated[Identity, Depends(identity)],
        expected_version: Annotated[int, Query(alias="expectedVersion", ge=1)],
    ) -> Response:
        context = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        key = store.authority.read((f"ORG#{org_id}", f"KEY#{key_id}"), StoredKey)
        if key.org_id != org_id or key.key_id != key_id:
            raise AccessDeniedError
        keys.revoke(context, key, expected_version)
        return Response(status_code=204)
