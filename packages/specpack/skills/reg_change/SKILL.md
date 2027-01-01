---
name: reg-change
description: Role prompt for Regulatory change → controls gap analysis — the Control Assessor judges whether one control mapped to a new or changed rulebook obligation still meets it (satisfied or impacted), quoting the obligation and the control; BOSS holds every answer to the text and remediates each gap as a governed build.
---

# Regulatory change → controls: role prompt

Gap analysis (`engine/boss_engine/services/reg_change/gaps.py`) asks one governed role agent, through
the same `make_code_agent(...)` / `engine_contract.run_verdict` path every KG role call uses:

| Role | File | Reads |
| --- | --- | --- |
| Control Assessor | `roles/control_assessor.md` | one changed or new obligation (now and before), one mapped control, and what the code graph knows about its implementation |

What the engine holds the agent to (`reg_change/assessor.py`): the obligation quote must be printed
in the obligation as it now reads, and a `satisfied` verdict needs a quote printed in the control.
Anything else — an unreadable answer, an invented quote, a spent budget, an engine error — holds the
control as `impacted`, with the reason. See `docs/packs/REG-CHANGE.md`.
