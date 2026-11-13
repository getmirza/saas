"""One personal/team rule: a charge belongs to the workspace it happened in.

Personal = no workspace, an empty one, or the user's own id. Team = any other
workspace. The owner's personal debt and credit never mix with the team's.
"""

from __future__ import annotations

import pytest

from apps.enrollment.billing_scope import lock_keys, scope_query, scope_workspace


@pytest.mark.parametrize(
    ("workspace_id", "user_id", "expected"),
    [
        (None, "u", None),
        ("", "u", None),
        ("u", "u", None),  # the user's own workspace is personal
        ("team", "u", "team"),
        ("team", None, "team"),  # asking by workspace alone
        ("u", None, "u"),  # no user to compare with: the workspace stands
    ],
)
def test_scope_workspace(
    workspace_id: str | None, user_id: str | None, expected: str | None
) -> None:
    assert scope_workspace(workspace_id, user_id) == expected


def test_personal_query_takes_only_personal_rows_of_that_user() -> None:
    assert scope_query("u", None) == {
        "user_id": "u",
        "workspace_id": {"$in": [None, "", "u"]},
    }
    assert scope_query("u", "u") == scope_query("u", None)  # own workspace
    assert scope_query("u", "") == scope_query("u", None)


def test_team_query_excludes_the_owners_own_workspace_rows() -> None:
    # Workspace "w" is also the user id "w": its owner's rows are personal.
    assert scope_query(None, "w") == {"workspace_id": "w", "user_id": {"$ne": "w"}}
    assert scope_query("member", "w") == scope_query(None, "w")


def test_no_user_and_no_workspace_is_unscoped() -> None:
    assert scope_query(None, None) == {}


def test_lock_keys_follow_the_same_rule() -> None:
    assert lock_keys("t", "u", None) == {"t:user:u"}
    assert lock_keys("t", "u", "u") == {"t:user:u"}  # own workspace: personal
    assert lock_keys("t", "m", "w") == {"t:user:m", "t:workspace:w"}
    assert lock_keys("t", None, "w") == {"t:workspace:w"}
