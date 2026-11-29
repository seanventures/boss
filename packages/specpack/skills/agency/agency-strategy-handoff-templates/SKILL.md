---
name: agency-strategy-handoff-templates
description: "Seven standardized NEXUS handoff templates for task transfer, QA PASS/FAIL verdicts, retry escalation, phase gates, sprint boundaries, and production incident response."
---

# NEXUS Handoff Templates

Standardized handoff formats prevent context loss—the leading failure mode in multi-agent workflows. Use the exact template matching the workflow transition.

## 1. Standard Agent-to-Agent Handoff
- **Metadata**: From Agent/Division, To Agent/Division, Phase, Task Reference ID, Priority (`Critical`/`High`/`Medium`/`Low`), ISO-8601 Timestamp.
- **Context**: Project, Current State, Relevant Files (with summaries), Dependencies, Constraints.
- **Deliverable Request**: Specific measurable deliverable, numbered Acceptance Criteria checkboxes, Reference Materials.
- **Quality Expectations**: Must-pass criteria, required proof/evidence, downstream consumer format.

## 2. QA Feedback Loop — PASS
- **Task Metadata**: Task ID, Description, Developer Agent, QA Agent, Attempt (`N of 3`), Timestamp.
- **Verdict**: `PASS`.
- **Evidence**: Viewport screenshots (1920x1080, 768x1024, 375x667), verified acceptance criteria checklist, Brand Consistency check, Accessibility check, measured Performance.
- **Next Action**: Mark task complete and advance to next prioritized backlog item.

## 3. QA Feedback Loop — FAIL
- **Task Metadata**: Task ID, Description, Developer Agent, QA Agent, Attempt (`N of 3`), Timestamp.
- **Verdict**: `FAIL`.
- **Issues Found**: Numbered issues with Category, Severity (`Critical`/`High`/`Medium`/`Low`), Description, Expected vs. Actual, Evidence (screenshot/log), Fix Instruction, and exact File(s) to modify.
- **Acceptance Criteria Status**: Passed vs. Failed items mapped to Issue numbers.
- **Retry Instructions**: Fix ONLY listed issues, do not add unrequested features, re-submit for QA; escalate to Orchestrator if attempt 3 fails.

## 4. Escalation Report (3/3 Attempts Exhausted)
- **Header**: Task ID, Description, Developer Agent, QA Agent, Attempts (`3/3`), Escalated To, Timestamp.
- **Failure History**: Summary of Attempt 1, 2, and 3 issues, attempted fixes, and why each failed.
- **Root Cause Analysis**: Underlying blocker, systemic vs. isolated pattern, scoping assessment.
- **Recommended Resolution**: Reassign / Decompose into sub-tasks / Revise architecture / Accept with documented limitations / Defer.
- **Impact & Decision Required**: Downstream blocked tasks, timeline/quality impact, decision maker and deadline.

## 5. Phase Gate Handoff
- **Transition**: From Phase `N` -> To Phase `N+1`, Gate Keeper(s), Gate Result (`PASSED`/`FAILED`), Timestamp.
- **Gate Criteria Results**: Criterion, Threshold, Result (`PASS`/`FAIL`), Evidence Reference.
- **Carry-Forward Context**: Documents carried forward, active constraints, Next-Phase Agent Activation table, and Risk Register (Severity, Mitigation, Owner).

## 6. Sprint Handoff
- **Sprint Summary**: Sprint number, dates, Sprint Goal, Planned vs. Actual story points.
- **Completion & Quality Metrics**: Task completion table, first-pass QA rate, average retries, carried-over items with RICE priority.
- **Retrospective & Preview**: What went well, improvements, concrete action items, next sprint goal and dependencies.

## 7. Incident Handoff
- **Incident Header**: Severity (`P0`/`P1`/`P2`/`P3`), Detected By, Detection Time, Assigned To, Status (`Investigating`/`Mitigating`/`Resolved`/`Post-mortem`).
- **Description & Timeline**: User/system impact, chronological `HH:MM` event log, affected systems, workaround availability, ETA.
- **Actions Taken & Responder Context**: Completed actions/results, tried vs. untried hypotheses, suspected root cause, relevant logs/metrics, stakeholder communication cadence.

## BOSS Governance & Integration

- Persist handoff documents, QA verdicts, and escalation reports as BOSS A2A artifacts/evidence messages with trace IDs.
- Escalations, phase-gate promotions, and incident mitigations affecting production state or budgets must generate BOSS **ChangeSets**, **decision requests / approvals**, and deduplicated **Receipts**.
- Never issue a `PASS` or `PASSED` handoff without attaching concrete verification evidence.
