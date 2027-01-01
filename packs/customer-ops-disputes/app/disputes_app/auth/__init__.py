"""Who is asking. HIGH RISK (authentication).

The directory of people (and the AI assistant's agent identity) lives in the app's store, one
`user` document each, with the roles the pack defines. A request names its user in the
`X-Disputes-User` header:

  * behind BOSS's sign-in or the customer's SSO, the trusted proxy sets the header from the
    session and strips any value a browser sent (`DISPUTES_TRUSTED_PROXY=1`);
  * in the sandbox (mock connectors), the web app's user switcher sets it, so a reviewer can
    walk every role.

Roles come from the directory, never from the request, and an SSO group maps to a role
through the overlay's `roles.sso_group_map`. A customer identity carries its customer id and
only ever sees its own disputes.
"""
from __future__ import annotations

from typing import Any, Optional

from ..domain import Actor, DisputeError

HEADER = "X-Disputes-User"


def actor_from(doc: dict[str, Any]) -> Actor:
    return Actor(id=doc["id"], name=doc["name"], kind=doc.get("kind", "person"),
                 roles=tuple(doc.get("roles") or ()), customer_id=doc.get("customer_id"))


def resolve(tx: Any, user_id: Optional[str]) -> Actor:
    if not user_id:
        raise DisputeError(f"sign in first (no {HEADER})", code="unauthenticated", status=401)
    doc = tx.get("user", user_id)
    if doc is None or doc.get("disabled"):
        raise DisputeError("unknown or disabled user", code="unauthenticated", status=401)
    return actor_from(doc)


def roles_for_groups(groups: list[str], group_map: dict[str, Any]) -> list[str]:
    """SSO groups -> pack roles, through the overlay's map (unknown groups grant nothing)."""
    out: list[str] = []
    for group in groups:
        role = group_map.get(group)
        if isinstance(role, str) and role not in out:
            out.append(role)
    return out
