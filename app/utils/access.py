"""
Who may touch whose coins.

A signed-in person may spend, read and cancel only their own coins. Acting on
another user's coins, creating or changing enrollments, and issuing invoices
need a USSO scope on the resource; the finance service keys carry
``manage:finance/*/*``. The check lives here, in our code, so a change in a
library's owner rules cannot quietly widen access.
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
    """Whether the request targets only the caller's own coins."""
    if user_id and user_id not in own_ids(caller):
        return False
    return not workspace_id or workspace_id in own_workspaces(caller)


def has_scope(
    caller: UserData,
    resource_path: str,
    action: str,
    filters: dict[str, str | None] | None = None,
) -> bool:
    """Whether one of the caller's scopes grants ``action`` on the resource."""
    given = {key: value for key, value in (filters or {}).items() if value}
    return authorization.check_access(
        user_scopes=caller.scopes or [],
        resource_path=resource_path,
        action=action,
        filters=given or None,
    )


def require_scope(
    caller: UserData,
    resource_path: str,
    action: str,
    filters: dict[str, str | None] | None = None,
) -> None:
    """Refuse with 403 unless a scope grants ``action`` on the resource."""
    if not has_scope(caller, resource_path, action, filters):
        raise BaseHTTPException(
            403, "forbidden", f"Not allowed to {action} {resource_path}"
        )
