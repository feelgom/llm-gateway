"""Organization lifecycle and subject-scoped membership discovery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from uuid import uuid4

from llm_gateway.admin_store import AdminStore, Mutation, Query, Write
from llm_gateway.auth import Identity, require_permission
from llm_gateway.dsql_models import AuditEvent, AuditValues
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    Identifier,
    Membership,
    OrgId,
    Policy,
    Record,
    ResourceScope,
    Role,
    StoredOrganization,
    Team,
    UserSub,
    Version,
    VersionStamp,
)

if TYPE_CHECKING:
    from llm_gateway.admin_models import NamedPatch


class MembershipLink(Record):
    """Subject partition index, maintained with the authoritative membership."""

    org_id: Identifier
    version: Version


def audit_event(
    actor: UserSub, target: StoredOrganization | Team | Membership, action: str
) -> AuditEvent:
    """Audit contains versions only, never arbitrary resource/user snapshots."""
    version = target.version
    match target:
        case Membership():
            target_id = target.user_sub
        case Team():
            target_id = target.team_id
        case StoredOrganization():
            target_id = target.org_id
    return AuditEvent.model_validate(
        {
            "eventId": uuid4().hex,
            "orgId": target.org_id,
            "actorUserSub": actor,
            "action": action,
            "targetId": target_id,
            "createdAt": datetime.now(UTC),
            "before": AuditValues(version=version - 1) if version > 1 else None,
            "after": AuditValues(version=version),
            "reason": None,
            "evidenceReference": None,
        }
    )


@dataclass(frozen=True, slots=True)
class Organizations:
    """Apply current owner authority to organization mutations."""

    store: AdminStore

    def memberships(self, identity: Identity) -> tuple[Membership, ...]:
        """Resolve subject links through current strongly consistent authority."""
        cursor = None
        members: list[Membership] = []
        while True:
            page = self.store.page(
                Query(f"USER#{identity.user_sub}", "ORG#", 100, cursor), MembershipLink
            )
            for link in page.items:
                try:
                    context = self.store.authority.current(
                        identity, ResourceScope(org_id=OrgId(link.org_id))
                    )
                except AccessDeniedError as error:
                    if error.status != HTTPStatus.FORBIDDEN:
                        raise
                    continue
                members.append(context.membership)
            cursor = page.next_cursor
            if cursor is None:
                return tuple(members)

    def create(self, identity: Identity, name: str) -> StoredOrganization:
        """Only an existing current owner can create another organization."""
        for member in self.memberships(identity):
            if member.role == Role.OWNER:
                context = self.store.authority.current(
                    identity, ResourceScope(org_id=member.org_id)
                )
                require_permission(
                    context.membership,
                    Action.ORGANIZATION,
                    ResourceScope(org_id=member.org_id),
                )
                return self.initialize(
                    StoredOrganization(
                        org_id=OrgId(uuid4().hex),
                        name=name,
                        enabled=True,
                        version=1,
                        owner_count=1,
                    ),
                    identity,
                    context.versions,
                )
        raise AccessDeniedError

    def initialize(
        self,
        org: StoredOrganization,
        identity: Identity,
        fences: tuple[VersionStamp, ...] = (),
    ) -> StoredOrganization:
        """Create owner, reverse link, zero-budget policy and audit atomically."""
        pk = f"ORG#{org.org_id}"
        member = Membership(
            org_id=org.org_id,
            user_sub=identity.user_sub,
            role=Role.OWNER,
            enabled=True,
            team_memberships=(),
            version=1,
        )
        policy = Policy(
            org_id=org.org_id,
            scope="organization",
            subject_id=org.org_id,
            monthly_budget_microdollars=0,
            rpm=None,
            version=1,
        )
        self.store.commit(
            Mutation(
                (
                    Write(VersionStamp(pk, "META", 0), org),
                    Write(VersionStamp(pk, f"MEMBER#{identity.user_sub}", 0), member),
                    Write(
                        VersionStamp(f"USER#{identity.user_sub}", pk, 0),
                        MembershipLink(org_id=org.org_id, version=1),
                    ),
                    Write(
                        VersionStamp(pk, f"POLICY#organization#{org.org_id}", 0), policy
                    ),
                ),
                fences,
                audit_event(identity.user_sub, org, "organization_created"),
            )
        )
        return org

    def update(self, context: AuthContext, patch: NamedPatch) -> StoredOrganization:
        """Versioned soft disable preserves historical identity."""
        org = context.organization
        require_permission(
            context.membership, Action.ORGANIZATION, ResourceScope(org_id=org.org_id)
        )
        proposed = StoredOrganization.model_validate(
            org.model_dump()
            | patch.model_dump(exclude={"expected_version"}, exclude_unset=True)
            | {"version": org.version + 1}
        )
        self.store.commit(
            Mutation(
                (
                    Write(
                        VersionStamp(
                            f"ORG#{org.org_id}", "META", patch.expected_version
                        ),
                        proposed,
                    ),
                ),
                context.versions,
                audit_event(
                    context.membership.user_sub,
                    proposed,
                    "organization_updated"
                    if proposed.enabled
                    else "organization_disabled",
                ),
            )
        )
        return proposed
