"""Validate and release only the router's current durable permit ownership."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, ClassVar
from uuid import UUID  # noqa: TC003 - Pydantic resolves the runtime field annotation

from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field

from llm_gateway.entities import AccessDeniedError, Integer

if TYPE_CHECKING:
    from starlette.datastructures import Headers

    from llm_gateway.lifecycle import Lifecycle, RuntimeClients


class Permit(BaseModel):
    """Header identity is a selector, never permission by itself."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    slot: Annotated[str, Field(pattern=r"^[0-2]$")]
    permit: Annotated[str, Field(pattern=r"^[0-7]$")]
    generation: UUID
    request_id: UUID
    attempt_id: UUID

    @classmethod
    def headers(cls, headers: Headers) -> Permit:
        """Parse the complete internal identity before querying storage."""
        return cls.model_validate(
            {
                name: headers.get("x-gateway-" + name.replace("_", "-"))
                for name in cls.model_fields
            }
        )

    def verify(self, lifecycle: Lifecycle, clients: RuntimeClients) -> float:
        """Strong reads fence restored runtimes and preserve the original deadline."""
        payload = lifecycle.payload
        if (
            payload is None
            or str(payload.slot) != self.slot
            or payload.generation != str(self.generation)
        ):
            code = "invalid_permit"
            raise AccessDeniedError(code, 403)
        meta = clients.pool.get_item(
            Key={"pk": f"SLOT#{self.slot}", "sk": "META"}, ConsistentRead=True
        ).get("Item", {})
        item = clients.pool.get_item(
            Key={"pk": f"SLOT#{self.slot}", "sk": f"PERMIT#{self.permit}"},
            ConsistentRead=True,
        ).get("Item", {})
        if (
            meta.get("generation") != str(self.generation)
            or meta.get("microvmId") != lifecycle.microvm_id
            or meta.get("status") not in {"ready", "draining"}
            or item.get("generation") != str(self.generation)
            or item.get("requestId") != str(self.request_id)
            or item.get("attemptId") != str(self.attempt_id)
        ):
            code = "invalid_permit"
            raise AccessDeniedError(code, 403)
        return Expiry.model_validate(item).expires_at - 120

    def release(self, clients: RuntimeClients) -> None:
        """Prevent stale completions from deleting a replacement request's permit."""
        try:
            _ = clients.pool.delete_item(
                Key={"pk": f"SLOT#{self.slot}", "sk": f"PERMIT#{self.permit}"},
                ConditionExpression=(
                    "generation = :g AND requestId = :r AND attemptId = :a"
                ),
                ExpressionAttributeValues={
                    ":g": str(self.generation),
                    ":r": str(self.request_id),
                    ":a": str(self.attempt_id),
                },
            )
        except ClientError as error:
            if (
                error.response.get("Error", {}).get("Code")
                != "ConditionalCheckFailedException"
            ):
                raise


class Expiry(BaseModel):
    """DynamoDB numbers parse exactly; TTL deletion is never a clock."""

    expires_at: Integer = Field(alias="expiresAt")
