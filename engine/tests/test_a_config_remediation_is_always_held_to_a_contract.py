"""A CONFIG REMEDIATION REACHES ACCEPTANCE WITH A CONTRACT, AND ONE VERDICT IS SHOWN (video 2,
practice run 8).

The laptop's "Onboard a config file" run had no acceptance contract — the onboarding checklist
lived only in the start form's example — so the Acceptance Agent said "no acceptance contract
items to check" in one second; the production card then said "Not checked" while the run report
said "Not accepted · 3 open findings" with a raw "0.00" cost. These hold, on a real database:

  * the sample chain's config run is held to a contract built from records BOSS keeps — the
    repository's checker and its P0 rules, the contract tests it ran on staging, the partner's
    own security settings — at least five items, and the check reaches a real verdict;
  * a run with nothing to hold it to says "Couldn't check: no contract" on the report, the card
    and the step alike, never a pass and never "Not accepted".
"""
from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from boss_engine.services import acceptance_notice, rulesets, scripted_engine, workflows
from boss_engine.services.acceptance import remediation_contract as rc
from boss_engine.services.acceptance import report as acc_report
from boss_engine.services.acceptance import session as acc_session

from .test_bossapp_1222_acceptance_step_and_policy import (  # noqa: F401 — fixtures
    _LocalTreeSandbox, _Settings, eng, proj)

REPO = Path(__file__).resolve().parents[2]
DEMO = REPO / "examples" / "api-gateway-onboarding"
TARGET = "config/tenants/lumen-pay.yaml"
CORRECTED = (DEMO / "partner" / "lumen-pay.corrected.yaml").read_text()


def _tree(tmp: Path) -> Path:
    root = tmp / "tenant"
    shutil.copytree(DEMO / "tenant-repo", root)
    (root / TARGET).write_text(CORRECTED)
    for argv in (["git", "init", "-q"], ["git", "config", "user.email", "t@example.com"],
                 ["git", "config", "user.name", "T"], ["git", "add", "."],
                 ["git", "commit", "-q", "-m", "delivered"]):
        subprocess.run(argv, cwd=root, check=True)
    return root


def _validation(root: Path) -> dict:
    rs = rulesets.load(root, "northgate-tenants") or {}
    return {"validator": {"id": "tenantlint", "run": "python3 tools/tenantlint.py {file} --json"},
            "target": TARGET, "ruleset": {"id": "northgate-tenants", "rules": rs.get("rules")},
            "findings": [], "after": {"exit": 0, "findings": []}}


CASES = [{"name": "gateway is up", "method": "GET", "url": "http://gw.test/healthz",
          "status": 200, "ok": True},
         *[{"name": f"payments_unauth_{i}", "method": "GET", "url": "http://gw.test/v1/payments",
            "status": 401, "ok": True} for i in range(1, 4)]]


def test_the_items_come_from_the_checker_the_contract_tests_and_the_partners_file(tmp_path):
    root = _tree(tmp_path)
    found = rc.sources(validation=_validation(root), cases=CASES, input_text=CORRECTED,
                       input_path=TARGET)
    kinds = {s["kind"]: [i["text"] for i in s["items"]] for s in found}
    assert set(kinds) == {"checker", "contract_tests", "partner_file"}
    assert any("passes the repository's checker tenantlint" in t for t in kinds["checker"])
    assert any("`no-inlined-secrets`" in t for t in kinds["checker"]), "a P0 rule is an item"
    # Ten identical tokenless requests are one promise.
    assert kinds["contract_tests"] == [
        "The deployed environment answers GET /healthz with 200 (contract test `gateway is up`)",
        "The deployed environment answers GET /v1/payments with 401 (contract test "
        "`payments_unauth_1`)"]
    partner = " ".join(kinds["partner_file"])
    assert "https://dashboard.lumenpay.example" in partner and "allow_credentials: true" in partner
    assert "rps 10" in partner, "the partner's rate limit is held"
    assert "a secret reference (`secret://northgate/tenants/lumen-pay/api-key`)" in partner
    assert sum(len(v) for v in kinds.values()) >= 5


def test_a_masked_inline_secret_is_never_an_item():
    bad = (DEMO / "partner" / "lumen-pay.bad.yaml").read_text()
    from boss_engine.services.start_from_file import masked

    texts = [i["text"] for i in rc.intent_items(masked(bad), TARGET)]
    assert not any("[SECRET]" in t for t in texts), texts


