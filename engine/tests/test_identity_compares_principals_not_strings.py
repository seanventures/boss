"""Identity comparisons compare PRINCIPALS, never raw actor strings (identity/principal_ids.py).

2027-01-01: the project page's Start compared `project_seeds.created_by` with the caller's actor
string and told an Owner "That project was not made here". The same `==` in a separation-of-duties
check (a merge authorization, a resolution plan) can call two spellings of one person independent.
This guard fails on a raw creator-versus-actor comparison anywhere in apps/api or engine.
"""
from __future__ import annotations

import re
from pathlib import Path

from boss_engine.identity.principal_ids import same_principal

ROOT = Path(__file__).resolve().parents[2]

#: A stored author compared with whoever is acting now.
_STORED = r"(?:\w*created_by|requested_by|started_by|made_by)"
_ACTING = r"(?:actor|who|caller|reviewer|approver|me|ctx\.principal\.id)"
RAW = re.compile(
    rf"{_STORED}[\"'\]\)]*\s*(?:==|!=)\s*{_ACTING}\b|\b{_ACTING}\s*(?:==|!=)\s*[\w\.\[\(\"']*{_STORED}")

#: Both sides are canonical principal ids written by the identity layer itself (a SCIM or social
#: provisioning principal), or the text is sample source code, not BOSS's own check.
ALLOWED = {
    "engine/boss_engine/identity/scim.py",
    "engine/boss_engine/services/regulatory/mapping/synthetic.py",
}


def test_no_raw_creator_versus_actor_comparison():
    found = []
    for base in ("apps/api/app", "engine/boss_engine"):
        for path in (ROOT / base).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if rel in ALLOWED:
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if RAW.search(line) and not line.lstrip().startswith("#"):
                    found.append(f"{rel}:{n}: {line.strip()}")
    assert not found, ("Compare principals with identity.principal_ids.same_principal / "
                       "is_principal, never raw actor strings:\n" + "\n".join(found))


def test_the_fixed_checks_use_the_one_helper():
    for rel in ("apps/api/app/routers/add_project.py", "engine/boss_engine/services/github_merges.py",
                "engine/boss_engine/services/github_code_sync.py",
                "engine/boss_engine/services/toolchain_registry.py",
                "engine/boss_engine/services/mcp_confirmation.py"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert "principal_ids import" in source, rel


class _NoIdentityTables:
    """A connection whose identity tables cannot be read: the names alone decide."""

    def begin_nested(self):
        raise RuntimeError("no identity tables")


def test_same_principal_normalises_the_spellings():
    db = _NoIdentityTables()
    assert same_principal(db, "usr_a1", "person:usr_a1")
    assert same_principal(db, "usr_a1", "usr_a1")
    assert not same_principal(db, "usr_a1", "usr_b2")
    assert not same_principal(db, "", "usr_a1") and not same_principal(db, None, None)
    assert not same_principal(db, "agent:builder", "person:builder")
