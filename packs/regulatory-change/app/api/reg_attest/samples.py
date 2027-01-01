"""Synthetic register, control library, gaps and people for tests, demos and the web mock.

Everything here is invented: a fictional regulation "SYN-OPRES" (operational resilience) in two
versions, where version 2026.2 changes one obligation and adds one, so the gap analysis has a
missing and an impacted control to show. People are role placeholders (owner-1, reviewer-1 ...).
The web mock (app/web/lib/api/mock.ts) mirrors these ids.
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from .interface import (Control, Evidence, Gap, Implementation, Mapping, Obligation,
                        StubDirectory, StubRegister)

REGULATION = "SYN-OPRES"


def register() -> StubRegister:
    t = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
    obligations = [
        Obligation("obl-001", REGULATION, "2026.1", "SYN-OPRES 4.1", "Map important business services",
                   "The firm identifies and maps each important business service.", "active",
                   date(2026, 1, 1)),
        Obligation("obl-002", REGULATION, "2026.1", "SYN-OPRES 4.2", "Set impact tolerances",
                   "The firm sets an impact tolerance for each important business service.",
                   "active", date(2026, 1, 1)),
        Obligation("obl-003", REGULATION, "2026.2", "SYN-OPRES 5.3", "Test recovery at least yearly",
                   "Recovery within tolerance is tested at least once a year (was every two years).",
                   "changed", date(2026, 7, 1)),
        Obligation("obl-004", REGULATION, "2026.2", "SYN-OPRES 6.1", "Report incidents within 24 hours",
                   "Material operational incidents are reported to the supervisor within 24 hours.",
                   "new", date(2026, 7, 1)),
        Obligation("obl-005", "SYN-RECORDS", "2025.1", "SYN-REC 2.4", "Keep change records",
                   "Every production change keeps an approved change record for five years.",
                   "active", date(2025, 1, 1)),
    ]
    controls = [
        Control("ctl-100", "Service map review", "The service map is reviewed each quarter.",
                "control_owner"),
        Control("ctl-200", "Impact tolerance sign-off", "Tolerances are approved by the risk committee.",
                "control_owner", high_risk=True),
        Control("ctl-300", "Annual recovery test", "A recovery test runs yearly per service.",
                "control_owner", high_risk=True),
        Control("ctl-500", "Change record retention", "Change records are retained and immutable.",
                "control_owner", cadence="semiannual"),
    ]
    mappings = [
        Mapping("obl-001", "ctl-100", "approved", "Quarterly review keeps the map current."),
        Mapping("obl-002", "ctl-200", "approved", "Sign-off sets each tolerance."),
        Mapping("obl-003", "ctl-300", "approved", "The test cadence must change to yearly."),
        Mapping("obl-005", "ctl-500", "approved", "Retention enforces the record rule."),
    ]
    implementations = [
        Implementation("ctl-100", "system", "service-catalog", "The service catalog holds the map."),
        Implementation("ctl-200", "process", "risk-committee-charter", "Committee approval step."),
        Implementation("ctl-300", "code", "repo:resilience-runner/scheduler.py::schedule_tests",
                       "Schedules recovery tests."),
        Implementation("ctl-500", "code", "repo:change-log/retention.py::RetentionPolicy",
                       "Enforces the 5-year hold."),
    ]
    evidence = [
        Evidence("ev-100-a", "ctl-100", "document", "boss://evidence/ev-100-a", "Q3 service map review",
                 t, None, ("obl-001",)),
        Evidence("ev-200-a", "ctl-200", "document", "boss://evidence/ev-200-a",
                 "Risk committee minutes", t, None, ("obl-002",)),
        Evidence("ev-300-a", "ctl-300", "build", "boss://builds/crun_synthetic0001",
                 "Remediation build: yearly test schedule", t, "build:crun_synthetic0001", ("obl-003",)),
        Evidence("ev-300-b", "ctl-300", "test", "boss://builds/crun_synthetic0001/tests",
                 "Scheduler test run", t, "build:crun_synthetic0001", ("obl-003",)),
        Evidence("ev-500-a", "ctl-500", "test", "boss://evidence/ev-500-a", "Retention policy test",
                 t, None, ("obl-005",)),
    ]
    gaps = [
        Gap("gap-001", "obl-004", "missing_control", "No control reports incidents within 24 hours.",
            None, "open"),
        Gap("gap-002", "obl-003", "impacted_control", "Recovery test cadence is two-yearly; now yearly.",
            "ctl-300", "closed", "crun_synthetic0001", ("ev-300-a", "ev-300-b")),
    ]
    return StubRegister(obligations=obligations, controls=controls, mappings=mappings,
                        implementations=implementations, evidence=evidence, gaps=gaps)


def directory() -> StubDirectory:
    return StubDirectory(
        managers={"owner-1": "manager-1", "owner-2": "manager-1"},
        roles={"compliance_reviewer": ["reviewer-1", "owner-2"],
               "compliance_lead": ["lead-1"], "control_owner_manager": ["manager-2"],
               "compliance_admin": ["admin-1"]},
        names={"owner-1": "Owner One", "owner-2": "Owner Two", "owner-3": "Owner Three",
               "reviewer-1": "Reviewer One", "manager-1": "Manager One", "manager-2": "Manager Two",
               "lead-1": "Compliance Lead", "admin-1": "Compliance Admin"})


#: The owners the demo assigns (owner-3 has no manager: step 2 goes to the fallback role).
OWNERS = {"ctl-100": "owner-1", "ctl-200": "owner-2", "ctl-300": "owner-1", "ctl-500": "owner-3"}
