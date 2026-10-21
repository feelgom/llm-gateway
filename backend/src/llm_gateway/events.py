"""Metadata-only transactional outbox shared by admission and administration."""

from datetime import datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Final, Literal, assert_never
from uuid import uuid4

from pydantic import Field

from llm_gateway import catalog
from llm_gateway.dsql_models import AuditEvent, AuditValues, Tokens, UsageEvent
from llm_gateway.entities import AccessDeniedError, Identifier, Record

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.client import DynamoDBClient
    from mypy_boto3_dynamodb.type_defs import TransactWriteItemTypeDef

UNKNOWN_TOKENS: Final = Tokens(
    input=None, output=None, cache_read=None, cache_write=None, reasoning=None
)


def outbox_put(
    table_name: str, event: UsageEvent | AuditEvent
) -> "TransactWriteItemTypeDef":
    """Keep pending events indefinitely until both delivery and retention permit TTL."""
    return {
        "Put": {
            "TableName": table_name,
            "Item": {
                "pk": {"S": f"OUTBOX#{event.event_id}"},
                "sk": {"S": "META"},
                "kind": {"S": "usage" if isinstance(event, UsageEvent) else "audit"},
                "payload": {
                    "S": event.model_dump_json(by_alias=True, exclude_unset=True)
                },
                "status": {"S": "PENDING"},
                "pendingPk": {"S": "PENDING"},
                "pendingSk": {"S": f"{event.created_at.isoformat()}#{event.event_id}"},
            },
            "ConditionExpression": "attribute_not_exists(pk)",
        }
    }


class Admission(Record):
    """Server identifiers and hashes, never raw credentials or request bodies."""

    attempt_id: Identifier
    request_id: Identifier
    body_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    idempotency_key: Annotated[str, Field(min_length=1, max_length=128)] | None = None


def attempt_put(
    table_name: str, event: UsageEvent, previous: int
) -> "TransactWriteItemTypeDef":
    """Persist terminal TTL only after money is resolved."""
    item = {
        "pk": {"S": f"ATTEMPT#{event.attempt_id}"},
        "sk": {"S": "META"},
        "payload": {"S": event.model_dump_json(by_alias=True)},
        "revision": {"N": str(event.revision)},
    }
    if event.status in {"settled", "released"}:
        item["ttlEpochSeconds"] = {
            "N": str(int((event.updated_at + timedelta(days=90)).timestamp()))
        }
    else:
        item["unfinishedPk"] = {"S": "UNFINISHED"}
        item["unfinishedSk"] = {
            "S": f"{event.created_at.isoformat()}#{event.attempt_id}"
        }
    put: TransactWriteItemTypeDef = {
        "Put": {
            "TableName": table_name,
            "Item": item,
            "ConditionExpression": "attribute_not_exists(pk)",
        }
    }
    if previous:
        put["Put"]["ConditionExpression"] = "revision = :revision"
        put["Put"]["ExpressionAttributeValues"] = {":revision": {"N": str(previous)}}
    return put


def idempotency_put(
    client: "DynamoDBClient",
    table_name: str,
    digest: str,
    admission: Admission,
    now: datetime,
) -> "list[TransactWriteItemTypeDef]":
    """Reject duplicate credentials before checking money; expired TTL may linger."""
    if admission.idempotency_key is None:
        return []
    identity = sha256(f"{digest}:{admission.idempotency_key}".encode()).hexdigest()
    key = {"pk": {"S": f"IDEMPOTENCY#{identity}"}, "sk": {"S": "META"}}
    existing = client.get_item(TableName=table_name, Key=key, ConsistentRead=True).get(
        "Item"
    )
    if existing is not None and int(existing["ttlEpochSeconds"].get("N", "0")) > int(
        now.timestamp()
    ):
        msg = "duplicate_idempotency_key"
        raise AccessDeniedError(msg, 409)
    return [
        {
            "Put": {
                "TableName": table_name,
                "Item": {
                    **key,
                    "bodyHash": {"S": admission.body_hash},
                    "attemptId": {"S": admission.attempt_id},
                    "ttlEpochSeconds": {
                        "N": str(int((now + timedelta(days=90)).timestamp()))
                    },
                },
                "ConditionExpression": "attribute_not_exists(pk) OR #ttl <= :now",
                "ExpressionAttributeNames": {"#ttl": "ttlEpochSeconds"},
                "ExpressionAttributeValues": {":now": {"N": str(int(now.timestamp()))}},
            }
        }
    ]


class Transition(Record):
    """Validated financial outcome; unknown costs remain absent, never zero-filled."""

    status: Literal["dispatched", "settled", "unknown", "released"]
    known_cost: catalog.Money | None = None
    tokens: Tokens | None = None
    reason: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    evidence_reference: Annotated[str, Field(min_length=1, max_length=256)] | None = (
        None
    )


def transition_cost(current: UsageEvent, change: Transition) -> int | None:
    """Reject invalid state edges and any confirmed charge above the reservation."""
    allowed = {
        "reserved": {"dispatched", "released"},
        "dispatched": {"settled", "unknown"},
        "unknown": {"settled"},
    }
    if change.status not in allowed.get(current.status, set()):
        msg = "invalid_transition"
        raise AccessDeniedError(msg, 409)
    match change.status:
        case "released":
            return 0
        case "settled":
            if change.known_cost is None or change.known_cost > current.reserved_cost:
                msg = "invalid_settlement"
                raise AccessDeniedError(msg, 409)
            return change.known_cost
        case "dispatched" | "unknown":
            if change.known_cost is not None:
                msg = "invalid_settlement"
                raise AccessDeniedError(msg, 409)
            return None
        case _:
            assert_never(change.status)


def resolution_audit(
    previous: UsageEvent, current: UsageEvent, actor: str, change: Transition
) -> AuditEvent:
    """Record only money, revision, actor and bounded evidence metadata."""
    return AuditEvent(
        event_id=uuid4().hex,
        org_id=current.org_id,
        actor_user_sub=actor,
        action="attempt_resolved",
        target_id=current.attempt_id,
        created_at=current.updated_at,
        before=AuditValues(
            version=previous.revision,
            known_cost=None,
            reserved_cost=previous.reserved_cost,
        ),
        after=AuditValues(
            version=current.revision, known_cost=current.known_cost, reserved_cost=0
        ),
        reason=change.reason,
        evidence_reference=change.evidence_reference,
    )
