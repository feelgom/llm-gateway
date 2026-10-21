import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from llm_gateway.auth import require_permission
from llm_gateway.entities import (
    AccessDeniedError,
    Action,
    Membership,
    Policy,
    ResourceScope,
    Role,
    guard_last_owner,
)


def membership(role: str = "owner", *, enabled: bool = True) -> Membership:
    return Membership.model_validate(
        {
            "orgId": "org",
            "userSub": "user",
            "role": role,
            "enabled": enabled,
            "teamMemberships": [],
            "version": 1,
        }
    )


def test_membership_when_contract_fixture_is_valid() -> None:
    # Given
    cases = json.loads(
        (Path(__file__).parents[3] / "contracts/fixtures/cases.json").read_text()
    )
    payload = next(
        c["payload"] for c in cases if c["id"] == "membership-current-version"
    )
    # When
    result = Membership.model_validate(payload)
    # Then
    assert result.role == Role.MEMBER
    assert result.team_memberships[0].team_id == "team_synthetic"


@pytest.mark.parametrize(("role", "enabled"), [("member", True), ("owner", False)])
def test_last_owner_when_demoted_or_disabled(role: str, *, enabled: bool) -> None:
    # Given
    current, proposed = membership(), membership(role, enabled=enabled)
    # When / Then
    with pytest.raises(AccessDeniedError, match="last_owner") as error:
        guard_last_owner(current, proposed, 1)
    assert error.value.status == 409


def test_last_owner_when_deleted() -> None:
    # Given / When / Then
    with pytest.raises(AccessDeniedError, match="last_owner"):
        guard_last_owner(membership(), None, 1)


def test_owner_change_when_another_owner_exists() -> None:
    # Given / When / Then
    guard_last_owner(membership(), membership("member"), 2)


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 0},
        {"role": "superadmin"},
        {"orgId": "other#META"},
        {"enabled": "false"},
    ],
)
def test_membership_when_malformed(changes: dict) -> None:
    # Given
    data = membership().model_dump(by_alias=True, mode="json") | changes
    # When / Then
    with pytest.raises(ValidationError):
        Membership.model_validate(data)


def test_membership_when_team_is_duplicated() -> None:
    # Given
    team = {"teamId": "team", "isAdmin": True, "enabled": True, "version": 1}
    data = membership().model_dump(by_alias=True, mode="json") | {
        "teamMemberships": [team, team]
    }
    # When / Then
    with pytest.raises(ValidationError):
        Membership.model_validate(data)


def test_policy_when_org_budget_is_unlimited() -> None:
    # Given
    payload = {
        "orgId": "org",
        "scope": "organization",
        "subjectId": "org",
        "monthlyBudgetMicrodollars": None,
        "rpm": None,
        "version": 1,
    }
    # When / Then
    with pytest.raises(ValidationError):
        Policy.model_validate(payload)


@pytest.mark.parametrize(
    "scope",
    [
        {"org_id": "other", "team_id": "team"},
        {"org_id": "org", "team_id": "other"},
        {"org_id": "org"},
    ],
)
def test_cross_org_and_team_admin_isolation(scope: dict) -> None:
    # Given
    data = membership("member").model_dump(by_alias=True, mode="json")
    data["teamMemberships"] = [
        {"teamId": "team", "isAdmin": True, "enabled": True, "version": 1}
    ]
    # When / Then
    with pytest.raises(AccessDeniedError):
        require_permission(
            Membership.model_validate(data),
            Action.MEMBERS,
            ResourceScope.model_validate(scope),
        )
