"""
Who may touch whose coins.

A signed-in person may spend, read and cancel only their own coins. Acting on
another user's coins, creating or changing enrollments, and issuing invoices
need a USSO scope on the resource; the finance service keys carry
``manage:finance/*/*``. The check lives here, in our code, so a change in a
library's owner rules cannot quietly widen access.

The user and the workspace a request targets are checked separately and both
must pass. usso's ``check_access`` grants when *any one* filter matches, so a
person's ``read:finance/*/*?workspace_id=<theirs>`` scope must never be asked
about ``{user_id: someone else, workspace_id: theirs}`` in one call.
"""

from fastapi_mongo_base.core.exceptions import BaseHTTPException
from usso import UserData, authorization


def own_ids(caller: UserData) -> set[str]:
    """The ids a caller acts as: their user id (an API key: its owner's)."""
    return {value for value in (caller.uid, caller.sub) if value}


def own_workspaces(caller: UserData) -> set[str]:
    """Workspaces whose coins a caller may use: personal and current one."""
    return own_ids(caller) | ({caller.workspace_id} if caller.workspace_id else set())


def is_own(
    caller: UserData, *, user_id: str | None, workspace_id: str | None = None
) -> bool:
    """
    Whether the request targets only the caller's own coins.

    A missing ``user_id`` or ``workspace_id`` means "the caller's own" (routes
    fill them from the token), so ``is_own(caller, user_id=None)`` is True by
    design.
    """
    if user_id and user_id not in own_ids(caller):
        return False
    return not workspace_id or workspace_id in own_workspaces(caller)


def _targets(
    user_id: str | None, workspace_id: str | None
) -> list[dict[str, str] | None]:
    """One single-key filter per target given, or no filter at all."""
    targets = [
        {key: value}
        for key, value in (("user_id", user_id), ("workspace_id", workspace_id))
        if value
    ]
    return targets or [None]


def has_scope(
    caller: UserData,
    resource_path: str,
    action: str,
    *,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> bool:
    """Whether the caller's scopes grant ``action`` on every target given."""
    return all(
        authorization.check_access(
            user_scopes=caller.scopes or [],
            resource_path=resource_path,
            action=action,
            filters=target,
        )
        for target in _targets(user_id, workspace_id)
    )


def require_scope(
    caller: UserData,
    resource_path: str,
    action: str,
    *,
    user_id: str | None = None,
    workspace_id: str | None = None,
) -> None:
    """Refuse with 403 unless a scope grants ``action`` on every target."""
    if not has_scope(
        caller, resource_path, action, user_id=user_id, workspace_id=workspace_id
    ):
        raise BaseHTTPException(
            403, "forbidden", f"Not allowed to {action} {resource_path}"
        )


def require_own_or_scope(
    caller: UserData,
    resource_path: str,
    action: str,
    *,
    user_id: str | None,
    workspace_id: str | None = None,
) -> None:
    """
    Allow the caller's own user and workspace; need a scope for the others.

    Each target is judged on its own: owning the workspace does not open
    another user, and the other way round.
    """
    other_user = None if is_own(caller, user_id=user_id) else user_id
    other_workspace = (
        None
        if is_own(caller, user_id=None, workspace_id=workspace_id)
        else workspace_id
    )
    if other_user or other_workspace:
        require_scope(
            caller,
            resource_path,
            action,
            user_id=other_user,
            workspace_id=other_workspace,
        )
