"""FastAPI management surface; production and QA inject distinct identity sources."""

from collections.abc import Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from llm_gateway import (
    admin_attempts,
    admin_keys,
    admin_member_routes,
    admin_model_routes,
    admin_org_routes,
    admin_policy_routes,
    admin_team_routes,
    admin_usage_routes,
)
from llm_gateway.admin_credentials import Credentials
from llm_gateway.admin_models import MemberProfile
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import Identity
from llm_gateway.entities import (
    AccessDeniedError,
)


def create_app(  # noqa: PLR0913 - explicit production adapters
    store: AdminStore,
    verify: Callable[[str, frozenset[str]], Identity],
    existing_user: Callable[[str], None],
    profile: Callable[[str], MemberProfile] | None = None,
    usage: admin_usage_routes.UsageReader | None = None,
    *,
    credentials: Credentials | None = None,
    usage_summary: admin_usage_routes.SummaryReader | None = None,
    audit: admin_usage_routes.AuditReader | None = None,
) -> FastAPI:
    """Only verified subjects cross into domain services; JWT roles are discarded."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(AccessDeniedError)
    async def denied(_request: Request, error: AccessDeniedError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status,
            content={
                "error": {
                    "message": error.code,
                    "type": "invalid_request_error",
                    "param": None,
                    "code": error.code,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    async def invalid(
        _request: Request, _error: RequestValidationError | ValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": "invalid_request",
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "invalid_request",
                }
            },
        )

    def identity(request: Request) -> Identity:
        authorization = request.headers.get("authorization", "")
        if not authorization.startswith("Bearer "):
            msg = "invalid_token"
            raise AccessDeniedError(msg, 401)
        scope = "gateway/read" if request.method == "GET" else "gateway/write"
        return verify(authorization[7:], frozenset({scope}))

    admin_org_routes.register(app, store, identity, profile)
    admin_usage_routes.register(
        app, store, identity, usage, summary_reader=usage_summary, audit_reader=audit
    )
    admin_team_routes.register(app, store, identity)
    admin_member_routes.register(app, store, identity, existing_user, profile)
    admin_keys.register(app, store, identity)
    admin_policy_routes.register(app, store, identity)
    admin_model_routes.register(app, store, identity, credentials)
    admin_attempts.register(app, store, identity)
    return app
