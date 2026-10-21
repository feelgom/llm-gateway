"""Owned DynamoDB Local and real uvicorn HTTP with synthetic Cognito identity."""

import json
import re
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit

import boto3
import httpx
import jwt
from jsonschema import Draft202012Validator
import uvicorn
from botocore.exceptions import EndpointConnectionError
from cryptography.hazmat.primitives.asymmetric import rsa

from llm_gateway.admin import create_app
from llm_gateway.admin_store import AdminStore
from llm_gateway.auth import CognitoVerifier
from llm_gateway.entities import AccessDeniedError, OrgId, StoredOrganization, UserSub

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from bootstrap import bootstrap


class Fixture:
    """Synthetic signing key never leaves process memory or appears in evidence."""

    def __init__(self, endpoint: str, evidence: Path) -> None:
        self.evidence = evidence
        session = boto3.Session(aws_access_key_id="synthetic", aws_secret_access_key="synthetic",
                                region_name="ap-northeast-1")
        self.client = session.client("dynamodb", endpoint_url=endpoint)
        self.resource = session.resource("dynamodb", endpoint_url=endpoint)
        self.signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.verifier = CognitoVerifier("https://synthetic.invalid/pool", "synthetic", {"local": self.signing.public_key()})
        self.store = AdminStore(self.resource.Table("control"), self.client, "ledger")
        self.http = None
        self.requests = []
        self.contract = json.loads((Path(__file__).resolve().parents[1] / "contracts/admin.openapi.yaml").read_text())

    def token(self, subject: str) -> str:
        return jwt.encode({"sub": subject, "iss": self.verifier.issuer,
            "client_id": self.verifier.client_id, "token_use": "access", "role": "owner",
            "scope": "gateway/read gateway/write", "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp())},
            self.signing, algorithm="RS256", headers={"kid": "local"})

    def existing_user(self, subject: str) -> None:
        if subject not in {"owner", "second", "member", "admin", "team-admin", "outsider", "third"}:
            raise AccessDeniedError("user_not_found", 404)

    def request(self, method: str, path: str, expected: int = 200, subject: str = "owner", **kwargs):
        response = self.http.request(method, path, headers={"Authorization": f"Bearer {self.token(subject)}"}, **kwargs)
        body = response.json() if response.content else None
        self.requests.append({"method": method, "path": path, "subject": subject,
                              "status": response.status_code, "body": body})
        assert response.status_code == expected, (method, path, response.status_code, body)
        if body is not None:
            operation = next(value[method.lower()] for route, value in self.contract["paths"].items()
                if re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", route), urlsplit(path).path))
            definition = operation["responses"][str(expected)]
            if "$ref" in definition:
                definition = self.contract["components"]["responses"][definition["$ref"].split("/")[-1]]
            schema = definition["content"]["application/json"]["schema"]
            Draft202012Validator(self.contract | schema).validate(body)
        return body

    def initialize(self, org: str = "org", owner: str = "owner") -> None:
        self.existing_user(owner)
        bootstrap(self.store, StoredOrganization(org_id=OrgId(org), name="Synthetic Org",
                  enabled=True, owner_count=1, version=1), UserSub(owner))


@contextmanager
def fixture(evidence: Path):
    name = f"llmgw-task7-{uuid4().hex}"
    started = subprocess.run(["docker", "run", "--rm", "--detach", "--name", name,
        "--publish", "127.0.0.1::8000", "amazon/dynamodb-local:3.3.0", "-jar", "DynamoDBLocal.jar",
        "-inMemory", "-sharedDb"], capture_output=True, text=True, check=True, timeout=30)
    server = thread = listener = state = None
    try:
        port = subprocess.check_output(["docker", "port", name, "8000"], text=True).strip().rsplit(":", 1)[1]
        state = Fixture(f"http://127.0.0.1:{port}", evidence)
        deadline = time.monotonic() + 20
        while True:
            try:
                state.client.list_tables()
                break
            except EndpointConnectionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        for table in ("control", "ledger"):
            state.client.create_table(TableName=table, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}])
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        http_port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(state.store, state.verifier.verify, state.existing_user),
            log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        (evidence / "startup.json").write_text(json.dumps({"container": name, "container_id": started.stdout.strip(),
            "dynamodb_port": int(port), "http_port": http_port, "fixture": ["synthetic Cognito JWKS/directory", "DynamoDB Local"]}, indent=2))
        with httpx.Client(base_url=f"http://127.0.0.1:{http_port}", timeout=10) as http:
            state.http = http
            yield state
    finally:
        if server:
            server.should_exit = True
        if thread:
            thread.join(10)
            assert not thread.is_alive(), "uvicorn did not stop"
        if listener:
            listener.close()
        stopped = subprocess.run(["docker", "rm", "--force", name], capture_output=True, text=True, timeout=30)
        if state:
            (evidence / "http.json").write_text(json.dumps(state.requests, indent=2))
        (evidence / "cleanup.json").write_text(json.dumps({"container": name, "remove_exit": stopped.returncode,
            "http_thread_stopped": thread is None or not thread.is_alive()}, indent=2))
        assert stopped.returncode == 0
