"""Version-fenced model administration; proof issuance stays with the operator."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, Query, Request, Response
from pydantic import SecretStr

from llm_gateway.admin_credentials import Credentials
from llm_gateway.admin_models import ModelCreate, ModelPatch, ModelView
from llm_gateway.admin_store import AdminStore, Mutation, Write
from llm_gateway.auth import Identity, require_permission
from llm_gateway.catalog import (
    CatalogError,
    CatalogModel,
    Provider,
    Readiness,
    validate_enable,
)
from llm_gateway.dsql_models import AuditEvent, AuditValues
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    AuthContext,
    OrgId,
    ResourceScope,
    VersionStamp,
)


def save_model(
    store: AdminStore, context: AuthContext, model: CatalogModel, previous: int
) -> None:
    """Commit current authority, model version and redacted audit atomically."""
    store.commit(
        Mutation(
            (
                Write(
                    VersionStamp(
                        f"ORG#{model.org_id}", f"MODEL#{model.alias}", previous
                    ),
                    model,
                ),
            ),
            context.versions,
            AuditEvent(
                event_id=uuid4().hex,
                org_id=model.org_id,
                actor_user_sub=context.membership.user_sub,
                action="model_created"
                if not previous
                else "model_updated"
                if model.enabled
                else "model_disabled",
                target_id=model.alias,
                created_at=datetime.now(UTC),
                before=AuditValues(version=previous) if previous else None,
                after=AuditValues(version=model.version),
                reason=None,
                evidence_reference=None,
            ),
        )
    )


@dataclass(frozen=True, slots=True)
class Models:
    """Reuse the management store for current-authority model changes."""

    store: AdminStore
    credentials: Credentials | None

    def authority(self, org_id: str, actor: Identity) -> AuthContext:
        """Resolve and fence the actor current membership."""
        scope = ResourceScope(org_id=OrgId(org_id))
        context = self.store.authority.current(actor, scope)
        require_permission(context.membership, Action.MODELS, scope)
        return context

    def readiness(self, model: CatalogModel) -> Readiness:
        """Inspect credential metadata without reading secret values."""
        secrets = frozenset[str]()
        if model.credential_reference is not None:
            if self.credentials is None:
                msg = "credential_unavailable"
                raise AccessDeniedError(msg, 503)
            secrets = self.credentials.available(
                model.credential_reference, model.org_id, trusted_association=True
            )
        return Readiness(
            datetime.now(UTC),
            secrets,
            self.credentials is not None and self.credentials.bedrock_iam_available,
        )

    def checked(self, model: CatalogModel) -> None:
        """Enforce deployment and tenant scope for supplied references."""
        if "://" in model.provider_model_id:
            msg = "invalid_request"
            raise AccessDeniedError(msg, 400)
        if (
            model.provider == Provider.BEDROCK
            and model.credential_reference is not None
        ):
            msg = "invalid_credential_reference"
            raise AccessDeniedError(msg, 400)
        if model.credential_reference is not None:
            if self.credentials is None:
                msg = "credential_unavailable"
                raise AccessDeniedError(msg, 503)
            self.credentials.check(model.credential_reference, model.org_id)

    def update(
        self, org_id: str, alias: str, body: ModelPatch, actor: Identity
    ) -> CatalogModel:
        """Invalidate approvals on config changes and fence every revision."""
        context = self.authority(org_id, actor)
        current = self.store.authority.read(
            (f"ORG#{org_id}", f"MODEL#{alias}"), CatalogModel
        )
        if current.org_id != org_id or current.alias != alias:
            raise AccessDeniedError
        if current.version != body.expected_version:
            msg = "version_conflict"
            raise AccessDeniedError(msg, 409)
        changes = body.model_dump(
            exclude={"expected_version", "secret"}, exclude_unset=True
        )
        proposed = CatalogModel.model_validate(current.model_dump() | changes)
        unchanged = (
            proposed.fingerprint() == current.fingerprint() and body.secret is None
        )
        if not unchanged:
            if body.secret is not None:
                proposed = proposed.model_copy(update={"credential_reference": None})
            self.checked(proposed)
            proposed = proposed.model_copy(
                update={
                    "verification": None,
                    "reasoning_bound_verified": False,
                    "enabled": False,
                }
            )
            if body.enabled:
                msg = "verification_unavailable"
                raise AccessDeniedError(msg, 503)
        if proposed.enabled:
            try:
                validate_enable(current, self.readiness(current))
            except CatalogError:
                msg = "verification_unavailable"
                raise AccessDeniedError(msg, 503) from None
        proposed = proposed.model_copy(update={"version": current.version + 1})
        proof = current.verification
        if (
            unchanged
            and proof is not None
            and proof.fingerprint == current.fingerprint()
        ):
            proposed = proposed.model_copy(
                update={
                    "verification": proof.model_copy(
                        update={"fingerprint": proposed.fingerprint()}
                    )
                }
            )
        else:
            proposed = proposed.model_copy(update={"verification": None})
        if body.secret is not None and "credential_reference" in body.model_fields_set:
            msg = "invalid_request"
            raise AccessDeniedError(msg, 400)
        return self.commit(context, proposed, current.version, body.secret)

    def commit(
        self,
        context: AuthContext,
        model: CatalogModel,
        previous: int,
        secret: SecretStr | None,
    ) -> CatalogModel:
        """Compensate only a credential created by this request on a rejected commit."""
        reference = None
        if secret is not None:
            if self.credentials is None:
                msg = "credential_unavailable"
                raise AccessDeniedError(msg, 503)
            if model.provider == Provider.BEDROCK:
                msg = "invalid_request"
                raise AccessDeniedError(msg, 400)
            reference = self.credentials.create(model.org_id, secret)
            model = model.model_copy(update={"credential_reference": reference})
        try:
            save_model(self.store, context, model, previous)
        except AccessDeniedError:
            if reference is not None and self.credentials is not None:
                self.credentials.discard(reference, model.org_id)
            raise
        except (BotoCoreError, ClientError):
            # A lost response may follow a committed transaction; retain its credential.
            logging.getLogger(__name__).error(  # noqa: TRY400 - safe identifiers only
                "model_commit_unconfirmed org=%s alias=%s reference=%s",
                model.org_id,
                model.alias,
                reference,
            )
            msg = "credential_unavailable"
            raise AccessDeniedError(msg, 503) from None
        return model

    def create(self, org_id: str, body: ModelCreate, actor: Identity) -> CatalogModel:
        """Register only disabled configurations, with no client-supplied proof."""
        context = self.authority(org_id, actor)
        model = CatalogModel.model_validate(
            body.model_dump(exclude={"secret"})
            | {
                "org_id": org_id,
                "version": 1,
                "reasoning_bound_verified": False,
            }
        )
        self.checked(model)
        if body.secret is not None and model.credential_reference is not None:
            msg = "invalid_request"
            raise AccessDeniedError(msg, 400)
        return self.commit(context, model, 0, body.secret)


def register(
    app: FastAPI,
    store: AdminStore,
    identity: Callable[[Request], Identity],
    credentials: Credentials | None,
) -> None:
    """Expose versioned model operations without proof or secret response fields."""
    models = Models(store, credentials)

    @app.post(
        "/admin/organizations/{org_id}/models",
        status_code=201,
        response_model_exclude={"verification"},
    )
    def create(
        org_id: str, body: ModelCreate, actor: Annotated[Identity, Depends(identity)]
    ) -> ModelView:
        return ModelView.from_catalog(models.create(org_id, body, actor))

    @app.patch(
        "/admin/organizations/{org_id}/models/{alias}",
        response_model_exclude={"verification"},
    )
    def patch(
        org_id: str,
        alias: str,
        body: ModelPatch,
        actor: Annotated[Identity, Depends(identity)],
    ) -> ModelView:
        return ModelView.from_catalog(models.update(org_id, alias, body, actor))

    @app.delete("/admin/organizations/{org_id}/models/{alias}", status_code=204)
    def disable(
        org_id: str,
        alias: str,
        actor: Annotated[Identity, Depends(identity)],
        expected_version: Annotated[int, Query(alias="expectedVersion", ge=1)],
    ) -> Response:
        _ = models.update(
            org_id,
            alias,
            ModelPatch(expected_version=expected_version, enabled=False),
            actor,
        )
        return Response(status_code=204)