def _workflow_run(c, project: str) -> str:
    d = workflows.create_definition(c, project_id=project, workflow_key=f"oc_{uuid.uuid4().hex[:6]}",
                                    name="Onboard", description=None, actor="test",
                                    namespace="product")
    v = workflows.publish_version(c, project_id=project, definition_id=d["id"], actor="test",
                                  spec={"entry_step": "contract_tests", "steps": [
                                      {"id": "contract_tests", "kind": "task", "next": []}]})
    run = workflows.start_run(c, project_id=project, actor="executive_console",
                              input_data={"target_path": TARGET},
                              dedupe_key=f"dk_{uuid.uuid4().hex[:8]}", workflow_version_id=v["id"])
    c.execute(text("UPDATE workflow_step_runs SET status = 'succeeded', completed_at = now(), "
                   "output = CAST(:o AS JSONB) WHERE workflow_run_id = :r "
                   "AND step_id = 'contract_tests'"),
              {"r": run["id"], "o": json.dumps({"capability": "contract_test", "ok": True,
                                                "cases": CASES})})
    return run["id"]


def _settings(tmp: Path) -> _Settings:
    s = _Settings()
    s.artifact_root = tmp / "artifacts"  # type: ignore[attr-defined]
    return s


def _ask(prompt: str) -> dict:
    return {"summary": scripted_engine._acceptance_agent_reply(prompt),  # noqa: SLF001
            "cost_usd_micros": 1000}


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
def test_the_sample_chains_config_run_is_held_to_a_contract_and_reaches_a_verdict(
        eng, proj, tmp_path):  # noqa: F811
    root = _tree(tmp_path)
    build_id = f"crun_rc_{uuid.uuid4().hex[:8]}"
    # THE START FORM'S OWN BRIEF, no checklist: what a person who fills the form sends.
    spec = {"instructions": "Fix the file this run started from so the repository's own "
                            "checkers pass.", "acceptance_criteria": [],
            "remediate": {"input": TARGET, "output": TARGET, "start_from": True,
                          "content": CORRECTED}}
    with eng.begin() as c:
        wfr = _workflow_run(c, proj)
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, spec, finalize_ctx, state)"
            " VALUES (:id, :p, 'Lumen Pay', 'completed', CAST(:sp AS JSONB), CAST(:fc AS JSONB),"
            " CAST(:st AS JSONB))"),
            {"id": build_id, "p": proj, "sp": json.dumps(spec),
             "fc": json.dumps({"workflow_run_id": wfr}),
             "st": json.dumps({"validation": _validation(root)})})
    result = acc_session.run_job(
        eng, _settings(tmp_path),
        {"project_id": proj, "run_id": build_id, "lineage_root_run_id": build_id,
         "workflow_run_id": wfr, "profile": "lean", "mode": "exercise", "title": "Lumen Pay"},
        ask=_ask, sandbox_opener=lambda *a, **k: _LocalTreeSandbox(root))
    assert result["ok"] is True
    assert result["verdict"] in ("met", "not_met"), result.get("verdict")
    with eng.begin() as c:
        row = c.execute(text("SELECT items, verdict, contract_id FROM acceptance_checks "
                             "WHERE id = :i"), {"i": result["acceptance_check_id"]}).mappings().one()
        card = acceptance_notice.for_run(c, wfr)
    assert row["contract_id"] and len(row["items"]) >= 5, row["items"]
    assert card["verdict"] in ("met", "not_met") and card["words"] != "Not checked"


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
def test_no_contract_is_said_as_such_on_every_surface(eng, proj, tmp_path):  # noqa: F811
    root = _tree(tmp_path)
    build_id = f"crun_nc_{uuid.uuid4().hex[:8]}"
    with eng.begin() as c:
        wfr = _workflow_run(c, proj)
        c.execute(text("UPDATE workflow_step_runs SET output = '{}'::jsonb "
                       "WHERE workflow_run_id = :r"), {"r": wfr})
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, spec, finalize_ctx, state)"
            " VALUES (:id, :p, 'Plain', 'completed', CAST(:sp AS JSONB), CAST(:fc AS JSONB),"
            " '{}'::jsonb)"),
            {"id": build_id, "p": proj, "sp": json.dumps({"instructions": "Do the thing."}),
             "fc": json.dumps({"workflow_run_id": wfr})})
        # A MAJOR finding open on the lineage: still not "Not accepted" when nothing was checked.
        c.execute(text(
            "INSERT INTO findings (id, project_id, number, lineage_root_run_id, kind, severity, "
            "fingerprint, title, body, status) VALUES (:i, :p, 1, :l, 'review', 'major', :f, "
            "'a review finding', 'b', 'open')"),
            {"i": f"fnd_{uuid.uuid4().hex[:12]}", "p": proj, "l": build_id,
             "f": f"rv:{uuid.uuid4().hex[:12]}"})
    result = acc_session.run_job(
        eng, _settings(tmp_path),
        {"project_id": proj, "run_id": build_id, "lineage_root_run_id": build_id,
         "workflow_run_id": wfr, "profile": "lean", "mode": "exercise", "title": "Plain"},
        ask=_ask, sandbox_opener=lambda *a, **k: _LocalTreeSandbox(root))
    assert result["verdict"] == "no_items"
    with eng.begin() as c:
        card = acceptance_notice.for_run(c, wfr)
        rows = [dict(r) for r in c.execute(text(
            "SELECT * FROM findings WHERE lineage_root_run_id = :l"), {"l": build_id}).mappings()]
    banner = acc_report.verdict_banner({"verdict": "no_items", "counts": {}, "items": []},
                                       open_rows=rows)
    assert banner["verdict"] == "no_contract" and not banner["accepted"]
    assert "Couldn't check: no contract" in banner["headline"]
    assert "1 open finding" in banner["detail"], "the findings stay listed, not as the verdict"
    assert acc_report.plain_headline(banner) == "Couldn't check: no contract"
    assert card["verdict"] == "no_contract" and card["words"] == "Couldn't check: no contract"
    assert card["needs_ack"] is False


