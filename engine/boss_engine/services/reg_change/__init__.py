"""Regulatory change → controls: gap analysis and remediation (Phase 3, docs/packs/REG-CHANGE.md).

    model.py        the obligation / control / mapping interface (and the snapshot register stub)
    gaps.py         a version diff of an obligation set → a deterministic, auditable gap list
    assessor.py     the Control Assessor role agent, held to the text
    remediation.py  a gap → a governed BOSS code task on the affected repository
    evidence.py     the merged change, its tests and its approval → evidence on the obligation;
                    the queryable chain obligation → gap → task → PR → approval
    synthetic.py    the synthetic rulebook, control library and mapping
"""
