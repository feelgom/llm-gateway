"""Real isolated DynamoDB Local ledger scenarios; never invokes a provider."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4
from unittest.mock import patch

import boto3
from botocore.config import Config
from botocore.exceptions import ConnectionClosedError, EndpointConnectionError

from llm_gateway.auth import Authority, issue_key
from llm_gateway.budget import BalanceChange, Budgets, bucket_key
from llm_gateway.catalog import PreparedCall
from llm_gateway.catalog_request import ChatRequest
from llm_gateway.entities import AccessDeniedError, Key, Policy, VersionStamp
from llm_gateway.events import Admission, Transition
from llm_gateway.ledger import Ledger


def run(scenario: str, evidence: Path) -> None:
    name = "task8-" + uuid4().hex[:12]
    container = subprocess.check_output([
        "docker", "run", "--rm", "-d", "--name", name,
        "-p", "127.0.0.1::8000", "amazon/dynamodb-local:3.3.0",
        "-jar", "DynamoDBLocal.jar", "-inMemory", "-sharedDb",
    ], text=True).strip()
    try:
        port = subprocess.check_output(["docker", "port", name, "8000/tcp"], text=True).strip().rsplit(":", 1)[1]
        endpoint = f"http://127.0.0.1:{port}"
        session = boto3.Session(aws_access_key_id="local", aws_secret_access_key="local", region_name="ap-northeast-1")
        client = session.client("dynamodb", endpoint_url=endpoint,
                                config=Config(max_pool_connections=120, retries={"max_attempts": 0}))
        deadline = time.monotonic() + 30
        while True:
            try:
                client.list_tables()
                break
            except (ConnectionClosedError, EndpointConnectionError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        for table in ("control", "ledger"):
            attributes = [{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "sk", "AttributeType": "S"}]
            indexes = []
            if table == "ledger":
                for index, pk, sk in (("pending-outbox", "pendingPk", "pendingSk"), ("unfinished-attempts", "unfinishedPk", "unfinishedSk")):
                    attributes.extend([{"AttributeName": pk, "AttributeType": "S"}, {"AttributeName": sk, "AttributeType": "S"}])
                    indexes.append({"IndexName": index, "KeySchema": [{"AttributeName": pk, "KeyType": "HASH"}, {"AttributeName": sk, "KeyType": "RANGE"}], "Projection": {"ProjectionType": "ALL"}})
            client.create_table(TableName=table, BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                AttributeDefinitions=attributes, **({"GlobalSecondaryIndexes": indexes} if indexes else {}))
        client.update_time_to_live(TableName="ledger", TimeToLiveSpecification={"AttributeName": "ttlEpochSeconds", "Enabled": True})
        resource = session.resource("dynamodb", endpoint_url=endpoint)
        control = resource.Table("control")
        control.put_item(Item={"pk": "ORG#org", "sk": "META", "orgId": "org", "name": "Fixture", "enabled": True, "version": 1, "ownerCount": 1})
        control.put_item(Item={"pk": "ORG#org", "sk": "TEAM#team", "orgId": "org", "teamId": "team", "name": "Fixture", "enabled": True, "version": 1})
        control.put_item(Item={"pk": "ORG#org", "sk": "MEMBER#user", "orgId": "org", "userSub": "user", "role": "owner", "enabled": True, "version": 1,
                               "teamMemberships": [{"teamId": "team", "enabled": True, "isAdmin": False, "version": 1}]})
        issued = issue_key(Key.model_validate({"keyId": "key", "orgId": "org", "teamId": "team", "ownerUserSub": "user", "name": "Fixture",
            "allowedModels": ["model"], "expiresAt": "2099-01-01T00:00:00Z", "enabled": True, "policyVersion": 1, "version": 1}))
        control.put_item(Item={"pk": f"KEY#{issued.record.digest}", "sk": "META", **issued.record.model_dump(mode="json", by_alias=True)})
        control.put_item(Item={"pk": "ORG#org", "sk": "MODEL#model", "version": 1})
        limit = 100 if scenario == "budget-last-balance-race" else 1000
        for scope, subject in (("organization", "org"), ("team", "team"), ("key", "key")):
            control.put_item(Item={"pk": "ORG#org", "sk": f"POLICY#{scope}#{subject}", "orgId": "org", "scope": scope,
                "subjectId": subject, "monthlyBudgetMicrodollars": limit, "rpm": 1000, "version": 1})
        now = datetime(2026, 10, 31, 23, 59, 59, tzinfo=UTC)
        authority = Authority(control)
        context = authority.virtual_key(issued.secret.get_secret_value(), now)
        prepared = PreparedCall(ChatRequest(model="model", messages=[{"role": "user", "content": "fixture"}]),
                                "openai/fixture", 100, VersionStamp("ORG#org", "MODEL#model", 1), 1, None, 1)
        ledger = Ledger(client, authority, "ledger")
        budgets = Budgets(client, "ledger")
        denial_statuses = {}

        def admit(number: int, idem: str | None = None) -> str:
            try:
                return ledger.reserve(context, prepared, Admission(attempt_id=f"attempt{number}", request_id=f"request{number}", body_hash="a" * 64, idempotency_key=idem), now).attempt_id
            except AccessDeniedError as error:
                denial_statuses[str(number)] = error.status
                return error.code

        result = {"provider_calls": 0, "fixture": "synthetic server PreparedCall and authority", "container": container,
                  "denial_statuses": denial_statuses}

        def stale_admission(number: int, *, complete_reasons: bool = True) -> None:
            before = client.scan(TableName="ledger", ConsistentRead=True)["Items"]
            cancellation_reasons = []
            transaction = client.transact_write_items

            def observed_transaction(*, TransactItems):
                try:
                    return transaction(TransactItems=TransactItems)
                except client.exceptions.TransactionCanceledException as error:
                    cancellation_reasons.append(error.response.get("CancellationReasons"))
                    if not complete_reasons:
                        error.response["CancellationReasons"] = error.response["CancellationReasons"][:-1]
                    raise

            with patch.object(client, "transact_write_items", side_effect=observed_transaction):
                code = admit(number)
            after = client.scan(TableName="ledger", ConsistentRead=True)["Items"]
            assert before == after
            result.setdefault("stale_denials", []).append({
                "attempt": number, "code": code, "transactions": len(cancellation_reasons),
                "cancellationReasons": cancellation_reasons, "ledgerUnchanged": True,
                "completeReasons": complete_reasons})
            (evidence / "stale-denials.json").write_text(json.dumps(result["stale_denials"], indent=2))
            assert code == ("admission_state_changed" if complete_reasons else "admission_conflict")
            assert len(cancellation_reasons) == (1 if complete_reasons else 8)
            assert denial_statuses[str(number)] == 409

        if scenario == "budget-last-balance-race":
            barrier = Barrier(100)

            def race(number: int) -> str:
                barrier.wait(timeout=30)
                return admit(number)

            with ThreadPoolExecutor(max_workers=100) as pool:
                outcomes = list(pool.map(race, range(100)))
            winners = [value for value in outcomes if value.startswith("attempt")]
            assert len(winners) == 1, outcomes
            result["winners"] = winners
            result["rejections"] = len(outcomes) - len(winners)
            result["overspend"] = 0
        else:
            assert admit(1, "same") == "attempt1"
            assert admit(2, "same") != "attempt2"
            ledger.transition("attempt1", Transition(status="dispatched"), now)
            settled = ledger.transition("attempt1", Transition(status="settled", known_cost=30), now + timedelta(seconds=2))
            repeated = ledger.transition("attempt1", Transition(status="settled", known_cost=30), now + timedelta(seconds=3))
            assert settled == repeated
            for scope, subject in (("organization", "org"), ("team", "team"), ("key", "key")):
                bucket = budgets.read("ORG#org", bucket_key(scope, subject, "2026-10"), 0)
                assert (bucket.used, bucket.reserved, bucket.available) == (30, 0, 970)
                assert budgets.read("ORG#org", bucket_key(scope, subject, "2026-11"), 0).revision == 0
            assert admit(3) == "attempt3"
            ledger.transition("attempt3", Transition(status="dispatched"), now)
            ledger.transition("attempt3", Transition(status="unknown"), now + timedelta(seconds=960))
            raw_unknown = client.get_item(TableName="ledger", Key={"pk": {"S": "ATTEMPT#attempt3"}, "sk": {"S": "META"}}, ConsistentRead=True)["Item"]
            assert "ttlEpochSeconds" not in raw_unknown
            assert budgets.read("ORG#org", bucket_key("organization", "org", "2026-10"), 0).reserved == 100
            try:
                ledger.transition("attempt3", Transition(status="settled", known_cost=5), now)
            except AccessDeniedError:
                pass
            else:
                raise AssertionError("owner required")
            ledger.transition("attempt3", Transition(status="settled", known_cost=5,
                              reason="fixture reconciliation", evidence_reference="fixture-evidence"), now + timedelta(seconds=961), owner=context)
            assert admit(4) == "attempt4"
            ledger.transition("attempt4", Transition(status="released"), now)
            result["duplicate_settlement_revision"] = repeated.revision
            result["original_month_used"] = 35
            result["unknown_reserved_before_resolution"] = 100
            policy = authority.read(("ORG#org", "POLICY#organization#org"), Policy)
            reduced = Policy.model_validate(policy.model_dump() | {"version": 2, "monthly_budget_microdollars": 20})
            client.transact_write_items(TransactItems=budgets.policy_update("control", reduced, now))
            lowered = budgets.read("ORG#org", bucket_key("organization", "org", "2026-10"), 0)
            assert (lowered.used, lowered.reserved, lowered.available) == (35, 0, -15)
            assert admit(5) == "budget_exceeded"
            assert denial_statuses["5"] == 429
            increased = Policy.model_validate(reduced.model_dump() | {"version": 3, "monthly_budget_microdollars": 1000, "rpm": 1})
            client.transact_write_items(TransactItems=budgets.policy_update("control", increased, now))
            assert admit(6) == "rate_limit_exceeded"
            assert denial_statuses["6"] == 429
            now += timedelta(seconds=2)
            assert admit(7) == "attempt7"
            ledger.transition("attempt7", Transition(status="released"), now)
            control.update_item(Key={"pk": "ORG#org", "sk": "MODEL#model"}, UpdateExpression="SET #v = :v", ExpressionAttributeNames={"#v": "version"}, ExpressionAttributeValues={":v": 2})
            now += timedelta(seconds=60)
            stale_admission(8)
            prepared = replace(prepared, model_stamp=VersionStamp("ORG#org", "MODEL#model", 2))
            control.update_item(Key={"pk": "ORG#org", "sk": "MEMBER#user"}, UpdateExpression="SET #v = :v, enabled = :disabled", ExpressionAttributeNames={"#v": "version"}, ExpressionAttributeValues={":v": 2, ":disabled": False})
            stale_admission(9)
            control.update_item(Key={"pk": "ORG#org", "sk": "MEMBER#user"}, UpdateExpression="SET #v = :v, enabled = :enabled", ExpressionAttributeNames={"#v": "version"}, ExpressionAttributeValues={":v": 3, ":enabled": True})
            context = authority.virtual_key(issued.secret.get_secret_value(), now)
            now += timedelta(days=91)
            assert admit(10, "same") == "attempt10"
            assert admit(11, "same") == "duplicate_idempotency_key"
            assert denial_statuses["11"] == 409
            now += timedelta(seconds=60)
            original_transaction = client.transact_write_items

            def policy_race(*, TransactItems):
                control.update_item(Key={"pk": "ORG#org", "sk": "POLICY#organization#org"}, UpdateExpression="SET #v = :v", ExpressionAttributeNames={"#v": "version"}, ExpressionAttributeValues={":v": 4})
                return original_transaction(TransactItems=TransactItems)

            with patch.object(client, "transact_write_items", side_effect=policy_race):
                stale_admission(12)
            assert "Item" not in client.get_item(TableName="ledger", Key={"pk": {"S": "ATTEMPT#attempt12"}, "sk": {"S": "META"}}, ConsistentRead=True)
            result["guards"] = {"limit_reduction_available": -15, "rpm_same_window": "denied", "rpm_next_window": "admitted", "stale_model": "denied", "stale_member": "denied", "ttl_delayed_idempotency_reuse": "admitted_after_90_days"}
            result["guards"]["policy_write_before_reserve_transaction"] = "denied_no_attempt"

            def contended_admission(number: int, failures: int, *, omit_reasons: bool = False) -> None:
                original = client.transact_write_items
                observed = []

                def race_balance(*, TransactItems):
                    observed.append([])
                    if len(observed) <= failures:
                        change = budgets.change("ORG#org", bucket_key("organization", "org", now.strftime("%Y-%m")), BalanceChange(0, 0))
                        client.put_item(TableName="ledger", Item=change["Put"]["Item"])
                    try:
                        return original(TransactItems=TransactItems)
                    except client.exceptions.TransactionCanceledException as error:
                        observed[-1] = error.response["CancellationReasons"]
                        if omit_reasons:
                            del error.response["CancellationReasons"]
                        raise

                with patch.object(client, "transact_write_items", side_effect=race_balance):
                    code = admit(number)
                assert len(observed) == min(failures + 1, 8)
                assert code == (f"attempt{number}" if failures < 8 else "admission_conflict")
                result.setdefault("contention", []).append({"attempt": number, "code": code,
                    "transactions": len(observed), "cancellationReasons": observed,
                    "omittedReasons": omit_reasons})

            contended_admission(13, 1)
            ledger.transition("attempt13", Transition(status="released"), now)
            now += timedelta(seconds=60)
            contended_admission(14, 8)
            contended_admission(15, 8, omit_reasons=True)
            prepared = replace(prepared, model_stamp=VersionStamp("ORG#org", "MODEL#model", 1))
            stale_admission(16, complete_reasons=False)
        rows = client.scan(TableName="ledger", ConsistentRead=True)["Items"]
        buckets = [row for row in rows if row["sk"].get("S", "").startswith("BUDGET#")]
        if scenario == "budget-last-balance-race":
            assert {row["sk"]["S"].split("#")[1] for row in buckets} == {"organization", "team", "key", "account"}
            assert all(row["reserved"]["N"] == "100" for row in buckets)
            assert all(row.get("available", {}).get("N") == (None if row["sk"]["S"].startswith("BUDGET#account#") else "0") for row in buckets)
        pending = [row for row in rows if row["pk"].get("S", "").startswith("OUTBOX#")]
        assert all("ttlEpochSeconds" not in row for row in pending)
        indexed = client.query(TableName="ledger", IndexName="pending-outbox", KeyConditionExpression="pendingPk = :pk", ExpressionAttributeValues={":pk": {"S": "PENDING"}})["Items"]
        assert len(indexed) == len(pending)
        result["balances"] = buckets
        result["pending_count"] = len(pending)
        result["attempt_count"] = sum(row["pk"].get("S", "").startswith("ATTEMPT#") for row in rows)
        filename = "race.json" if scenario == "budget-last-balance-race" else "settlement.json"
        (evidence / filename).write_text(json.dumps(result, indent=2))
        (evidence / "independent-ledger-scan.json").write_text(json.dumps(rows, indent=2))
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=True, capture_output=True)
        present = subprocess.check_output(["docker", "ps", "-a", "--filter", f"name={name}", "--format", "{{.ID}}"], text=True).strip()
        (evidence / "cleanup.json").write_text(json.dumps({"container": container, "remaining": present, "removed": not present}, indent=2))
        assert not present
