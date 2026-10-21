"""Fresh worker process with only DSQL IAM login replaced by local PostgreSQL auth."""

import json
import os
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager

import psycopg
from llm_gateway import worker


@contextmanager
def local_connection(
    endpoint: str, user: str, token: Callable[[], str]
) -> Generator[psycopg.Connection]:
    assert endpoint == "synthetic.dsql.local" and user == "gateway_worker"
    with psycopg.connect(
        os.environ["LOCAL_DATABASE_URL"], autocommit=True
    ) as connection:
        connection.execute("SET ROLE gateway_worker")
        yield connection


if __name__ == "__main__":
    worker.iam_connection = local_connection
    result = worker.handler(json.load(sys.stdin), None)
    print(json.dumps({"pid": os.getpid(), "result": result}))
    raise SystemExit(1 if result["batchItemFailures"] else 0)
