"""Production JWKS verification over localhost with in-memory synthetic keys."""

from __future__ import annotations

import importlib
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import TYPE_CHECKING

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from pydantic import ValidationError

from llm_gateway.entities import AccessDeniedError
from tests.unit import test_auth

if TYPE_CHECKING:
    from collections.abc import Iterator

    from llm_gateway.admin_runtime import ProductionVerifier

signing_key = test_auth.signing_key


@pytest.fixture
def jwks_url(
    signing_key: rsa.RSAPrivateKey, request: pytest.FixtureRequest
) -> Iterator[str]:
    public = signing_key.public_key()
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public))
    if getattr(request, "param", "rsa") == "ec":
        public = ec.generate_private_key(ec.SECP256R1()).public_key()
        jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(public))
    body = json.dumps({"keys": [jwk | {"kid": "local", "use": "sig"}]}).encode()
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: str) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/.well-known/jwks.json"
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    assert server.socket.fileno() == -1
    request.node.user_properties.extend(
        [
            ("jwks_http_paths", json.dumps(requests)),
            ("jwks_port", server.server_port),
            ("jwks_thread_stopped", not thread.is_alive()),
            ("jwks_socket_closed", server.socket.fileno() == -1),
        ]
    )


@pytest.fixture
def production_verifier(
    monkeypatch: pytest.MonkeyPatch, jwks_url: str
) -> Iterator[ProductionVerifier]:
    # Import the complete production module without consulting real AWS credentials.
    for name, value in {
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_ACCESS_KEY_ID": "synthetic",
        "AWS_SECRET_ACCESS_KEY": "synthetic",
        "AWS_DEFAULT_REGION": "ap-northeast-1",
        "AWS_EC2_METADATA_DISABLED": "true",
        "COGNITO_ISSUER": test_auth.claims()["iss"],
        "COGNITO_CLIENT_ID": "client",
        "COGNITO_POOL_ID": "pool",
        "CONTROL_TABLE": "control",
        "LEDGER_TABLE": "ledger",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    name = "llm_gateway.admin_runtime"
    module = importlib.import_module(name)
    try:
        yield module.ProductionVerifier(
            test_auth.claims()["iss"], "client", jwt.PyJWKClient(jwks_url, timeout=2)
        )
    finally:
        sys.modules.pop(name, None)


def test_production_verifier_accepts_signed_access_token(
    production_verifier: ProductionVerifier, signing_key: rsa.RSAPrivateKey
) -> None:
    # Given: real RSA signature and a real PyJWKClient HTTP response.
    token = jwt.encode(
        test_auth.claims(), signing_key, algorithm="RS256", headers={"kid": "local"}
    )
    # When
    identity = production_verifier.verify(token, frozenset({"gateway/read"}))
    # Then
    assert identity.user_sub == "user"


def test_production_verifier_rejects_wrong_signature(
    production_verifier: ProductionVerifier,
) -> None:
    # Given
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(
        test_auth.claims(), stranger, algorithm="RS256", headers={"kid": "local"}
    )
    # When / Then
    with pytest.raises(AccessDeniedError) as error:
        production_verifier.verify(token, frozenset({"gateway/read"}))
    assert error.value.status == 401
    assert isinstance(error.value.__cause__, jwt.InvalidSignatureError)


def test_production_verifier_rejects_malformed_token(
    production_verifier: ProductionVerifier,
) -> None:
    # Given / When / Then
    with pytest.raises(AccessDeniedError) as error:
        production_verifier.verify("malformed", frozenset({"gateway/read"}))
    assert error.value.status == 401


@pytest.mark.parametrize("jwks_url", ["ec"], indirect=True)
def test_production_verifier_rejects_non_rsa_jwks_key(
    production_verifier: ProductionVerifier, signing_key: rsa.RSAPrivateKey
) -> None:
    # Given: a valid PyJWK with the wrong cryptographic key type.
    token = jwt.encode(
        test_auth.claims(), signing_key, algorithm="RS256", headers={"kid": "local"}
    )
    # When / Then: the real SigningKey model must reject the boundary value.
    with pytest.raises(AccessDeniedError) as error:
        production_verifier.verify(token, frozenset({"gateway/read"}))
    assert error.value.status == 401
    assert isinstance(error.value.__cause__, ValidationError)
    assert error.value.__cause__.title == "SigningKey"
    assert error.value.__cause__.errors(include_input=False)[0]["loc"] == ("key",)
