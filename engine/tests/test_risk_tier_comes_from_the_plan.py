"""A build's person-gate tier comes from what its plan changes, not from its brief's words (G19).

A build whose plan changed only engine workflow modules was tier 3, and waited for two people,
because its brief DESCRIBED a sample app with sign-in and checkout. Every template apply did the
same on BOSS's own template text ("Never commit a secret"). The gate tier is now
change_risk.gate_tier: the plan's paths, the declared sensitive areas, grants and egress.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

from boss_engine.services import change_risk
from boss_engine.services import governed_code_task_service as gov
from boss_engine.services.pipeline_profiles import (
    PROFILES, SENSITIVE_MARKERS, infer_risk_tier, sensitive_markers_in, template_text,
)

REPO = Path(__file__).resolve().parents[2]
BOSS_MAP = change_risk.load(REPO)
EVERY_WORD = "Build a sample shop: " + ", ".join(SENSITIVE_MARKERS) + "."


def _plan(*paths: str) -> dict:
    return {"plan": "Files:\n" + "\n".join(f"- `{p}`: change it" for p in paths)}


def test_a_catalogue_only_plan_whose_brief_says_every_sensitive_word_is_tier_2_or_lower():
    # Criterion 1: the brief names payments, login, secrets...; the plan names none of them.
    spec = {"title": "Catalogue workflows", "instructions": EVERY_WORD}
    rigor = infer_risk_tier(spec, PROFILES["balanced"])
    gate = change_risk.for_plan(
        spec, _plan("engine/boss_engine/services/workflow_catalogue.py",
                    "engine/tests/test_workflow_catalogue.py"), rigor_tier=rigor, root=REPO)
    assert gate.tier <= 2 and not gate.needs_person
    assert not gov._requires_plan_approval(gate)
    assert "mentions" not in gate.reason.split(".")[0]   # the tier is not "it mentions ..."
    assert gate.hints                                      # the words are a hint, said


def test_the_observed_engine_workflow_plan_opens_no_person_gate():
    paths = ["engine/boss_engine/services/workflow_catalogue.py",
             "engine/boss_engine/services/workflows.py", "engine/boss_engine/services/spec_gate.py",
             "engine/boss_engine/services/decisions.py",
             "engine/boss_engine/services/meeting_service.py", "engine/boss_engine/config.py",
             "engine/boss_engine/services/brief_parser.py"]
    spec = {"title": "Workflows for a sample app",
            "instructions": "The sample app has sign-in and checkout with payment and login."}
    gate = change_risk.for_plan(spec, _plan(*paths), rigor_tier=3, root=REPO)
    assert gate.tier == 2 and gate.by == "plan"


def test_a_plan_that_edits_identity_is_tier_3_and_quotes_the_path():
    # Criterion 2.
    gate = change_risk.for_plan({"title": "Tidy up"},
                                _plan("engine/boss_engine/identity/authz.py"),
                                rigor_tier=1, root=REPO)
    assert gate.tier == 3 and gov._requires_plan_approval(gate)
    assert "`engine/boss_engine/identity/authz.py`" in gate.reason


def test_a_plan_naming_a_dotted_module_is_read_as_its_path():
    gate = change_risk.for_plan({"title": "x"}, {"plan": "Change boss_engine.identity.grants."},
                                rigor_tier=1, root=REPO)
    assert gate.tier == 3 and "engine/boss_engine/identity/grants.py" in gate.reason


def test_a_generic_repo_auth_path_is_tier_3_by_the_default_areas():
    gate = change_risk.gate_tier(rigor_tier=1, paths=["src/auth/session.ts"])
    assert gate.tier == 3 and "src/auth/session.ts" in gate.reason


def test_changes_to_boss_governance_code_stay_tier_3_even_under_an_owner_tier():
    gate = change_risk.for_plan({"title": "x", "risk_tier": 1},
                                _plan("engine/boss_engine/services/pipeline_profiles.py"),
                                rigor_tier=1, root=REPO)
    assert gate.tier == 3 and "governance" in gate.reason


def test_an_owner_tier_is_honoured_and_recorded_with_its_reason():
    spec = {"title": "x", "risk_tier": 1, "risk_tier_reason": "a copy change"}
    gate = change_risk.for_plan(spec, _plan("engine/boss_engine/identity/authz.py"),
                                rigor_tier=1, root=REPO)
    assert gate.tier == 1 and gate.by == "explicit"
    assert "a copy change" in gate.record()["reason"]


def test_new_grants_or_egress_hosts_are_tier_3():
    assert change_risk.gate_tier(rigor_tier=1, paths=["a.py"], grants=["repo:write"]).tier == 3
    assert change_risk.gate_tier(rigor_tier=1, paths=["a.py"], egress=["api.example.com"]).tier == 3


def test_before_the_plan_the_brief_words_choose_rigor_only():
    # Criterion 4: rigor may be 3 from the words; the gate tier before a plan is never 3.
    spec = {"title": "Rotate the login secret and payment token", "instructions": EVERY_WORD}
    rigor = infer_risk_tier(spec, PROFILES["strict"] if "strict" in PROFILES else PROFILES["balanced"])
    gate = change_risk.gate_tier(rigor_tier=rigor, paths=None, hints=sensitive_markers_in(spec))
    assert not gate.needs_person and gate.by == "brief"
    assert not gov._requires_plan_approval(gate)


def test_template_text_does_not_raise_the_tier():
    tmpl = template_text("Never commit a secret: the template's secrets arrive at run time from "
                         "the vault. Sessions, state and PKCE for sign-in; payment webhooks.")
    spec = {"title": "Shop: add catalogue",
            "instructions": tmpl + "\nThe operator's note:\nlist products on the home page"}
    assert sensitive_markers_in(spec) == []
    assert infer_risk_tier(spec, PROFILES["balanced"]) <= 2


def test_the_template_builders_mark_their_text():
    src = inspect.getsource(__import__("boss_engine.templates.apply", fromlist=["x"]).build_directive)
    assert "template_text(" in src
    src = inspect.getsource(__import__("boss_engine.templates.compose", fromlist=["x"]).build_directive)
    assert "template_text(" in src


def test_a_final_diff_touching_an_unplanned_sensitive_path_raises_to_tier_3():
    # Criterion 3.
    plan = change_risk.for_plan({"title": "x"},
                                _plan("engine/boss_engine/services/workflows.py"),
                                rigor_tier=2, root=REPO)
    diff = change_risk.for_diff({}, ["engine/boss_engine/services/workflows.py",
                                     "engine/boss_engine/identity/authz.py"], rigor_tier=2,
                                root=REPO)
    raised = change_risk.raised_by_diff(plan.record(), diff)
    assert raised and raised["to"] == 3
    assert raised["sensitive"] == {"identity": ["engine/boss_engine/identity/authz.py"]}
    assert "engine/boss_engine/identity/authz.py" in raised["reason"]
    # A diff inside what the plan already named at tier 3 is not a new raise.
    plan3 = change_risk.for_plan({}, _plan("engine/boss_engine/identity/authz.py"), rigor_tier=2,
                                 root=REPO)
    assert change_risk.raised_by_diff(plan3.record(), diff) is None


def test_the_merge_gate_records_the_raise_on_the_evidence():
    src = inspect.getsource(gov)
    i = src.index("_diff_raise = _diff_gate_tier(")
    assert 'evidence["risk_tier"] = 3' in src[i:i + 900]


def test_every_module_under_a_declared_root_is_mapped():
    # Criterion 5: the guard passes on BOSS's own map...
    assert BOSS_MAP.roots and "engine/boss_engine/identity" in BOSS_MAP.roots
    assert change_risk.unmapped(REPO, BOSS_MAP) == []


def test_the_guard_fails_when_a_new_module_under_a_root_is_not_mapped(tmp_path):
    # ...and fails when a module under a declared root is missing from the map.
    (tmp_path / "pkg" / "identity").mkdir(parents=True)
    (tmp_path / "pkg" / "identity" / "authz.py").write_text("")
    (tmp_path / "pkg" / "identity" / "new_thing.py").write_text("")
    (tmp_path / change_risk.CONFIG_FILE).write_text(
        "roots: [pkg/identity]\nsensitive_areas:\n  identity: [pkg/identity/authz.py]\n")
    assert change_risk.unmapped(tmp_path, change_risk.load(tmp_path)) == ["pkg/identity/new_thing.py"]


def test_a_change_to_the_area_map_is_itself_governance():
    assert BOSS_MAP.area_of(change_risk.CONFIG_FILE) == change_risk.GOVERNANCE


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
            and getattr(n.func, "id", getattr(n.func, "attr", None)) == name]


def test_every_tier_person_gate_uses_the_one_function():
    # Criterion 6: enumerate every caller of the plan-gate predicates across the engine. Each
    # passes the plan's GateTier (`_gate`), never a rigor int or the brief's words.
    engine = REPO / "engine" / "boss_engine"
    seen: dict[str, list[str]] = {}
    for f in engine.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        if not any(k in text for k in ("_requires_plan_approval(", "plan_signoff_required(",
                                       "_block_for_plan_approval(")):
            continue
        tree = ast.parse(text)
        for name in ("_requires_plan_approval", "plan_signoff_required", "_block_for_plan_approval"):
            for call in _calls(tree, name):
                seen.setdefault(name, []).append(f"{f.relative_to(REPO)}:{call.lineno}")
                src = ast.get_source_segment(text, call) or ""
                assert "_gate" in src, f"{name} at {f.name}:{call.lineno} is not fed the gate tier"
                assert "sensitive_markers_in" not in src
    assert set(seen) == {"_requires_plan_approval", "plan_signoff_required",
                         "_block_for_plan_approval"}, seen
    # The plan gate's tier is decided by change_risk, in one place.
    assert "_change_risk.for_plan(" in inspect.getsource(gov._plan_gate_tier)
    assert "sensitive_markers_in" not in inspect.getsource(gov._block_for_plan_approval)


def test_the_file_a_build_declares_it_writes_counts_even_when_the_plan_omits_it():
    # The e2e onboarding chain's held build (step 3, cancel): a "Start from a file" build writes
    # its remediate output. Under a payments path it is tier 3 and its plan gate opens; the same
    # file under config/tenants/ is not, whatever the title says ("auth secret").
    sample = REPO / "templates" / "samples" / "northgate-gateway" / "repo"
    held = {"title": "Lumen Pay auth secret onboarding",
            "remediate": {"input": "config/tenants/lumen-pay-payments.yaml",
                          "output": "config/tenants/lumen-pay-payments.yaml"}}
    gate = change_risk.for_plan(held, {"plan": "Fix the tenant file's checks."}, rigor_tier=2,
                                root=sample)
    assert gate.tier == 3 and gov._requires_plan_approval(gate)
    assert "`config/tenants/lumen-pay-payments.yaml`" in gate.reason
    plain = {**held, "remediate": {"input": "config/tenants/lumen-pay.yaml",
                                   "output": "config/tenants/lumen-pay.yaml"}}
    assert change_risk.for_plan(plain, {"plan": "Fix it."}, rigor_tier=2, root=sample).tier <= 2


def test_the_plan_gate_never_shadows_its_tier_with_the_interrupt():
    # The e2e onboarding chain (step 3): every tier-3 plan gate crashed with "'Interrupt' object
    # has no attribute 'tier'" — the parameter `gate` was rebound to the plan's interrupt — and
    # the build was retried past the gate it never passed.
    src = inspect.getsource(gov._block_for_plan_approval)
    assert "tier_gate=None" in src
    tree = ast.parse(src.lstrip())
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "gate":
            assert node.attr not in ("tier", "reason", "record", "sensitive", "needs_person"), node.attr


def test_a_reused_design_no_person_approved_still_meets_the_person_gate():
    # A retry after a crash, a re-entry or a parent's plan reuses the saved design; it skips the
    # design chain, never the person gate, unless a person approved a plan in the lineage.
    src = inspect.getsource(gov)
    i = src.index("        if do_design and resume_design:")
    branch = src[i:i + 2200]
    assert "if not _plan_released:" in branch
    assert "_plan_gate_tier(" in branch and "_block_for_plan_approval(" in branch
    assert "_lineage_plan_approved(" in branch
    assert "_plan_released = resume_design is not None" in src
