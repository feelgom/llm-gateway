"""Owner policy controls reusing the ledger's balance transactions."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, FastAPI, Query, Request

from llm_gateway.admin_models import Balance, ModelView, Page, PolicyWrite
from llm_gateway.admin_store import AdminStore
from llm_gateway.admin_store import Query as StoreQuery
from llm_gateway.auth import Identity, require_permission
from llm_gateway.budget import Budgets, billing_month, bucket_key, read_policy
from llm_gateway.catalog import CatalogModel
from llm_gateway.dsql_models import AuditEvent, AuditValues
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    Membership,
    OrgId,
    Policy,
    ResourceScope,
    StoredKey,
    Team,
    VersionStamp,
)
from llm_gateway.events import outbox_put


def register(
    app: FastAPI, store: AdminStore, identity: Callable[[Request], Identity]
) -> None:
    """All money policy writes require current owner authority."""

    @app.get(
        "/admin/organizations/{org_id}/models",
        response_model_exclude={"items": {"__all__": {"verification"}}},
    )
    def models(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Page[ModelView]:
        _ = store.authority.current(actor, ResourceScope(org_id=OrgId(org_id)))
        page = store.page(
            StoreQuery(f"ORG#{org_id}", "MODEL#", limit, cursor), CatalogModel
        )
        return Page(
            items=tuple(ModelView.from_catalog(model) for model in page.items),
            next_cursor=page.next_cursor,
        )

    @app.get("/admin/organizations/{org_id}/policies")
    def policies(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        cursor: str | None = None,
    ) -> Page[Policy]:
        scope = ResourceScope(org_id=OrgId(org_id))
        context = store.authority.current(actor, scope)
        require_permission(context.membership, Action.BUDGET, scope)
        return store.page(StoreQuery(f"ORG#{org_id}", "POLICY#", limit, cursor), Policy)

    @app.get("/admin/organizations/{org_id}/balance")
    def balance(
        org_id: str,
        actor: Annotated[Identity, Depends(identity)],
        scope: Literal["organization", "team", "account", "key"] = "organization",
        subject_id: Annotated[str | None, Query(alias="subjectId")] = None,
    ) -> Balance:
        resource = ResourceScope(org_id=OrgId(org_id))
        context = store.authority.current(actor, resource)
        require_permission(context.membership, Action.BUDGET, resource)
        subject = subject_id or (org_id if scope == "organization" else "")
        if not subject:
            msg = "invalid_request"
            raise AccessDeniedError(msg, 400)
        _ = policy_subject(store, org_id, scope, subject)
        policy = read_policy(store.authority, org_id, scope, subject)
        bucket = Budgets(store.client, store.ledger_table).read(
            f"ORG#{org_id}",
            bucket_key(scope, subject, billing_month(datetime.now(UTC))),
            policy.monthly_budget_microdollars,
        )
        return Balance.model_validate(bucket.model_dump())

    @app.patch("/admin/organizations/{org_id}/policies")
    def policy(
        org_id: str, body: PolicyWrite, actor: Annotated[Identity, Depends(identity)]
    ) -> Policy:
        scope = ResourceScope(org_id=OrgId(org_id))
        context = store.authority.current(actor, scope)
        return update_policy(store, context, body)


def update_policy(store: AdminStore, context: AuthContext, body: PolicyWrite) -> Policy:
    """Apply the same owner and balance transaction for HTTP and operator CLI."""
    org_id = context.organization.org_id
    scope = ResourceScope(org_id=org_id)
    require_permission(context.membership, Action.BUDGET, scope)
    target = policy_subject(
        store, org_id, body.scope, body.subject_id, require_active=True
    )
    current = read_policy(store.authority, org_id, body.scope, body.subject_id)
    if current.version != body.expected_version:
        msg = "version_conflict"
        raise AccessDeniedError(msg, 409)
    proposed = Policy.model_validate(
        body.model_dump(exclude={"expected_version"})
        | {"org_id": org_id, "version": current.version + 1}
    )
    now = datetime.now(UTC)
    writes = Budgets(store.client, store.ledger_table).policy_update(
        store.table.name, proposed, now
    )
    if body.scope == "key":
        key = store.authority.read(
            (f"ORG#{org_id}", f"KEY#{body.subject_id}"), StoredKey
        )
        if not key.enabled or key.org_id != org_id or key.key_id != body.subject_id:
            raise AccessDeniedError
        for pk, sk in (
            (f"ORG#{org_id}", f"KEY#{key.key_id}"),
            (f"KEY#{key.digest}", "META"),
        ):
            writes.append(
                {
                    "Update": {
                        "TableName": store.table.name,
                        "Key": {"pk": {"S": pk}, "sk": {"S": sk}},
                        "UpdateExpression": ("SET policyVersion = :policy, #v = :next"),
                        "ConditionExpression": (
                            "#v = :previous AND policyVersion = :oldpolicy "
                            "AND enabled = :enabled"
                        ),
                        "ExpressionAttributeNames": {"#v": "version"},
                        "ExpressionAttributeValues": {
                            ":policy": {"N": str(proposed.version)},
                            ":next": {"N": str(key.version + 1)},
                            ":previous": {"N": str(key.version)},
                            ":oldpolicy": {"N": str(current.version)},
                            ":enabled": {"BOOL": True},
                        },
                    }
                }
            )
    fences = {(stamp.pk, stamp.sk): stamp for stamp in context.versions}
    if target is not None:
        _ = fences.setdefault((target.pk, target.sk), target)
    writes.extend(
        {"ConditionCheck": stamp.condition(store.table.name)}
        for stamp in fences.values()
    )
    writes.append(
        outbox_put(
            store.ledger_table,
            AuditEvent(
                event_id=uuid4().hex,
                org_id=org_id,
                actor_user_sub=context.membership.user_sub,
                action="policy_updated",
                target_id=proposed.subject_id,
                created_at=now,
                before=AuditValues(version=current.version)
                if current.version
                else None,
                after=AuditValues(version=proposed.version),
                reason=None,
                evidence_reference=None,
            ),
        )
    )
    try:
        _ = store.client.transact_write_items(TransactItems=writes)
    except store.client.exceptions.TransactionCanceledException as error:
        msg = "version_conflict"
        raise AccessDeniedError(msg, 409) from error
    return proposed


def policy_subject(
    store: AdminStore,
    org_id: str,
    scope: str,
    subject: str,
    *,
    require_active: bool = False,
) -> VersionStamp | None:
    """Validate selectors against this organization and fence account activation."""
    pk = f"ORG#{org_id}"
    if scope == "organization":
        if subject != org_id:
            raise AccessDeniedError
    elif scope == "account":
        member = store.authority.read((pk, f"MEMBER#{subject}"), Membership)
        if (
            member.org_id != org_id
            or member.user_sub != subject
            or (require_active and not member.enabled)
        ):
            raise AccessDeniedError
        return VersionStamp(pk, f"MEMBER#{subject}", member.version)
    elif scope == "team":
        team = store.authority.read((pk, f"TEAM#{subject}"), Team)
        if team.org_id != org_id or team.team_id != subject:
            raise AccessDeniedError
    elif scope == "key":
        key = store.authority.read((pk, f"KEY#{subject}"), StoredKey)
        if key.org_id != org_id or key.key_id != subject:
            raise AccessDeniedError
    return None
