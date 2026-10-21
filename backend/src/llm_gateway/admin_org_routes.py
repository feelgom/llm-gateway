"""FastAPI management surface; production and QA inject distinct identity sources."""

from collections.abc import Callable
from http import HTTPStatus
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request, Response

from llm_gateway.admin_models import (
    Me,
    MemberProfile,
    NamedCreate,
    NamedPatch,
    Page,
)
from llm_gateway.admin_organizations import MembershipLink, Organizations
from llm_gateway.admin_store import AdminStore
from llm_gateway.admin_store import Query as StoreQuery
from llm_gateway.auth import Identity
from llm_gateway.entities import (
    AccessDeniedError,
    Organization,
    OrgId,
    ResourceScope,
)


def register(
    app: FastAPI,
    store: AdminStore,
    identity: Callable[[Request], Identity],
    profile: Callable[[str], MemberProfile] | None = None,
) -> None:
    """Register organization routes against current subject authority."""
    organizations = Organizations(store)

    @app.get("/admin/me")
    def me(actor: Annotated[Identity, Depends(identity)]) -> Me:
        memberships = organizations.memberships(actor)
        public = profile(actor.user_sub) if profile is not None else MemberProfile()
        return Me(
            user_sub=actor.user_sub,
            memberships=memberships,
            name=public.name,
            email=public.email,
        )

    @app.get("/admin/organizations")
    def list_orgs(
        actor: Annotated[Identity, Depends(identity)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Page[Organization]:
        links = store.page(
            StoreQuery(f"USER#{actor.user_sub}", "ORG#", limit, cursor), MembershipLink
        )
        items: list[Organization] = []
        for link in links.items:
            try:
                items.append(
                    store.authority.current(
                        actor, ResourceScope(org_id=OrgId(link.org_id))
                    ).organization
                )
            except AccessDeniedError as error:
                if error.status != HTTPStatus.FORBIDDEN:
                    raise
        return Page(items=tuple(items), next_cursor=links.next_cursor)

    @app.post("/admin/organizations", status_code=201)
    def create_org(
        body: NamedCreate, actor: Annotated[Identity, Depends(identity)]
    ) -> Organization:
        return organizations.create(actor, body.name)

    @app.get("/admin/organizations/{org_id}")
    def get_org(
        org_id: str, actor: Annotated[Identity, Depends(identity)]
    ) -> Organization:
        return store.authority.current(
            actor, ResourceScope(org_id=OrgId(org_id))
        ).organization

    @app.patch("/admin/organizations/{org_id}")
    def update_org(
        org_id: str, body: NamedPatch, actor: Annotated[Identity, Depends(identity)]
    ) -> Organization:
        return organizations.update(
            store.authority.current(actor, ResourceScope(org_id=OrgId(org_id))), body
        )

    @app.delete("/admin/organizations/{org_id}", status_code=204)
    def disable_org(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        expected_version: Annotated[int, Query(alias="expectedVersion", ge=1)],
    ) -> Response:
        _ = organizations.update(
            store.authority.current(actor, ResourceScope(org_id=OrgId(org_id))),
            NamedPatch(expected_version=expected_version, enabled=False),
        )
        return Response(status_code=204)
