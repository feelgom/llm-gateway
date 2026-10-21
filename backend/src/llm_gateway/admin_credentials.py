"""Immutable tenant-scoped credential writes, with no secret readback."""

import logging
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import SecretStr

from llm_gateway.entities import AccessDeniedError


class CredentialClient(Protocol):
    """Minimal Secrets Manager surface; never read or overwrite a value."""

    def create_secret(self, *, Name: str, SecretString: str) -> dict[str, object]:  # noqa: N803
        """Create an immutable randomly named credential."""
        ...

    def delete_secret(
        self,
        *,
        SecretId: str,  # noqa: N803
        ForceDeleteWithoutRecovery: bool,  # noqa: N803
    ) -> dict[str, object]:
        """Delete only a new unreferenced credential after a rejected commit."""
        ...

    def describe_secret(self, *, SecretId: str) -> dict[str, object]:  # noqa: N803
        """Check existence without retrieving credential material."""
        ...


@dataclass(frozen=True, slots=True)
class Credentials:
    """Only this deployment's account and organization's namespace are allowed."""

    client: CredentialClient
    account_id: str
    bedrock_iam_available: bool = False

    def check(
        self, reference: str, org_id: str, *, trusted_association: bool = False
    ) -> None:
        """Reject references outside Tokyo and the current tenant before AWS calls."""
        namespace = "llm-gateway/providers/" + (
            "" if trusted_association else f"{org_id}/"
        )
        account = self.account_id
        prefix = f"arn:aws:secretsmanager:ap-northeast-1:{account}:secret:{namespace}"
        if not reference.startswith(prefix):
            msg = "invalid_credential_reference"
            raise AccessDeniedError(msg, 400)

    def available(
        self, reference: str, org_id: str, *, trusted_association: bool = False
    ) -> frozenset[str]:
        """Fail closed on unavailable or scheduled-for-deletion credentials."""
        self.check(reference, org_id, trusted_association=trusted_association)
        try:
            result = self.client.describe_secret(SecretId=reference)
        except (BotoCoreError, ClientError):
            msg = "credential_unavailable"
            raise AccessDeniedError(msg, 503) from None
        if result.get("ARN") != reference or result.get("DeletedDate"):
            msg = "credential_unavailable"
            raise AccessDeniedError(msg, 503)
        return frozenset({reference})

    def create(self, org_id: str, value: SecretStr) -> str:
        """Create a fresh value without rotating any active reference."""
        name = f"llm-gateway/providers/{org_id}/{uuid4().hex}"
        try:
            result = self.client.create_secret(
                Name=name, SecretString=value.get_secret_value()
            )
        except (BotoCoreError, ClientError):
            logging.getLogger(__name__).error(  # noqa: TRY400 - never log credential-bearing SDK exceptions
                "credential_create_unconfirmed name=%s", name
            )
            msg = "credential_unavailable"
            raise AccessDeniedError(msg, 503) from None
        reference = result.get("ARN")
        if not isinstance(reference, str):
            msg = "credential_unavailable"
            raise AccessDeniedError(msg, 503)
        self.check(reference, org_id)
        if not reference.startswith(
            f"arn:aws:secretsmanager:ap-northeast-1:{self.account_id}:secret:{name}-"
        ):
            msg = "credential_unavailable"
            raise AccessDeniedError(msg, 503)
        return reference

    def discard(self, reference: str, org_id: str) -> None:
        """Remove only this request's newly created, uncommitted credential."""
        self.check(reference, org_id)
        try:
            _ = self.client.delete_secret(
                SecretId=reference, ForceDeleteWithoutRecovery=True
            )
        except (BotoCoreError, ClientError):
            logging.getLogger(__name__).error(  # noqa: TRY400 - SDK exceptions may contain secrets
                "credential_cleanup_failed reference=%s", reference
            )
            code = "credential_cleanup_failed"
            raise AccessDeniedError(code, 503) from None
