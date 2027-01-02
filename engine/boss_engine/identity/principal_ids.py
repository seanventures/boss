"""WHO IS THE SAME PERSON: identity comparisons by principal, never by raw actor string.

A stored actor ("created_by", "requested_by", a plan's author) is whatever string the writer had
at the time: a principal id (`usr_…`), a legacy member id the principal took over (`ceo`,
`executive_console`), or the work graph's `person:<id>`. Comparing two such strings with `==`
called the same person two people (the project page's Start refused its own creator, 2027-01-01)
and, in a separation-of-duties check, could call two spellings of one person independent.

`same_principal` answers by the principal each string resolves to (authz.viewer_parties: bare and
`person:`-prefixed, the principal and every legacy member id it carries). A guard test
(engine/tests/test_identity_compares_principals_not_strings.py) fails on a raw `created_by`
comparison against an actor anywhere in apps/api or engine.
"""
from __future__ import annotations

from typing import Any, Optional


def names_of(conn: Any, actor: Optional[str]) -> frozenset[str]:
    """Every name `actor` goes by (empty for no actor). An `agent:`/`role:` actor is only itself."""
    from .authz import viewer_parties

    return frozenset(viewer_parties(conn, actor))


def same_principal(conn: Any, a: Optional[str], b: Optional[str]) -> bool:
    """Do `a` and `b` name the same principal? False when either is empty."""
    if not str(a or "").strip() or not str(b or "").strip():
        return False
    if str(a).strip() == str(b).strip():
        return True
    return bool(names_of(conn, a) & names_of(conn, b))


def is_principal(conn: Any, ctx: Any, stored: Optional[str]) -> bool:
    """Is the stored actor the signed-in principal of `ctx` (its id or a legacy member it took over)?"""
    if ctx is None or not str(stored or "").strip():
        return False
    principal = ctx.principal
    own = {str(principal.id), *(str(m) for m in (principal.legacy_member_ids or ()))}
    if str(stored).strip() in own or str(stored).strip() in {f"person:{n}" for n in own}:
        return True
    return bool(names_of(conn, stored) & own)
