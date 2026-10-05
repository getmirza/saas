"""Who sent a usage: a person, an API key or an agent."""

from __future__ import annotations

from usso import UserData

USER = "user"
API_KEY = "api_key"
AGENT = "agent"


def _claim(user: UserData, name: str) -> object | None:
    """Read a claim at the top level or inside the nested ``claims`` object."""
    claims = user.claims or {}
    value = claims.get(name)
    nested = claims.get("claims")
    if value is None and isinstance(nested, dict):
        value = nested.get(name)
    return value


def usage_actor(user: UserData) -> tuple[str, str]:
    """
    Return ``(kind, id)`` of the caller that is sending the usage.

    For an API key ``id`` is the key's own id and for an agent the agent's id,
    not the user they act for, so a usage can be traced back to the credential.
    """
    methods = user.amr or []
    sub_type = _claim(user, "sub_type")
    if sub_type == API_KEY or API_KEY in methods:
        kind = API_KEY
    elif sub_type == AGENT or "agent_jwt" in methods:
        kind = AGENT
    else:
        kind = USER
    return kind, user.sub or user.uid
