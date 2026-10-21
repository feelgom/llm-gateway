"""FastAPI management surface; production and QA inject distinct identity sources."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request, Response

from llm_gateway.admin_models import (
    NamedCreate,
    NamedPatch,
    Page,
)
from llm_gateway.admin_store import AdminStore
from llm_gateway.admin_store import Query as StoreQuery
from llm_gateway.admin_teams import Teams
from llm_gateway.auth import Identity
from llm_gateway.entities import (
    OrgId,
    ResourceScope,
    Role,
    Team,
    TeamId,
)


def register(
    app: FastAPI, store: AdminStore, identity: Callable[[Request], Identity]
) -> None:
    """Register current-authority HTTP routes."""
    teams = Teams(store)

    @app.get("/admin/organizations/{org_id}/teams")
    def list_teams(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Page[Team]:
        context = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        page = store.page(StoreQuery(f"ORG#{org_id}", "TEAM#", limit, cursor), Team)
        allowed = {t.team_id for t in context.membership.team_memberships if t.enabled}
        return Page(
            items=tuple(
                t
                for t in page.items
                if context.membership.role != Role.MEMBER or t.team_id in allowed
            ),
            next_cursor=page.next_cursor,
        )

    @app.post("/admin/organizations/{org_id}/teams", status_code=201)
    def create_team(
        org_id: str, body: NamedCreate, actor: Annotated[Identity, Depends(identity)]
    ) -> Team:
        return teams.create(
            store.authority.current(actor, ResourceScope(org_id=OrgId(org_id))),
            body.name,
        )

    @app.patch("/admin/organizations/{org_id}/teams/{team_id}")
    def update_team(
        org_id: str,
        team_id: str,
        body: NamedPatch,
        actor: Annotated[Identity, Depends(identity)],
    ) -> Team:
        return teams.update(
            store.authority.current(
                actor, ResourceScope(org_id=OrgId(org_id), team_id=TeamId(team_id))
            ),
            body,
        )

    @app.delete("/admin/organizations/{org_id}/teams/{team_id}", status_code=204)
    def disable_team(
        org_id: str,
        team_id: str,
        actor: Annotated[Identity, Depends(identity)],
        expected_version: Annotated[int, Query(alias="expectedVersion", ge=1)],
    ) -> Response:
        _ = teams.update(
            store.authority.current(
                actor, ResourceScope(org_id=OrgId(org_id), team_id=TeamId(team_id))
            ),
            NamedPatch(expected_version=expected_version, enabled=False),
        )
        return Response(status_code=204)
