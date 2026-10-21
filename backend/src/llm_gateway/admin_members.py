"""Membership mutations with current-team scope and last-owner protection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from llm_gateway.admin_organizations import MembershipLink, audit_event
from llm_gateway.admin_store import AdminStore, Mutation, Write
from llm_gateway.auth import require_permission
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    Membership,
    ResourceScope,
    Role,
    StoredOrganization,
    Team,
    TeamId,
    TeamMembership,
    UserSub,
    VersionStamp,
    guard_last_owner,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from llm_gateway.admin_models import MemberCreate, MemberPatch


@dataclass(frozen=True, slots=True)
class Members:
    """Use the real Cognito directory before assigning a previously absent user."""

    store: AdminStore
    existing_user: Callable[[str], None]

    def create(self, context: AuthContext, body: MemberCreate) -> Membership:
        """Creation grants only ordinary membership unless performed by an owner."""
        proposed = Membership(
            org_id=context.organization.org_id,
            user_sub=UserSub(body.user_sub),
            role=body.role,
            enabled=True,
            version=1,
            team_memberships=tuple(
                TeamMembership(
                    team_id=TeamId(t.team_id),
                    is_admin=t.is_admin,
                    enabled=True,
                    version=1,
                )
                for t in body.team_memberships
            ),
        )
        self.save(context, (None, proposed))
        return proposed

    def update(
        self, context: AuthContext, user_sub: UserSub, patch: MemberPatch
    ) -> Membership:
        """Replace teams within actor scope and increment the membership version."""
        current = self.store.authority.read(
            (f"ORG#{context.organization.org_id}", f"MEMBER#{user_sub}"), Membership
        )
        if current.version != patch.expected_version:
            msg = "version_conflict"
            raise AccessDeniedError(msg, 409)
        changes = patch.model_dump(
            exclude={"expected_version", "team_memberships"}, exclude_unset=True
        )
        if patch.team_memberships is not None:
            previous = {t.team_id: t for t in current.team_memberships}
            teams: list[TeamMembership] = []
            for change in patch.team_memberships:
                old = previous.get(TeamId(change.team_id))
                if change.expected_version != (old.version if old else 1):
                    msg = "version_conflict"
                    raise AccessDeniedError(msg, 409)
                same = (
                    old is not None
                    and old.is_admin == change.is_admin
                    and old.enabled == change.enabled
                )
                teams.append(
                    old
                    if same and old is not None
                    else TeamMembership(
                        team_id=TeamId(change.team_id),
                        is_admin=change.is_admin,
                        enabled=change.enabled,
                        version=old.version + 1 if old else 1,
                    )
                )
            if context.membership.role == Role.MEMBER:
                permitted = {
                    t.team_id
                    for t in context.membership.team_memberships
                    if t.enabled and t.is_admin
                }
                supplied = {t.team_id for t in teams}
                teams.extend(
                    t
                    for t in current.team_memberships
                    if t.team_id not in permitted and t.team_id not in supplied
                )
            changes["team_memberships"] = tuple(teams)
        proposed = Membership.model_validate(
            current.model_dump() | changes | {"version": current.version + 1}
        )
        self.save(context, (current, proposed))
        return proposed

    def save(
        self, context: AuthContext, change: tuple[Membership | None, Membership]
    ) -> None:
        """Fence roles, team grants, owner count, subject link and audit together."""
        current, proposed = change
        actor = context.membership
        scope = ResourceScope(org_id=proposed.org_id)
        owner = actor.role == Role.OWNER
        admin = actor.role == Role.ADMIN
        if current is not None:
            guard_last_owner(current, proposed, context.organization.owner_count)
        if not owner and (
            (current is None and proposed.role != Role.MEMBER)
            or (
                current is not None
                and (current.role != proposed.role or current.role == Role.OWNER)
            )
        ):
            raise AccessDeniedError
        permitted = {
            t.team_id for t in actor.team_memberships if t.enabled and t.is_admin
        }
        if owner or admin:
            require_permission(actor, Action.MEMBERS, scope)
        else:
            previous = (
                {t.team_id: t for t in current.team_memberships} if current else {}
            )
            after = {t.team_id: t for t in proposed.team_memberships}
            changed = {
                key
                for key in previous.keys() | after.keys()
                if previous.get(key) != after.get(key)
            }
            if (
                not changed
                or not changed <= permitted
                or (current is not None and current.enabled != proposed.enabled)
            ):
                raise AccessDeniedError
        if current is None:
            self.existing_user(proposed.user_sub)
        fences = list(context.versions)
        for team in proposed.team_memberships:
            # Hidden unchanged grants must survive even when their team is disabled.
            if team.enabled and (owner or admin or team.team_id in permitted):
                stored = self.store.authority.read(
                    (f"ORG#{proposed.org_id}", f"TEAM#{team.team_id}"), Team
                )
                if not stored.enabled or stored.org_id != proposed.org_id:
                    raise AccessDeniedError
                fences.append(
                    VersionStamp(
                        f"ORG#{proposed.org_id}", f"TEAM#{team.team_id}", stored.version
                    )
                )
        pk = f"ORG#{proposed.org_id}"
        version = current.version if current else 0
        writes = [
            Write(VersionStamp(pk, f"MEMBER#{proposed.user_sub}", version), proposed),
            Write(
                VersionStamp(f"USER#{proposed.user_sub}", pk, version),
                MembershipLink(org_id=proposed.org_id, version=proposed.version),
            ),
        ]
        delta = int(proposed.enabled and proposed.role == Role.OWNER) - int(
            current is not None and current.enabled and current.role == Role.OWNER
        )
        if delta:
            org = context.organization
            updated = StoredOrganization.model_validate(
                org.model_dump()
                | {"owner_count": org.owner_count + delta, "version": org.version + 1}
            )
            writes.append(Write(VersionStamp(pk, "META", org.version), updated))
        action = (
            "membership_created"
            if current is None
            else ("membership_updated" if proposed.enabled else "membership_disabled")
        )
        self.store.commit(
            Mutation(
                tuple(writes),
                tuple(fences),
                audit_event(actor.user_sub, proposed, action),
            )
        )
