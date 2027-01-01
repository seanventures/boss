# Attestation and escalation (Phase 3)

Control owners attest to their controls periodically. Code: `engine/boss_engine/services/regulatory/attest/`.

## Model

An attestation records the control id, the period, the attester, a statement, evidence refs, an outcome (`attested` or `exception`) and a timestamp. An attested outcome cites at least one evidence ref. The attester is always the signed-in caller, never a request field.

## Schedule

A control's frequency (`daily`, `weekly`, `monthly`, `quarterly`, `semiannual`, `annual`) gives calendar periods (`2027-01`, `2027-Q1`, `2027-H1`, `2027`, ISO weeks `2027-W03`). An attestation covers a finished period and is due `grace_days` (default 10) after the period's last day. Past that date it is overdue. A period is satisfied by an attested outcome with no open exception.

## Escalation

`AttestationService.sweep()` tells the control owner at `owner_days` overdue (default 1), the owner's manager role at `manager_days` (7) and the compliance head role at `head_days` (14). All thresholds are configurable (`EscalationPolicy`). Each (control, period, level) is told once (idempotent dedupe key), and a late first sweep tells every level reached. The head level also opens a follow-up task. Each escalation is audited.

## Exceptions

An `exception` outcome opens a follow-up task for the owner and notifies the compliance head role. It keeps the period unsatisfied until another attestation closes it (`closes=<exception id>`). The person who raised an exception cannot attest its closure (`self_closure_refused`, HTTP 403). Maker-checker is otherwise not required.

## Facilities reused

The service talks to four ports (`ports.py`): `Notifier`, `AuditSink`, `TaskSink`, `ApprovalSink`. Adapters (`adapters.py`) bind the identity audit chain (`IdentityAuditSink`), the notifications outbox (`OutboxNotifier`) and Vigil tasks (`VigilTaskSink`). Audit events: `regulatory.attestation.recorded`, `.exception`, `.exception_closed`, `.escalated` (added to the audit event list); statements are never put in audit details.

## API

Under `/v1/regulatory/attestations`: `GET` (list), `GET /due` (`overdue_only`), `POST` (record), `POST /sweep`. Reading needs `assurance:read`, writing `assurance:manage`. The owner check is exact for user-keyed owners; a `role:` owner is accepted on `assurance:manage` until role resolution is wired.

## Not in this change

Persistence: records are in memory (`runtime.py`) until the obligations and mapping streams settle their schema. A scheduler calling `sweep`. The UI screen.
