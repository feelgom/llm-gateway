"""Executable task7 HTTP lifecycle and revocation assertions."""

import json
from pathlib import Path

from admin_fixture import fixture
from bootstrap import SetupError


def run(scenario: str, evidence: Path) -> None:
    with fixture(evidence) as state:
        state.initialize()
        try:
            state.initialize(owner="second")
        except SetupError as error:
            assert str(error) == "owner_conflict"
        else:
            raise AssertionError("another owner must not replay bootstrap")
        owner = state.store.table.get_item(Key={"pk": "ORG#org", "sk": "MEMBER#owner"}, ConsistentRead=True)["Item"]
        second = state.store.table.get_item(Key={"pk": "ORG#org", "sk": "MEMBER#second"}, ConsistentRead=True)
        assert owner["role"] == "owner" and "Item" not in second
        policy = state.store.table.get_item(Key={"pk": "ORG#org", "sk": "POLICY#organization#org"}, ConsistentRead=True)["Item"]
        assert policy["monthlyBudgetMicrodollars"] == 0
        team = state.request("POST", "/admin/organizations/org/teams", 201, json={"name": "Synthetic Team"})
        member = state.request("POST", "/admin/organizations/org/members", 201, json={"userSub": "member", "role": "member",
            "teamMemberships": [{"teamId": team["teamId"], "isAdmin": False}]})
        if scenario == "organization-lifecycle":
            lifecycle(state, team, member)
            (evidence / "lifecycle.json").write_text(json.dumps({"status": "passed", "bootstrap_replay_preserves_owner": True,
                "initial_budget": 0, "http_assertions": len(state.requests)}, indent=2))
        else:
            from admin_race import revocation
            revocation(state, team, member)
            (evidence / "revocation.json").write_text(json.dumps({"status": "passed", "http_assertions": len(state.requests)}, indent=2))


def lifecycle(state, team, member):
    root = "/admin/organizations/org"
    me = state.request("GET", "/admin/me", subject="member")
    assert me["memberships"][0]["userSub"] == "member"
    listed = state.request("GET", root + "/teams", subject="member")
    assert [t["teamId"] for t in listed["items"]] == [team["teamId"]]
    state.request("GET", root + "/members", 403, subject="member")
    state.request("POST", "/admin/organizations", 403, subject="member", json={"name": "Forbidden"})
    state.request("POST", root + "/members", 404, json={"userSub": "missing", "role": "member", "teamMemberships": []})
    state.request("POST", root + "/teams", 400, json={"name": ""})
    state.request("POST", root + "/teams", 400, json={"name": "Valid", "role": "owner"})
    state.request("POST", root + "/teams", 400, content="{invalid")
    state.request("PATCH", root + "/members/member", 409, json={"expectedVersion": 99, "enabled": False})
    state.request("PATCH", root + "/members/member", 400, json={"expectedVersion": 1, "teamMemberships": None})
    state.request("POST", root + "/members", 403, subject="member", json={"userSub": "missing", "role": "member", "teamMemberships": []})
    assert state.http.get("/admin/me").status_code == 401
    another = state.request("POST", "/admin/organizations", 201, json={"name": "Second Organization"})
    state.request("GET", "/admin/organizations/" + another["orgId"], 403, subject="member")
    page = state.request("GET", "/admin/organizations?limit=1")
    assert len(page["items"]) == 1 and page["nextCursor"]
    following = state.request("GET", "/admin/organizations", params={"limit": 1, "cursor": page["nextCursor"]})
    assert following["items"][0]["orgId"] != page["items"][0]["orgId"]
    state.request("GET", root + "/teams", 400, params={"cursor": page["nextCursor"]})
    changed = state.request("PATCH", root + "/teams/" + team["teamId"], json={"expectedVersion": 1, "name": "Renamed"})
    assert changed["version"] == 2
    state.request("DELETE", root + "/members/member?expectedVersion=1", 204)
    state.request("GET", root, 403, subject="member")
    state.request("DELETE", root + "/teams/" + team["teamId"] + "?expectedVersion=2", 204)
    state.request("DELETE", root + "?expectedVersion=1", 204)
    state.request("GET", root, 403)
    events = state.client.scan(TableName="ledger")["Items"]
    assert len(events) == 8
    assert all(row["kind"]["S"] == "audit" and "ttlEpochSeconds" not in row for row in events)
    (state.evidence / "database.json").write_text(json.dumps({"audit_count": len(events),
        "audit_actions": sorted(json.loads(row["payload"]["S"])["action"] for row in events), "disabled_ids_preserved": True}, indent=2))
