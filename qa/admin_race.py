"""Observable revocation fences and atomic mutation failures on DynamoDB Local."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

from botocore.exceptions import ClientError

from llm_gateway.admin_members import Members
from llm_gateway.admin_models import MemberPatch
from llm_gateway.admin_organizations import audit_event
from llm_gateway.admin_store import Mutation, Write
from llm_gateway.auth import Authority, Identity, issue_key
from llm_gateway.entities import (
    AccessDeniedError, Key, Membership, OrgId, ResourceScope, Team, UserSub, VersionStamp,
)


def revocation(state, team, member):
    root = "/admin/organizations/org"
    other = state.request("POST", root + "/teams", 201, json={"name": "Other"})
    state.request("POST", root + "/members", 201, json={"userSub": "team-admin", "role": "member",
        "teamMemberships": [{"teamId": team["teamId"], "isAdmin": True}]})
    state.request("PATCH", root + "/teams/" + other["teamId"], 403, subject="team-admin",
                  json={"expectedVersion": 1, "name": "Forbidden"})
    state.request("PATCH", root + "/members/member", 403, subject="team-admin",
                  json={"expectedVersion": 1, "role": "admin"})
    state.request("PATCH", root + "/teams/" + team["teamId"], subject="team-admin",
                  json={"expectedVersion": 1, "name": "Team scoped edit"})
    state.request("POST", root + "/members", 201, json={"userSub": "third", "role": "member",
        "teamMemberships": [{"teamId": team["teamId"], "isAdmin": False}, {"teamId": other["teamId"], "isAdmin": False}]})
    visible = next(m for m in state.request("GET", root + "/members", subject="team-admin")["items"]
                   if m["userSub"] == "third")
    assert [t["teamId"] for t in visible["teamMemberships"]] == [team["teamId"]]
    restricted = state.request("PATCH", root + "/members/third", subject="team-admin", json={"expectedVersion": visible["version"],
        "teamMemberships": [{"teamId": t["teamId"], "isAdmin": True, "enabled": t["enabled"], "expectedVersion": t["version"]}
                            for t in visible["teamMemberships"]]})
    assert [t["teamId"] for t in restricted["teamMemberships"]] == [team["teamId"]]
    preserved = state.store.authority.read(("ORG#org", "MEMBER#third"), Membership)
    assert len(preserved.team_memberships) == 2
    hidden = next(t for t in preserved.team_memberships if t.team_id == other["teamId"])
    assert hidden.version == 1 and hidden.enabled and not hidden.is_admin
    state.request("PATCH", root + "/teams/" + other["teamId"], json={"expectedVersion": 1, "enabled": False})
    state.request("PATCH", root + "/members/third", subject="team-admin", json={"expectedVersion": 2,
        "teamMemberships": [{"teamId": team["teamId"], "isAdmin": False, "enabled": True, "expectedVersion": 2}]})
    assert next(t for t in state.store.authority.read(("ORG#org", "MEMBER#third"), Membership).team_memberships
                if t.team_id == other["teamId"]) == hidden
    for forbidden in (
        {"role": "admin"}, {"enabled": False},
        {"teamMemberships": [{"teamId": other["teamId"], "isAdmin": True, "enabled": True, "expectedVersion": 1}]},
    ):
        state.request("PATCH", root + "/members/third", 403, subject="team-admin",
                      json={"expectedVersion": 3, **forbidden})
    state.request("PATCH", root + "/members/third", 409, subject="team-admin", json={"expectedVersion": 2,
        "teamMemberships": []})
    state.request("PATCH", root + "/members/third", 409, subject="team-admin", json={"expectedVersion": 3,
        "teamMemberships": [{"teamId": team["teamId"], "isAdmin": True, "enabled": True, "expectedVersion": 2}]})
    removed = state.request("PATCH", root + "/members/third", subject="team-admin",
                            json={"expectedVersion": 3, "teamMemberships": []})
    assert removed["teamMemberships"] == []
    assert state.store.authority.read(("ORG#org", "MEMBER#third"), Membership).team_memberships == (hidden,)
    other = state.request("POST", root + "/teams", 201, json={"name": "Other active"})
    replaced = state.request("PATCH", root + "/members/third", json={"expectedVersion": 4, "teamMemberships": []})
    assert replaced["teamMemberships"] == []
    state.request("POST", root + "/members", 201, json={"userSub": "admin", "role": "admin", "teamMemberships": []})
    state.request("PATCH", root + "/members/third", subject="admin", json={"expectedVersion": 5,
        "teamMemberships": [{"teamId": other["teamId"], "isAdmin": False, "enabled": False, "expectedVersion": 1}]})
    state.request("PATCH", root + "/members/third", subject="team-admin", json={"expectedVersion": 6,
        "teamMemberships": [{"teamId": team["teamId"], "isAdmin": False, "enabled": True, "expectedVersion": 1}]})
    disabled_hidden = next(t for t in state.store.authority.read(("ORG#org", "MEMBER#third"), Membership).team_memberships
                           if t.team_id == other["teamId"])
    assert not disabled_hidden.enabled and not disabled_hidden.is_admin and disabled_hidden.version == 1
    stale_actor = state.store.authority.current(Identity(UserSub("team-admin")), ResourceScope(org_id=OrgId("org")))
    state.request("PATCH", root + "/members/team-admin", json={"expectedVersion": 1, "teamMemberships": []})
    before_revoked = state.store.authority.read(("ORG#org", "MEMBER#third"), Membership)
    try:
        Members(state.store, state.existing_user).update(stale_actor, UserSub("third"), MemberPatch.model_validate({
            "expectedVersion": 7, "teamMemberships": [{"teamId": team["teamId"], "isAdmin": True,
            "enabled": True, "expectedVersion": 1}]}))
    except AccessDeniedError as error:
        assert error.status == 409
    else:
        raise AssertionError("revoked team admin committed using stale authority")
    assert state.store.authority.read(("ORG#org", "MEMBER#third"), Membership) == before_revoked
    replaced = state.request("PATCH", root + "/members/third", subject="admin",
                             json={"expectedVersion": 7, "teamMemberships": []})
    assert replaced["teamMemberships"] == []
    (state.evidence / "membership-scope.json").write_text(json.dumps({
        "get_visible_patch_status": 200, "hidden_tuple_preserved": hidden.model_dump(mode="json"),
        "disabled_hidden_team_preserved": True, "out_of_scope_role_enable_rejected": True,
        "stale_membership_and_team_versions_rejected": True, "visible_removal_preserves_hidden": True,
        "owner_and_admin_full_replacement": True, "revoked_actor_transaction_rejected": True,
        "hidden_response_leak": False}, indent=2))
    issued = issue_key(Key.model_validate({"keyId": "local-key", "orgId": "org", "teamId": team["teamId"],
        "ownerUserSub": "member", "name": "Synthetic", "allowedModels": ["synthetic"],
        "expiresAt": "2099-01-01T00:00:00Z", "enabled": True, "policyVersion": 1, "version": 1}))
    state.store.table.put_item(Item={"pk": f"KEY#{issued.record.digest}", "sk": "META",
                                     **issued.record.model_dump(mode="json", by_alias=True)})
    authority = Authority(state.store.table)
    context = authority.virtual_key(issued.secret.get_secret_value(), datetime.now(UTC))
    old_token = state.token("member")
    moved = state.request("PATCH", root + "/members/member", json={"expectedVersion": 1,
        "teamMemberships": [{"teamId": other["teamId"], "isAdmin": False, "enabled": True, "expectedVersion": 1}]})
    assert moved["version"] == 2
    rejected = False
    try:
        authority.virtual_key(issued.secret.get_secret_value(), datetime.now(UTC))
    except AccessDeniedError:
        rejected = True
    assert rejected
    stale_rejected = False
    try:
        state.client.transact_write_items(TransactItems=[
            *({"ConditionCheck": version.condition("control")} for version in context.versions),
            {"Put": {"TableName": "ledger", "Item": {"pk": {"S": "APPROVAL#stale"}, "sk": {"S": "META"}}}},
        ])
    except ClientError as error:
        assert error.response["Error"]["Code"] == "TransactionCanceledException"
        stale_rejected = True
    assert stale_rejected
    assert "Item" not in state.client.get_item(TableName="ledger", Key={"pk": {"S": "APPROVAL#stale"}, "sk": {"S": "META"}}, ConsistentRead=True)
    state.request("DELETE", root + "/members/member?expectedVersion=2", 204)
    stale_http = state.http.get(root, headers={"Authorization": f"Bearer {old_token}"})
    assert stale_http.status_code == 403
    state.requests.append({"method": "GET", "path": root, "subject": "member-old-jwt", "status": 403, "body": stale_http.json()})
    state.request("DELETE", root + "/members/owner?expectedVersion=1", 409)
    state.request("POST", root + "/members", 201, json={"userSub": "second", "role": "owner", "teamMemberships": []})
    barrier = Barrier(2)

    def demote(subject):
        barrier.wait(timeout=5)
        response = state.http.patch(root + "/members/" + subject,
            headers={"Authorization": f"Bearer {state.token(subject)}"}, json={"expectedVersion": 1, "role": "member"})
        return response.status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = list(executor.map(demote, ("owner", "second")))
    assert sorted(statuses) == [200, 409], statuses
    remaining = state.store.table.query(KeyConditionExpression="pk = :pk AND begins_with(sk, :sk)",
        ExpressionAttributeValues={":pk": "ORG#org", ":sk": "MEMBER#"}, ConsistentRead=True)["Items"]
    owners = [row for row in remaining if row["enabled"] and row["role"] == "owner"]
    assert len(owners) == 1
    org = state.store.table.get_item(Key={"pk": "ORG#org", "sk": "META"}, ConsistentRead=True)["Item"]
    assert org["ownerCount"] == 1
    atomicity(state, owners[0]["userSub"], other)
    (state.evidence / "race-database.json").write_text(json.dumps({"stale_approval_rejected": stale_rejected,
        "same_key_after_team_move": "denied", "old_jwt_status": stale_http.status_code,
        "concurrent_owner_statuses": sorted(statuses), "remaining_owner_count": len(owners),
        "audit_collision_rolls_back_mutation": True}, indent=2))


def atomicity(state, owner, team):
    context = state.store.authority.current(Identity(UserSub(owner)), ResourceScope(org_id=OrgId("org")))
    stored = Team.model_validate(team)
    proposed = stored.model_copy(update={"name": "Must rollback", "version": stored.version + 1})
    event = audit_event(UserSub(owner), proposed, "team_updated")
    state.client.put_item(TableName="ledger", Item={"pk": {"S": f"OUTBOX#{event.event_id}"}, "sk": {"S": "META"}})
    rejected = False
    try:
        state.store.commit(Mutation((Write(VersionStamp("ORG#org", f"TEAM#{stored.team_id}", stored.version), proposed),),
                                    context.versions, event))
    except AccessDeniedError as error:
        assert error.status == 409
        rejected = True
    assert rejected
    current = state.store.authority.read(("ORG#org", f"TEAM#{stored.team_id}"), Team)
    assert current == stored
