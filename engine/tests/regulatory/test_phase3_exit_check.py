"""PHASE 3 EXIT CHECK (docs/packs/ROADMAP.md): a synthetic rule change produces a gap list, one
gap is remediated through a (fake) governed BOSS build, and the chain requirement -> code ->
approval -> attestation is shown end to end.

Scripted engine, no network, no model. The obligations, mapping and gaps streams are built in
parallel (feat/p3-obligations, feat/p3-mapping, feat/p3-gaps); this scenario is written against
the narrow interfaces below with in-test fakes. SWITCH TO THE REAL IMPLEMENTATIONS when they
merge: replace `FakeRegister`/`diff`, `FakeMapping`, `gap_list` and `FakeGovernedBuild` with the
real services; the attestation and report halves are already real.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from boss_engine.services.regulatory.attest.memory import InMemoryStore, RecordingPorts
from boss_engine.services.regulatory.attest.models import ControlRef
from boss_engine.services.regulatory.attest.service import AttestationService
from boss_engine.services.regulatory.report import build_report, sign_report, to_csv, verify_bundle

NOW = datetime(2027, 1, 20, tzinfo=timezone.utc)


# ---- fakes for the three unmerged streams -------------------------------------------------------
class FakeRegister:
    """Obligations stream: versions of a rulebook and their diff."""
    v1 = {"OB-1": "Screen customers at onboarding", "OB-2": "Retain records for five years"}
    v2 = {"OB-1": "Screen customers at onboarding", "OB-2": "Retain records for seven years",
          "OB-3": "Report suspicious activity within 3 days"}

    def diff(self):
        return {"added": [k for k in self.v2 if k not in self.v1],
                "changed": [k for k in self.v2 if k in self.v1 and self.v1[k] != self.v2[k]],
                "removed": [k for k in self.v1 if k not in self.v2]}


class FakeMapping:
    """Mapping stream: obligation -> controls, control -> code links."""
    def __init__(self):
        self.controls = {"OB-1": ["CTL-1"], "OB-2": ["CTL-2"]}
        self.code = {"CTL-1": ["src/screening.py"], "CTL-2": ["src/retention.py"]}

    def controls_for(self, obligation_id):
        return self.controls.get(obligation_id, [])

    def add_control(self, obligation_id, control_id, code):
        self.controls.setdefault(obligation_id, []).append(control_id)
        self.code[control_id] = list(code)


def gap_list(diff, mapping):
    """Gaps stream: a new obligation with no control is MISSING; a changed one is IMPACTED."""
    gaps = [{"obligation": o, "kind": "missing"} for o in diff["added"]
            if not mapping.controls_for(o)]
    gaps += [{"obligation": o, "kind": "impacted", "controls": mapping.controls_for(o)}
             for o in diff["changed"]]
    return gaps


@dataclass
class FakeGovernedBuild:
    """Remediation: one build per gap, through an approval by someone other than the requester."""
    approvals: list = field(default_factory=list)

    def run(self, gap, requested_by):
        build = {"id": "build-1", "code": f"pr#{len(self.approvals) + 101}",
                 "control_id": "CTL-3", "files": ["src/sar_reporting.py"]}
        approval = {"id": "apr-1", "approver": "approver.zeta", "decision": "approved",
                    "requested_by": requested_by}
        assert approval["approver"] != requested_by          # maker-checker
        self.approvals.append(approval)
        return build, approval


class Source:
    """What build_report reads: the fakes' view of obligations, controls and evidence."""
    def __init__(self, register, mapping, evidence):
        self.register, self.mapping, self.ev = register, mapping, evidence

    def obligations(self):
        return [{"id": k, "title": t} for k, t in self.register.v2.items()]

    def controls_for(self, oid):
        return [{"id": c, "owner": "owner.alpha"} for c in self.mapping.controls_for(oid)]

    def evidence_for(self, cid):
        return self.ev.get(cid, [])


def test_phase3_exit_check_requirement_to_attestation():
    register, mapping = FakeRegister(), FakeMapping()

    # 1. a synthetic rule change produces a gap list
    gaps = gap_list(register.diff(), mapping)
    assert {(g["obligation"], g["kind"]) for g in gaps} == {("OB-3", "missing"), ("OB-2", "impacted")}

    # 2. one gap (the missing control) is remediated through a governed build
    missing = next(g for g in gaps if g["kind"] == "missing")
    build, approval = FakeGovernedBuild().run(missing, requested_by="maker.eta")
    mapping.add_control(missing["obligation"], build["control_id"], build["files"])
    evidence = {
        "CTL-1": [{"ref": "test#screening", "kind": "test"}],
        "CTL-2": [{"ref": "test#retention", "kind": "test"}],
        build["control_id"]: [{"ref": build["code"], "kind": "code"},
                              {"ref": approval["id"], "kind": "approval"},
                              {"ref": build["id"], "kind": "build"}],
    }

    # 3. the new control's owner attests; the others go overdue and escalate
    ports, store = RecordingPorts(), InMemoryStore()
    controls = [ControlRef("CTL-1", "owner.alpha", "monthly", "role:mgr", "role:head"),
                ControlRef("CTL-2", "owner.alpha", "monthly", "role:mgr", "role:head"),
                ControlRef("CTL-3", "owner.alpha", "monthly", "role:mgr", "role:head")]
    svc = AttestationService(store=store, controls=lambda: controls, notifier=ports, audit=ports,
                             tasks=ports, clock=lambda: NOW,
                             first_period_start=datetime(2026, 12, 1).date())
    svc.attest(control_id="CTL-3", period="2026-12", attester="owner.alpha",
               statement="Suspicious-activity reporting operates per OB-3",
               outcome="attested", evidence_refs=[build["code"], approval["id"]])
    esc = svc.sweep()
    assert {e.control_id for e in esc} == {"CTL-1", "CTL-2"} and "CTL-3" not in {e.control_id for e in esc}

    # 4. the chain, end to end, in the report
    rep = build_report(Source(register, mapping, evidence), store, generated_at=NOW)
    ob3 = next(r for r in rep["rows"] if r["obligation"]["id"] == "OB-3")
    ctl = ob3["controls"][0]
    assert ob3["status"] == "complete"
    assert [e["kind"] for e in ctl["evidence"]] == ["approval", "build", "code"]
    assert ctl["attestation"]["evidence_refs"] == [build["code"], approval["id"]]
    assert {r["obligation"]["id"]: r["status"] for r in rep["rows"]}["OB-1"] == "not_attested"

    # 5. exportable and signed
    assert "OB-3" in to_csv(rep)
    bundle = sign_report(rep)
    assert verify_bundle(bundle)["obligations"] == 3
    assert json.loads(json.dumps(rep))["rows"][2]["controls"][0]["id"] == "CTL-3"
