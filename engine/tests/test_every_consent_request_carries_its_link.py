"""Every consent request carries its link (G11).

A headless build start answered 409 consent_required for nine agents with no link to hand the
person; a workflow's 409 never carried one at all (require_for_workflow built its body without
offer_link). Now every raise goes through consent.asked: the body gets its `pcn_` record, bound to
the person asked, and `consent_url`. This guard enumerates every construction of the identity
ConsentRequired in the engine and the API.
"""
from __future__ import annotations

import ast
from pathlib import Path

from boss_engine.identity import consent

REPO = Path(__file__).resolve().parents[2]
ROOTS = [REPO / "engine" / "boss_engine", REPO / "apps" / "api" / "app"]

#: Re-raises of a body that already went through consent.asked (it carries consent_url): the
#: factory launch adds its kept project to a caught request; the agent-action press raises the
#: tool's structured result, which is that same body.
REWRAPS = {
    ("engine/boss_engine/services/factory_launch.py", "_keep_for_consent"),
    ("apps/api/app/main.py", "agent_action"),
}


def _identity_consent_names(tree: ast.AST) -> set[str]:
    """The local names that mean identity.consent.ConsentRequired in this module."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("identity.consent"):
            for a in node.names:
                if a.name == "ConsentRequired":
                    names.add(a.asname or a.name)
    return names


def _raisers() -> list[tuple[str, str, int]]:
    found = []
    for root in ROOTS:
        for f in root.rglob("*.py"):
            text = f.read_text(encoding="utf-8")
            if "ConsentRequired(" not in text:
                continue
            rel = f.relative_to(REPO).as_posix()
            tree = ast.parse(text)
            local = _identity_consent_names(tree)
            if rel == "engine/boss_engine/identity/consent.py":
                local = {"ConsentRequired"}
            parents: dict[ast.AST, ast.AST] = {}
            for node in ast.walk(tree):
                for child in ast.iter_child_nodes(node):
                    parents[child] = node
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else None
                via_module = (isinstance(fn, ast.Attribute) and fn.attr == "ConsentRequired"
                              and isinstance(fn.value, ast.Name) and fn.value.id in ("consent", "_consent"))
                if not (name in local or via_module):
                    continue
                owner = node
                while owner in parents and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    owner = parents[owner]
                found.append((rel, getattr(owner, "name", "<module>"), node.lineno))
    return found


def test_every_consent_raiser_goes_through_asked():
    raisers = _raisers()
    assert raisers, "the guard found no raiser: it is not looking in the right place"
    direct = [r for r in raisers if (r[0], r[1]) not in REWRAPS
              and not (r[0] == "engine/boss_engine/identity/consent.py" and r[1] == "asked")]
    assert direct == [], f"build these through consent.asked(db, ctx, body): {direct}"
    # The re-wraps listed above still exist (a stale allow-list hides nothing).
    seen = {(r[0], r[1]) for r in raisers}
    assert REWRAPS <= seen, REWRAPS - seen


def test_the_consent_raisers_in_consent_py_are_enumerated():
    src = (REPO / "engine/boss_engine/identity/consent.py").read_text(encoding="utf-8")
    # require_authority (key and console), require_for_workflow (start and retry), schedules.
    assert src.count("raise asked(db, ctx,") == 5


class _Db:
    engine = None


class _Ctx:
    class principal:  # noqa: N801 — a stand-in for the AuthContext's principal
        org_id, id = "org_x", "usr_x"


def test_asked_adds_the_link_and_keeps_the_choices(monkeypatch):
    monkeypatch.setattr(consent, "remember_pending", lambda db, **k: "pcn_abc123")
    from boss_engine.identity import authn_support

    monkeypatch.setattr(authn_support, "public_origin", lambda db, org_id=None: None)
    body = {"error": "consent_required", "task": "t", "agents": [{"id": "agt_a"}],
            "durations": [{"kind": "task", "label": "For this build only", "days": None}],
            "max_days": 30}
    exc = consent.asked(_Db(), _Ctx(), body)
    assert isinstance(exc, consent.ConsentRequired)
    assert exc.body["consent_url"] == "/account/agents?consent=pcn_abc123"
    assert exc.body["durations"] and exc.body["max_days"] == 30
    monkeypatch.setattr(authn_support, "public_origin", lambda db, org_id=None: "https://boss.example")
    assert consent.asked(_Db(), _Ctx(), body).body["consent_url"] == \
        "https://boss.example/account/agents?consent=pcn_abc123"


def test_the_tool_result_hands_on_the_consent_url():
    from boss_engine.tools.registry import consent_result

    out = consent_result("create_code_task", {}, consent.ConsentRequired(
        {"error": "consent_required", "consent_url": "/account/agents?consent=pcn_q",
         "grant_href": "/account/agents?consent=pcn_q"}))
    assert out["consent_url"] == "/account/agents?consent=pcn_q"
    assert "pcn_q" in out["message"]


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def scalar(self):
        return True

    def all(self):
        return self._rows

    def first(self):
        return None


class _BindingsDb:
    """Answers the two reads `_repos_for` makes with no repository in the input."""

    def __init__(self, rows):
        self.rows = rows

    def execute(self, statement, params=None):
        return _Rows(self.rows)


def test_workflow_consent_asks_only_for_the_repository_the_run_builds_in():
    # A dead, unused binding (boss-sandbox) was asked for beside the project's real repository.
    db = _BindingsDb([("acme/boss-sandbox", "secondary"), ("acme/shop", "primary")])
    assert consent._repos_for(db, "prj_x", {}) == ["acme/shop"]
    # No primary: a lone active binding is the one.
    assert consent._repos_for(_BindingsDb([("acme/shop", None)]), "prj_x", {}) == ["acme/shop"]
    # An explicit repository in the input wins over every binding.
    assert consent._repos_for(db, "prj_x", {"repository": "acme/other"}) == ["acme/other"]
