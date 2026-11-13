"""Postpaid/prepaid billing scope helpers."""

from __future__ import annotations


def resolve_billing_scope(
    *,
    authenticated_user_id: str,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Map JWT/query context to enrollment lookup keys.

    USSO often sets ``workspace_id`` to the user's own uid for personal
    context. Those enrollments are stored on ``user_id`` without
    ``workspace_id`` (e.g. gift codes), so treat that as personal scope.

    Service API keys (toolkit / mirza-bot) query on behalf of an end user
    and have a different uid from the JWT subject. Their personal workspace
    is ``workspace_id == requested user_id``, not only the JWT subject, so
    treat that as personal scope too.
    """
    scoped_workspace = workspace_id
    if scoped_workspace and str(scoped_workspace) == str(authenticated_user_id):
        scoped_workspace = None
    elif scoped_workspace and user_id and str(scoped_workspace) == str(user_id):
        scoped_workspace = None

    if scoped_workspace:
        return None, scoped_workspace
    return user_id or authenticated_user_id, None


def scope_workspace(workspace_id: str | None, user_id: str | None) -> str | None:
    """
    The team workspace a charge belongs to, or None when it is personal.

    One rule for issuing, settlement, purchase side effects, lock keys, the
    debt summary, the overdue list, the credit-limit history and the prepaid
    balance. Personal = no workspace, an empty one, or the user's own id.
    Team = any other workspace. A charge is booked to the workspace in which
    it happened.
    """
    if not workspace_id or workspace_id == user_id:
        return None
    return workspace_id


def scope_query(
    user_id: str | None = None, workspace_id: str | None = None
) -> dict[str, object]:
    """
    Mongo filter for the rows of one personal or team scope.

    Team: the workspace's rows, without the rows its owner keeps in their own
    workspace (same id) - those are the owner's personal rows. Personal: the
    user's rows with no workspace, an empty one, or their own id - never their
    team rows. Neither user nor workspace: no restriction.
    """
    team = scope_workspace(workspace_id, user_id)
    if team:
        return {"workspace_id": team, "user_id": {"$ne": team}}
    if user_id:
        return {"user_id": user_id, "workspace_id": {"$in": [None, "", user_id]}}
    return {}


def lock_keys(
    tenant_id: str, user_id: str | None, workspace_id: str | None
) -> set[str]:
    """Usage-lock keys of one scope (a team scope also locks its workspace)."""
    keys = {f"{tenant_id}:user:{user_id}"} if user_id else set()
    team = scope_workspace(workspace_id, user_id)
    if team:
        keys.add(f"{tenant_id}:workspace:{team}")
    return keys
