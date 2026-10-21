"""Current-authority usage reads over bounded, scope-bound SQL keysets."""

import base64
import binascii
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Literal

import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, Query, Request
from pydantic import AwareDatetime, BeforeValidator, ValidationError

from llm_gateway.admin_models import Page
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import Identity
from llm_gateway.dsql_models import AuditEvent, QueryCursor, QueryScope, UsageEvent
from llm_gateway.entities import (
    AccessDeniedError,
    Identifier,
    OrgId,
    ResourceScope,
    Role,
    StoredKey,
    Team,
)
from llm_gateway.usage_summary import UsageAggregate, UsageSummary

type SummaryReader = Callable[[QueryScope], UsageAggregate]
type AuditReader = Callable[[QueryScope, QueryCursor | None], list[AuditEvent]]
type UsageReader = Callable[[QueryScope, QueryCursor | None], list[UsageEvent]]


def iso_datetime(value: object) -> str:
    """Reject epoch numbers: the public query contract requires ISO date-times."""
    if not isinstance(value, str) or "T" not in value:
        msg = "ISO date-time required"
        raise ValueError(msg)
    return value


def decode_cursor(
    value: str, scope: QueryScope, resource: Literal["usage", "audit"] = "usage"
) -> QueryCursor:
    """Base64 is transport encoding; authorization comes from the current scope."""
    try:
        cursor = QueryCursor.model_validate_json(
            base64.b64decode(value, altchars=b"-_", validate=True), strict=True
        )
    except (ValueError, binascii.Error, ValidationError) as error:
        msg = "invalid_cursor"
        raise AccessDeniedError(msg, 400) from error
    if (
        cursor.resource != resource
        or cursor.scope != scope
        or not scope.start <= cursor.created_at < scope.end
    ):
        msg = "invalid_cursor"
        raise AccessDeniedError(msg, 400)
    return cursor


def register(  # noqa: C901, PLR0913, PLR0915 - three explicit HTTP route boundaries
    app: FastAPI,
    store: AdminStore,
    identity: Callable[[Request], Identity],
    reader: UsageReader | None,
    *,
    summary_reader: SummaryReader | None,
    audit_reader: AuditReader | None,
) -> None:
    """Each page rechecks membership, organization and supplied filter ownership."""

    def authorize(
        actor: Identity, org_id: str, team_id: str | None, key_id: str | None
    ) -> None:
        context = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        if context.membership.role not in {Role.OWNER, Role.ADMIN}:
            raise AccessDeniedError
        if team_id is not None:
            team = store.authority.read((f"ORG#{org_id}", f"TEAM#{team_id}"), Team)
            if team.org_id != org_id or team.team_id != team_id:
                raise AccessDeniedError
        if key_id is not None:
            key = store.authority.read((f"ORG#{org_id}", f"KEY#{key_id}"), StoredKey)
            if (
                key.org_id != org_id
                or key.key_id != key_id
                or (team_id is not None and key.team_id != team_id)
            ):
                raise AccessDeniedError

    @app.get("/admin/organizations/{org_id}/usage/requests")
    def requests(  # noqa: PLR0913 - explicit public query parameters
        *,
        org_id: Identifier,
        actor: Annotated[Identity, Depends(identity)],
        start: Annotated[
            AwareDatetime, BeforeValidator(iso_datetime), Query(alias="from")
        ],
        end: Annotated[AwareDatetime, BeforeValidator(iso_datetime), Query(alias="to")],
        team_id: Annotated[Identifier | None, Query(alias="teamId")] = None,
        key_id: Annotated[Identifier | None, Query(alias="keyId")] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
    ) -> Page[UsageEvent]:
        authorize(actor, org_id, team_id, key_id)
        scope = QueryScope(
            org_id=org_id,
            start=start,
            end=end,
            team_id=team_id,
            key_id=key_id,
            limit=limit,
        )
        position = decode_cursor(cursor, scope) if cursor is not None else None
        if reader is None:
            msg = "usage_unavailable"
            raise AccessDeniedError(msg, 503)
        try:
            items = reader(scope, position)
        except (psycopg.Error, BotoCoreError, ClientError, ValidationError) as error:
            msg = "usage_unavailable"
            raise AccessDeniedError(msg, 503) from error
        continuation = None
        if len(items) == limit:
            continuation = base64.urlsafe_b64encode(
                QueryCursor(
                    scope=scope,
                    created_at=items[-1].created_at,
                    record_id=items[-1].attempt_id,
                )
                .model_dump_json()
                .encode()
            ).decode()
        return Page(items=tuple(items), next_cursor=continuation)

    @app.get("/admin/organizations/{org_id}/usage")
    def summary(  # noqa: PLR0913 - explicit public query parameters
        *,
        org_id: Identifier,
        actor: Annotated[Identity, Depends(identity)],
        start: Annotated[
            AwareDatetime, BeforeValidator(iso_datetime), Query(alias="from")
        ],
        end: Annotated[AwareDatetime, BeforeValidator(iso_datetime), Query(alias="to")],
        team_id: Annotated[Identifier | None, Query(alias="teamId")] = None,
        key_id: Annotated[Identifier | None, Query(alias="keyId")] = None,
    ) -> UsageSummary:
        authorize(actor, org_id, team_id, key_id)
        scope = QueryScope(
            org_id=org_id, start=start, end=end, team_id=team_id, key_id=key_id
        )
        if summary_reader is None:
            msg = "usage_unavailable"
            raise AccessDeniedError(msg, 503)
        try:
            aggregate = summary_reader(scope)
        except (psycopg.Error, BotoCoreError, ClientError, ValidationError) as error:
            msg = "usage_unavailable"
            raise AccessDeniedError(msg, 503) from error
        return UsageSummary.model_validate(
            aggregate.model_dump()
            | {
                "org_id": org_id,
                "start": start,
                "end": end,
                "team_id": team_id,
                "key_id": key_id,
                "queried_at": datetime.now(UTC),
            }
        )

    @app.get("/admin/organizations/{org_id}/audit", response_model_exclude_unset=True)
    def audit(  # noqa: PLR0913 - explicit public query parameters
        *,
        org_id: Identifier,
        request: Request,
        actor: Annotated[Identity, Depends(identity)],
        start: Annotated[
            AwareDatetime, BeforeValidator(iso_datetime), Query(alias="from")
        ],
        end: Annotated[AwareDatetime, BeforeValidator(iso_datetime), Query(alias="to")],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
    ) -> Page[AuditEvent]:
        authorize(actor, org_id, None, None)
        if "teamId" in request.query_params or "keyId" in request.query_params:
            msg = "invalid_request"
            raise AccessDeniedError(msg, 400)
        scope = QueryScope(org_id=org_id, start=start, end=end, limit=limit)
        position = decode_cursor(cursor, scope, "audit") if cursor is not None else None
        if audit_reader is None:
            msg = "usage_unavailable"
            raise AccessDeniedError(msg, 503)
        try:
            items = audit_reader(scope, position)
        except (psycopg.Error, BotoCoreError, ClientError, ValidationError) as error:
            msg = "usage_unavailable"
            raise AccessDeniedError(msg, 503) from error
        continuation = None
        if len(items) == limit:
            continuation = base64.urlsafe_b64encode(
                QueryCursor(
                    resource="audit",
                    scope=scope,
                    created_at=items[-1].created_at,
                    record_id=items[-1].event_id,
                )
                .model_dump_json()
                .encode()
            ).decode()
        return Page(items=tuple(items), next_cursor=continuation)
