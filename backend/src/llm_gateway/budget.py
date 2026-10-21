"""UTC monthly balances with optimistic, transactional revision fencing."""

from dataclasses import dataclass
from datetime import UTC
from http import HTTPStatus
from typing import TYPE_CHECKING

from llm_gateway import catalog
from llm_gateway.entities import (
    AccessDeniedError,
    Integer,
    OrgId,
    Policy,
    Record,
)

if TYPE_CHECKING:
    from datetime import datetime

    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

    from llm_gateway.auth import Authority


class Bucket(Record):
    """A finite limit may leave negative available after a policy reduction."""

    limit: catalog.Money | None
    used: catalog.Money = 0
    reserved: catalog.Money = 0
    revision: Integer = 0

    @property
    def available(self) -> int | None:
        """Unlimited balances have no finite available amount."""
        return None if self.limit is None else self.limit - self.used - self.reserved


@dataclass(frozen=True, slots=True)
class BalanceChange:
    """A reservation changes the limit; settlement preserves the stored limit."""

    reserved: int
    used: int
    limit: int | None = None
    admission: bool = False
    replace_limit: bool = False


@dataclass(frozen=True, slots=True)
class Budgets:
    """Build transaction entries; only the ledger commits financial changes."""

    client: "DynamoDBClient"
    table_name: str

    def read(self, pk: str, sk: str, limit: int | None) -> Bucket:
        """Read a revision strongly before constructing its conditional replacement."""
        response = self.client.get_item(
            TableName=self.table_name,
            Key={"pk": {"S": pk}, "sk": {"S": sk}},
            ConsistentRead=True,
        )
        item = response.get("Item")
        return (
            Bucket(limit=limit)
            if item is None
            else Bucket.model_validate_json(item["payload"].get("S", ""))
        )

    def change(
        self,
        pk: str,
        sk: str,
        change: BalanceChange,
    ) -> "TransactWriteItemTypeDef":
        """Fence the balance used for admission and prevent lost refunds."""
        current = self.read(pk, sk, change.limit)
        limit = (
            change.limit if change.admission or change.replace_limit else current.limit
        )
        new = Bucket(
            limit=limit,
            used=current.used + change.used,
            reserved=current.reserved + change.reserved,
            revision=current.revision + 1,
        )
        if change.admission and new.available is not None and new.available < 0:
            msg = "budget_exceeded"
            raise AccessDeniedError(msg, 429)
        item = {
            "pk": {"S": pk},
            "sk": {"S": sk},
            "payload": {"S": new.model_dump_json()},
            "revision": {"N": str(new.revision)},
            "used": {"N": str(new.used)},
            "reserved": {"N": str(new.reserved)},
        }
        if new.available is not None:
            item["available"] = {"N": str(new.available)}
        put: TransactWriteItemTypeDef = {
            "Put": {
                "TableName": self.table_name,
                "Item": item,
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        }
        if current.revision:
            put["Put"]["ConditionExpression"] = "revision = :revision"
            put["Put"]["ExpressionAttributeValues"] = {
                ":revision": {"N": str(current.revision)}
            }
        return put

    def rpm(self, policy: Policy, now: "datetime") -> "list[TransactWriteItemTypeDef]":
        """Enforce fixed windows without relying on asynchronous TTL removal."""
        if policy.rpm is None:
            return []
        window = int(now.timestamp()) // 60
        key = {
            "pk": {"S": f"ORG#{policy.org_id}"},
            "sk": {"S": f"RPM#{policy.scope}#{policy.subject_id}#{window}"},
        }
        current = self.client.get_item(
            TableName=self.table_name, Key=key, ConsistentRead=True
        ).get("Item", {})
        if int(current.get("count", {}).get("N", "0")) >= policy.rpm:
            msg = "rate_limit_exceeded"
            raise AccessDeniedError(msg, 429)
        return [
            {
                "Update": {
                    "TableName": self.table_name,
                    "Key": key,
                    "UpdateExpression": "ADD #n :one",
                    "ConditionExpression": "attribute_not_exists(#n) OR #n < :limit",
                    "ExpressionAttributeNames": {"#n": "count"},
                    "ExpressionAttributeValues": {
                        ":one": {"N": "1"},
                        ":limit": {"N": str(policy.rpm)},
                    },
                }
            }
        ]

    def policy_update(
        self, control_table: str, policy: Policy, now: "datetime"
    ) -> "list[TransactWriteItemTypeDef]":
        """Caller must add current owner fences and audit to this same transaction."""
        item = {
            "pk": {"S": f"ORG#{policy.org_id}"},
            "sk": {"S": policy_key(policy)},
            "orgId": {"S": policy.org_id},
            "scope": {"S": policy.scope},
            "subjectId": {"S": policy.subject_id},
            "version": {"N": str(policy.version)},
            "monthlyBudgetMicrodollars": {"NULL": True}
            if policy.monthly_budget_microdollars is None
            else {"N": str(policy.monthly_budget_microdollars)},
            "rpm": {"NULL": True} if policy.rpm is None else {"N": str(policy.rpm)},
        }
        put: TransactWriteItemTypeDef = {
            "Put": {
                "TableName": control_table,
                "Item": item,
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        }
        if policy.version > 1:
            put["Put"].update(
                ConditionExpression="#version = :previous",
                ExpressionAttributeNames={"#version": "version"},
                ExpressionAttributeValues={":previous": {"N": str(policy.version - 1)}},
            )
        return [
            put,
            self.change(
                f"ORG#{policy.org_id}",
                bucket_key(policy.scope, policy.subject_id, billing_month(now)),
                BalanceChange(
                    0, 0, policy.monthly_budget_microdollars, replace_limit=True
                ),
            ),
        ]


def policy_key(policy: Policy) -> str:
    """Locate policy authority independently of monthly accounting buckets."""
    return f"POLICY#{policy.scope}#{policy.subject_id}"


def read_policy(authority: "Authority", org: str, scope: str, subject: str) -> Policy:
    """Fail closed when a stored policy does not belong to its requested identity."""
    try:
        policy = authority.read((f"ORG#{org}", f"POLICY#{scope}#{subject}"), Policy)
    except AccessDeniedError as error:
        if scope == "account" and error.status == HTTPStatus.FORBIDDEN:
            return Policy(
                org_id=OrgId(org),
                scope=scope,
                subject_id=subject,
                monthly_budget_microdollars=None,
                rpm=None,
                version=0,
            )
        msg = "policy_unavailable"
        raise AccessDeniedError(msg, 503) from error
    if (policy.org_id, policy.scope, policy.subject_id) != (org, scope, subject):
        msg = "policy_unavailable"
        raise AccessDeniedError(msg, 503)
    return policy


def bucket_key(scope: str, subject: str, month: str) -> str:
    """Keep settlement pinned to the month in which admission occurred."""
    return f"BUDGET#{scope}#{subject}#{month}"


def billing_month(now: "datetime") -> str:
    """Use the UTC calendar rather than the caller's local timezone."""
    return now.astimezone(UTC).strftime("%Y-%m")
