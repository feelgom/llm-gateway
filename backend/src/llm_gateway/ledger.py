"""Atomic admission and revisioned financial state transitions."""

from dataclasses import dataclass
from datetime import datetime
from secrets import randbelow
from time import sleep
from typing import TYPE_CHECKING, Final
from uuid import uuid4

from botocore.exceptions import ClientError

from llm_gateway.auth import Authority, require_permission
from llm_gateway.budget import (
    BalanceChange,
    Budgets,
    billing_month,
    bucket_key,
    policy_key,
    read_policy,
)
from llm_gateway.catalog import Provider
from llm_gateway.dsql_models import UsageEvent
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    OrgId,
    ResourceScope,
    VersionStamp,
)
from llm_gateway.events import (
    UNKNOWN_TOKENS,
    Admission,
    Transition,
    attempt_put,
    idempotency_put,
    outbox_put,
    resolution_audit,
    transition_cost,
)

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

    from llm_gateway.catalog import PreparedCall


MAX_RETRIES: Final = 8


def require_revision(current: UsageEvent, expected: int | None) -> None:
    """Prevent owner resolution from claiming a competing revision as its success."""
    if expected is not None and current.revision != expected:
        msg = "version_conflict"
        raise AccessDeniedError(msg, 409)


@dataclass(frozen=True, slots=True)
class Ledger:
    """The client is a low-level client, independent of resource serialization hooks."""

    client: "DynamoDBClient"
    control: Authority
    table_name: str

    def read(self, attempt_id: str) -> UsageEvent:
        """Read authoritative state strongly before changing its revision."""
        item = self.client.get_item(
            TableName=self.table_name,
            Key={"pk": {"S": f"ATTEMPT#{attempt_id}"}, "sk": {"S": "META"}},
            ConsistentRead=True,
        ).get("Item")
        if item is None:
            msg = "attempt_not_found"
            raise AccessDeniedError(msg, 404)
        return UsageEvent.model_validate_json(item["payload"].get("S", ""))

    def reserve(
        self,
        context: AuthContext,
        prepared: "PreparedCall",
        admission: Admission,
        now: datetime,
    ) -> UsageEvent:
        """Admit one request with authority, money, RPM and outbox atomically fenced."""
        key = context.key
        if key is None or key.expires_at <= now or not key.enabled:
            msg = "invalid_api_key"
            raise AccessDeniedError(msg, 401)
        alias = prepared.model_stamp.sk.removeprefix("MODEL#")
        if (
            alias not in key.allowed_models
            or prepared.model_stamp.pk != f"ORG#{key.org_id}"
        ):
            raise AccessDeniedError
        policies = tuple(
            read_policy(self.control, key.org_id, scope, subject)
            for scope, subject in (
                ("organization", key.org_id),
                ("team", key.team_id),
                ("key", key.key_id),
                ("account", key.owner_user_sub),
            )
        )
        if policies[2].version != key.policy_version:
            msg = "policy_unavailable"
            raise AccessDeniedError(msg, 503)
        event = UsageEvent(
            schema_version=1,
            account_budget_applied=True,
            event_id=uuid4().hex,
            attempt_id=admission.attempt_id,
            request_id=admission.request_id,
            revision=1,
            org_id=key.org_id,
            team_id=key.team_id,
            key_id=key.key_id,
            user_id=key.owner_user_sub,
            provider=Provider(prepared.provider_model.split("/", 1)[0]).value,
            model=alias,
            price_version=prepared.price_version,
            tokens=UNKNOWN_TOKENS,
            known_cost=None,
            reserved_cost=prepared.reservation_microdollars,
            confidence="unknown",
            status="reserved",
            created_at=now,
            updated_at=now,
            billing_month=billing_month(now),
            latency_ms=None,
            ttft_ms=None,
            error_code=None,
        )
        fences = (
            *context.versions,
            prepared.model_stamp,
            *(
                VersionStamp(f"ORG#{key.org_id}", policy_key(p), p.version)
                for p in policies
            ),
        )
        for retry in range(MAX_RETRIES):
            writes: list[TransactWriteItemTypeDef] = [
                {"ConditionCheck": stamp.condition(self.control.table.name)}
                for stamp in fences
            ]
            writes.extend(
                idempotency_put(
                    self.client, self.table_name, key.digest, admission, now
                )
            )
            budgets = Budgets(self.client, self.table_name)
            for policy in policies:
                writes.append(
                    budgets.change(
                        f"ORG#{key.org_id}",
                        bucket_key(
                            policy.scope, policy.subject_id, event.billing_month
                        ),
                        BalanceChange(
                            event.reserved_cost,
                            0,
                            policy.monthly_budget_microdollars,
                            admission=True,
                        ),
                    )
                )
                writes.extend(budgets.rpm(policy, now))
            writes.extend(
                (
                    attempt_put(self.table_name, event, 0),
                    outbox_put(self.table_name, event),
                )
            )
            try:
                _ = self.client.transact_write_items(TransactItems=writes)
            except self.client.exceptions.TransactionCanceledException as error:
                reasons = error.response.get("CancellationReasons", [])
                # AWS orders reasons like writes; only the leading fences are immutable.
                if len(reasons) == len(writes) and any(
                    reason.get("Code") == "ConditionalCheckFailed"
                    for reason in reasons[: len(fences)]
                ):
                    msg = "admission_state_changed"
                    raise AccessDeniedError(msg, 409) from error
                if retry == MAX_RETRIES - 1:
                    msg = "admission_conflict"
                    raise AccessDeniedError(msg, 409) from error
                sleep(randbelow(20) / 1000 * (retry + 1))
            else:
                return event
        raise AssertionError

    def transition(
        self,
        attempt_id: str,
        change: Transition,
        now: datetime,
        *,
        owner: AuthContext | None = None,
        expected_revision: int | None = None,
    ) -> UsageEvent:
        """Commit state, balances, revision and immutable outbox as one transaction."""
        current = self.read(attempt_id)
        require_revision(current, expected_revision)
        if current.status in {"settled", "released"}:
            return current
        known_cost = transition_cost(current, change)
        writes: list[TransactWriteItemTypeDef] = []
        adjusted = current.status == "unknown"
        if adjusted:
            if owner is None or not change.reason or not change.evidence_reference:
                raise AccessDeniedError
            require_permission(
                owner.membership,
                Action.RECONCILE,
                ResourceScope(org_id=OrgId(current.org_id)),
            )
            writes.extend(
                {"ConditionCheck": stamp.condition(self.control.table.name)}
                for stamp in owner.versions
            )
        event = UsageEvent.model_validate(
            current.model_dump()
            | {
                "event_id": uuid4().hex,
                "revision": current.revision + 1,
                "status": change.status,
                "known_cost": known_cost,
                "updated_at": now,
                "tokens": change.tokens or current.tokens,
                "confidence": "admin_adjusted"
                if adjusted
                else ("confirmed" if known_cost is not None else "unknown"),
            }
        )
        if known_cost is not None:
            budgets = Budgets(self.client, self.table_name)
            scopes = (
                ("organization", current.org_id),
                ("team", current.team_id),
                ("key", current.key_id),
            )
            scopes += (
                (("account", current.user_id),)
                if current.account_budget_applied
                else ()
            )
            for scope, subject in scopes:
                sk = bucket_key(scope, subject, current.billing_month)
                writes.append(
                    budgets.change(
                        f"ORG#{current.org_id}",
                        sk,
                        BalanceChange(-current.reserved_cost, known_cost),
                    )
                )
        writes.extend(
            (
                attempt_put(self.table_name, event, current.revision),
                outbox_put(self.table_name, event),
            )
        )
        if adjusted and owner is not None:
            writes.append(
                outbox_put(
                    self.table_name,
                    resolution_audit(current, event, owner.membership.user_sub, change),
                )
            )
        try:
            _ = self.client.transact_write_items(TransactItems=writes)
        except ClientError as error:
            if (
                error.response.get("Error", {}).get("Code")
                != "TransactionCanceledException"
            ):
                raise
            latest = self.read(attempt_id)
            require_revision(latest, expected_revision)
            if latest.status in {"settled", "released"}:
                return latest
            msg = "settlement_conflict"
            raise AccessDeniedError(msg, 409) from error
        return event
