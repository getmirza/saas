"""Billing scope resolution for personal vs workspace enrollments."""

from apps.enrollment.billing_scope import resolve_billing_scope


def test_personal_pseudo_workspace_maps_to_user_id() -> None:
    user_id = "0197f464-46e0-7392-a54f-b08f07be6926"
    scoped_user, scoped_ws = resolve_billing_scope(
        authenticated_user_id=user_id,
        workspace_id=user_id,
    )
    assert scoped_user == user_id
    assert scoped_ws is None


def test_team_workspace_maps_to_workspace_only() -> None:
    user_id = "0197f464-46e0-7392-a54f-b08f07be6926"
    team_id = "00000000-0000-0000-0000-000000000099"
    scoped_user, scoped_ws = resolve_billing_scope(
        authenticated_user_id=user_id,
        workspace_id=team_id,
    )
    assert scoped_user is None
    assert scoped_ws == team_id


def test_service_key_personal_workspace_maps_to_requested_user() -> None:
    scoped_user, scoped_ws = resolve_billing_scope(
        authenticated_user_id="service-api-key-user",
        user_id="end-user",
        workspace_id="end-user",
    )
    assert scoped_user == "end-user"
    assert scoped_ws is None


def test_service_key_team_workspace_stays_workspace_only() -> None:
    scoped_user, scoped_ws = resolve_billing_scope(
        authenticated_user_id="service-api-key-user",
        user_id="end-user",
        workspace_id="team-ws",
    )
    assert scoped_user is None
    assert scoped_ws == "team-ws"