def test_the_card_and_the_report_read_one_banner():
    met = {"verdict": "met", "counts": {"met": 7}, "items": [{"status": "met"}] * 7}
    assert acceptance_notice.notice("met", {"met": 7}, workflow_run_id="w",
                                    items=met["items"])["words"] == "Accepted"
    gaps = acceptance_notice.notice("not_met", {"met": 5, "missing": 2}, workflow_run_id="w",
                                    items=[{"status": "met"}] * 5 + [{"status": "missing"}] * 2)
    assert gaps["verdict"] == "not_met" and gaps["needs_ack"] and \
        gaps["words"] == "Not accepted · 2 gaps"
    banner = acc_report.verdict_banner({"verdict": "not_run", "why": "budget", "counts": {}})
    assert acc_report.verdict_words(banner) == "Not checked"


def test_a_file_item_that_quotes_a_route_is_not_a_request():
    """The scripted Acceptance Agent asks the target only for an item that names the answer it
    expects; a partner-intent item quoting `routes[path=/v1/payments]` is judged on the record."""
    texts = [i["text"] for i in rc.intent_items(CORRECTED, TARGET)]
    contract = "THE CONTRACT:\n" + "".join(f"AC-{n} [partner_file]: {t}\n"
                                           for n, t in enumerate(texts, start=1))
    plan = scripted_engine._acceptance_agent_reply(  # noqa: SLF001
        "PLAN one line per item\nTHE RUN'S TARGET: http://h:1 — x\n" + contract)
    assert "HTTP: GET" not in plan
    assert all(t.startswith(f"`{TARGET}` keeps") for t in texts)


#: The reviewer's dangerous partner file (PR #446 review).
DANGEROUS = ("tenant: lumen-pay\nroutes:\n  - path: /v1/payments\n    auth:\n      type: jwt\n"
             "      api_key: \"sk_live_0000\"\n    cors:\n      allow_origins: [\"*\"]\n"
             "      allow_credentials: true\n  - path: /v1/admin\n    auth:\n      type: none\n"
             "  - path: /v1/internal/jobs\n    methods: [\"GET\"]\n")


def test_an_unsafe_partner_value_is_never_kept_as_sent():
    """'Kept as sent' is an item only for a value the rules allow; an unsafe one is held to what
    the delivered file must have instead, so keeping it is a gap — and a secret is never quoted."""
    texts = [i["text"] for i in rc.intent_items(DANGEROUS, TARGET)]
    joined = "\n".join(texts)
    assert "sk_live" not in joined, "a secret's value is never written into the contract"
    cors = next(t for t in texts if "CORS" in t)
    assert "does not combine a wildcard CORS origin with credentials" in cors
    assert "keeps the CORS" not in cors
    assert any("has no inline secret at `routes[path=/v1/payments].auth.api_key`" in t
               for t in texts)
    admin = [t for t in texts if "unauthenticated sensitive route" in t]
    assert len(admin) == 2 and "`routes[path=/v1/admin]`" in admin[0] \
        and "auth type `none`" in admin[0] and "no auth" in admin[1]
    assert not any(t.startswith(f"`{TARGET}` keeps") and ("*" in t or "api_key" in t)
                   for t in texts)
    # A safe file keeps its values as sent.
    safe = [i["text"] for i in rc.intent_items(CORRECTED, TARGET)]
    assert any("keeps the CORS settings" in t for t in safe)
    assert not any("unauthenticated" in t or "inline secret" in t for t in safe)
