"""Current-scope team lifecycle."""

from dataclasses import dataclass
from uuid import uuid4

from llm_gateway.admin_models import NamedPatch
from llm_gateway.admin_organizations import audit_event
from llm_gateway.admin_store import AdminStore, Mutation, Write
from llm_gateway.auth import require_permission
from llm_gateway.entities import (
    Action,
    AuthContext,
    ResourceScope,
    Team,
    TeamId,
    VersionStamp,
)


@dataclass(frozen=True, slots=True)
class Teams:
    """Team administrators may mutate only their current team."""

    store: AdminStore

    def create(self, context: AuthContext, name: str) -> Team:
        """Require organization authority to create a new team."""
        scope = ResourceScope(org_id=context.organization.org_id)
        require_permission(context.membership, Action.TEAMS, scope)
        team = Team(
            org_id=scope.org_id,
            team_id=TeamId(uuid4().hex),
            name=name,
            enabled=True,
            version=1,
        )
        self.store.commit(
            Mutation(
                (
                    Write(
                        VersionStamp(f"ORG#{scope.org_id}", f"TEAM#{team.team_id}", 0),
                        team,
                    ),
                ),
                context.versions,
                audit_event(context.membership.user_sub, team, "team_created"),
            )
        )
        return team

    def update(self, context: AuthContext, patch: NamedPatch) -> Team:
        """All team edits fence current membership and team versions."""
        team = context.team
        if team is None:
            msg = "team context required"
            raise ValueError(msg)
        scope = ResourceScope(org_id=team.org_id, team_id=team.team_id)
        require_permission(context.membership, Action.TEAMS, scope)
        proposed = Team.model_validate(
            team.model_dump()
            | patch.model_dump(exclude={"expected_version"}, exclude_unset=True)
            | {"version": team.version + 1}
        )
        self.store.commit(
            Mutation(
                (
                    Write(
                        VersionStamp(
                            f"ORG#{team.org_id}",
                            f"TEAM#{team.team_id}",
                            patch.expected_version,
                        ),
                        proposed,
                    ),
                ),
                context.versions,
                audit_event(
                    context.membership.user_sub,
                    proposed,
                    "team_updated" if proposed.enabled else "team_disabled",
                ),
            )
        )
        return proposed
