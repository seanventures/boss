"""case-decisions: the decision half of the Case Management pack (pack id `case-mgmt-aml`).

Maker-checker with approval limits by role (`decisions`, `limits`), SAR/STR from a generated draft
(`sar`), the signed case evidence pack and its offline verifier (`evidence`), retention and the
purge (`retention`), the control mapping (`controls`, ../../controls.yaml), the auditor export
(`auditor_export`), and the audit events for every one of those actions, mirrored into the BOSS
security log so they ride in the Phase 1 signed evidence bundle (`audit`).

Storage-free by design: each function takes a snapshot (`model.CaseFacts`) and an `AuditSink`, and
returns the new record plus the next state for case-core's state machine to apply. SPEC:
packs/case-management SPEC.md sections 4.2-4.3, 5.3, 7.1-7.4.
"""
