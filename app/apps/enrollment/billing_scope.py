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
