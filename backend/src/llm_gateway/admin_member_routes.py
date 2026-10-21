"""FastAPI management surface; production and QA inject distinct identity sources."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request, Response

from llm_gateway.admin_members import Members
from llm_gateway.admin_models import (
    MemberCreate,
    MemberPatch,
    MemberProfile,
    MemberView,
    Page,
)
from llm_gateway.admin_store import AdminStore
from llm_gateway.admin_store import Query as StoreQuery
from llm_gateway.auth import Identity
from llm_gateway.entities import (
    AccessDeniedError,
    Membership,
    OrgId,
    ResourceScope,
    Role,
    UserSub,
)


def register(
    app: FastAPI,
    store: AdminStore,
    identity: Callable[[Request], Identity],
    existing_user: Callable[[str], None],
    profile: Callable[[str], MemberProfile] | None = None,
) -> None:
    """Register current-authority HTTP routes."""
    members = Members(store, existing_user)

    @app.get("/admin/organizations/{org_id}/members")
    def list_members(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Page[MemberView]:
        context = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        allowed = {
            t.team_id
            for t in context.membership.team_memberships
            if t.enabled and t.is_admin
        }
        if context.membership.role == Role.MEMBER and not allowed:
            raise AccessDeniedError
        page = store.page(
            StoreQuery(f"ORG#{org_id}", "MEMBER#", limit, cursor), Membership
        )
        if context.membership.role == Role.MEMBER:
            page = Page(
                items=tuple(
                    member.model_copy(
                        update={
                            "team_memberships": tuple(
                                t
                                for t in member.team_memberships
                                if t.team_id in allowed
                            )
                        }
                    )
                    for member in page.items
                    if any(
                        t.enabled and t.team_id in allowed
                        for t in member.team_memberships
                    )
                ),
                next_cursor=page.next_cursor,
            )
        return Page(
            items=tuple(
                MemberView.model_validate(
                    member.model_dump()
                    | (
                        profile(member.user_sub) if profile else MemberProfile()
                    ).model_dump()
                )
                for member in page.items
                if member.org_id == org_id
            ),
            next_cursor=page.next_cursor,
        )

    @app.post("/admin/organizations/{org_id}/members", status_code=201)
    def create_member(
        org_id: str, body: MemberCreate, actor: Annotated[Identity, Depends(identity)]
    ) -> Membership:
        return members.create(
            store.authority.current(actor, ResourceScope(org_id=OrgId(org_id))), body
        )

    @app.patch("/admin/organizations/{org_id}/members/{user_sub}")
    def update_member(
        org_id: str,
        user_sub: str,
        body: MemberPatch,
        actor: Annotated[Identity, Depends(identity)],
    ) -> Membership:
        context = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        updated = members.update(context, UserSub(user_sub), body)
        if context.membership.role == Role.MEMBER:
            allowed = {
                t.team_id
                for t in context.membership.team_memberships
                if t.enabled and t.is_admin
            }
            return updated.model_copy(
                update={
                    "team_memberships": tuple(
                        t for t in updated.team_memberships if t.team_id in allowed
                    )
                }
            )
        return updated

    @app.delete("/admin/organizations/{org_id}/members/{user_sub}", status_code=204)
    def disable_member(
        org_id: str,
        user_sub: str,
        actor: Annotated[Identity, Depends(identity)],
        expected_version: Annotated[int, Query(alias="expectedVersion", ge=1)],
    ) -> Response:
        _ = members.update(
            store.authority.current(actor, ResourceScope(org_id=OrgId(org_id))),
            UserSub(user_sub),
            MemberPatch(expected_version=expected_version, enabled=False),
        )
        return Response(status_code=204)
