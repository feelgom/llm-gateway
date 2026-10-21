"""Unfinished attempt discovery and owner-only evidence resolution."""

import base64
import binascii
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Self

from fastapi import Depends, FastAPI, Query, Request
from pydantic import ValidationError

from llm_gateway.admin_models import AttemptResolution, Page, ResolutionCommand
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import Identity, require_permission
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    OrgId,
    Record,
    ResourceScope,
)
from llm_gateway.events import Transition
from llm_gateway.ledger import Ledger

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.type_defs import QueryInputTypeDef


class AttemptCursor(Record):
    """Continuation is bound to the current organization, never a date cutoff."""

    org_id: str
    pk: str
    sk: str
    unfinished_pk: str
    unfinished_sk: str

    @classmethod
    def decode(cls, cursor: str, org_id: str) -> Self:
        """Reject malformed or cross-organization continuations at the boundary."""
        try:
            parsed = cls.model_validate_json(base64.urlsafe_b64decode(cursor))
        except (ValueError, binascii.Error, ValidationError) as error:
            msg = "invalid_cursor"
            raise AccessDeniedError(msg, 400) from error
        if parsed.org_id != org_id or parsed.unfinished_pk != "UNFINISHED":
            msg = "invalid_cursor"
            raise AccessDeniedError(msg, 400)
        return parsed


def register(
    app: FastAPI, store: AdminStore, identity: Callable[[Request], Identity]
) -> None:
    """Read unfinished index candidates, then re-read authoritative attempt state."""
    ledger = Ledger(store.client, store.authority, store.ledger_table)

    @app.get("/admin/organizations/{org_id}/attempts/unresolved")
    def unresolved(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Page[UsageEvent]:
        scope = ResourceScope(org_id=OrgId(org_id))
        context = store.authority.current(actor, scope)
        require_permission(context.membership, Action.RECONCILE, scope)
        arguments: QueryInputTypeDef = {
            "TableName": store.ledger_table,
            "IndexName": "unfinished-attempts",
            "KeyConditionExpression": "unfinishedPk = :pending",
            "ExpressionAttributeValues": {":pending": {"S": "UNFINISHED"}},
            "Limit": limit,
        }
        if cursor:
            parsed = AttemptCursor.decode(cursor, org_id)
            arguments["ExclusiveStartKey"] = {
                "pk": {"S": parsed.pk},
                "sk": {"S": parsed.sk},
                "unfinishedPk": {"S": parsed.unfinished_pk},
                "unfinishedSk": {"S": parsed.unfinished_sk},
            }
        response = store.client.query(**arguments)
        events: list[UsageEvent] = []
        for item in response.get("Items", []):
            current = ledger.read(item["pk"].get("S", "").removeprefix("ATTEMPT#"))
            if current.org_id == org_id and current.status in {
                "reserved",
                "dispatched",
                "unknown",
            }:
                events.append(current)
        last = response.get("LastEvaluatedKey")
        continuation = None
        if last:
            continuation = base64.urlsafe_b64encode(
                AttemptCursor(
                    org_id=org_id,
                    pk=last["pk"].get("S", ""),
                    sk=last["sk"].get("S", ""),
                    unfinished_pk=last["unfinishedPk"].get("S", ""),
                    unfinished_sk=last["unfinishedSk"].get("S", ""),
                )
                .model_dump_json()
                .encode()
            ).decode()
        return Page(items=tuple(events), next_cursor=continuation)

    @app.post("/admin/organizations/{org_id}/attempts/{attempt_id}/resolve")
    def resolve(
        org_id: str,
        attempt_id: str,
        body: AttemptResolution,
        actor: Annotated[Identity, Depends(identity)],
    ) -> UsageEvent:
        scope = ResourceScope(org_id=OrgId(org_id))
        context = store.authority.current(actor, scope)
        return resolve_attempt(
            store,
            context,
            ResolutionCommand.model_validate(
                body.model_dump() | {"attempt_id": attempt_id}
            ),
        )


def resolve_attempt(
    store: AdminStore, context: AuthContext, body: ResolutionCommand
) -> UsageEvent:
    """Resolve through the same current-owner ledger path for HTTP and CLI."""
    org_id = context.organization.org_id
    scope = ResourceScope(org_id=org_id)
    ledger = Ledger(store.client, store.authority, store.ledger_table)
    require_permission(context.membership, Action.RECONCILE, scope)
    current = ledger.read(body.attempt_id)
    if current.org_id != org_id:
        msg = "attempt_not_found"
        raise AccessDeniedError(msg, 404)
    if current.revision != body.expected_revision or current.status != "unknown":
        msg = "version_conflict"
        raise AccessDeniedError(msg, 409)
    return ledger.transition(
        body.attempt_id,
        Transition(
            status="settled",
            known_cost=body.known_cost,
            reason=body.reason,
            evidence_reference=body.evidence_reference,
        ),
        datetime.now(UTC),
        owner=context,
        expected_revision=body.expected_revision,
    )
