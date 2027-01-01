"""Synthetic data for the mapping stream: a fictional control library, fictional obligations, and a tiny
code repository to map them against. Every name, clause and system here is invented; nothing is taken
from a real rulebook, firm or codebase.

The expectations in ``OBLIGATIONS`` (``expect_controls``) are the ground truth the mapper tests check the
scorer against; ``EXPECT_CODE`` does the same for control -> code.
"""
from __future__ import annotations

from typing import Any

CONTROLS: list[dict[str, Any]] = [
    {"control_id": "ACC-01", "title": "Multi-factor authentication for staff sign-in", "description": "All staff and administrator sign-ins to production systems require a second authentication factor. Sign-ins without a second factor are refused.", "owner_role": "security_lead", "frequency": "continuous", "type": "preventive", "status": "active", "data_class": "confidential", "domain": "access"},
    {"control_id": "ACC-02", "title": "Quarterly user access recertification", "description": "Each application owner reviews who holds access and which roles, and confirms or removes entitlements every quarter. Removals are tracked to completion.", "owner_role": "application_owner", "frequency": "quarterly", "type": "detective", "status": "active", "data_class": "confidential", "domain": "access"},
    {"control_id": "ACC-03", "title": "Joiner mover leaver provisioning", "description": "Access is granted only on an approved request, adjusted when a person changes role, and removed on the day they leave the firm.", "owner_role": "hr_operations", "frequency": "event_driven", "type": "preventive", "status": "active", "data_class": "confidential", "domain": "access"},
    {"control_id": "ACC-04", "title": "Privileged access approval and session recording", "description": "Administrator privileges are granted for a limited time after approval, and privileged sessions are recorded for later review.", "owner_role": "security_lead", "frequency": "event_driven", "type": "preventive", "status": "active", "data_class": "restricted", "domain": "access"},
    {"control_id": "ACC-05", "title": "Password and credential policy enforcement", "description": "Passwords must meet length and complexity rules, expire on a schedule, and are stored only as salted hashes. Repeated failed logins lock the account.", "owner_role": "security_lead", "frequency": "continuous", "type": "preventive", "status": "active", "data_class": "confidential", "domain": "access"},
    {"control_id": "ACC-06", "title": "Segregation of duties in payment release", "description": "The person who creates a payment cannot approve or release it. The system refuses a release by its creator.", "owner_role": "operations_manager", "frequency": "continuous", "type": "preventive", "status": "active", "data_class": "restricted", "domain": "access"},
    {"control_id": "CHG-01", "title": "Change approval before production release", "description": "Every production change has a recorded request and an approval by someone other than the author before it is released.", "owner_role": "change_manager", "frequency": "event_driven", "type": "preventive", "status": "active", "data_class": "internal", "domain": "change"},
    {"control_id": "CHG-02", "title": "Peer code review of all changes", "description": "Each code change is reviewed by a second engineer and merged only after the review passes.", "owner_role": "engineering_lead", "frequency": "event_driven", "type": "preventive", "status": "active", "data_class": "internal", "domain": "change"},
    {"control_id": "CHG-03", "title": "Automated regression testing in the release pipeline", "description": "The release pipeline runs the automated regression tests and blocks a release when any of them fail.", "owner_role": "engineering_lead", "frequency": "continuous", "type": "preventive", "status": "active", "data_class": "internal", "domain": "change"},
    {"control_id": "CHG-04", "title": "Emergency change retrospective review", "description": "Emergency changes made outside the normal process are reviewed after the event and approved or reversed within five working days.", "owner_role": "change_manager", "frequency": "event_driven", "type": "detective", "status": "active", "data_class": "internal", "domain": "change"},
    {"control_id": "CHG-05", "title": "Rollback plan for each release", "description": "Every release records a tested rollback procedure and the version to restore, so a failed deployment can be reversed.", "owner_role": "release_manager", "frequency": "event_driven", "type": "preventive", "status": "active", "data_class": "internal", "domain": "change"},
    {"control_id": "CHG-06", "title": "Configuration baseline and drift detection", "description": "Approved configuration baselines are kept under version control and production configuration is compared against them daily to detect unauthorised drift.", "owner_role": "platform_lead", "frequency": "daily", "type": "detective", "status": "active", "data_class": "internal", "domain": "change"},
    {"control_id": "REC-01", "title": "Record retention schedule", "description": "Customer and transaction records are kept for the period the retention schedule requires and are not deleted earlier.", "owner_role": "records_manager", "frequency": "continuous", "type": "preventive", "status": "active", "data_class": "confidential", "domain": "records"},
    {"control_id": "REC-02", "title": "Secure disposal of expired records", "description": "Records past their retention period are deleted or destroyed securely, and the disposal is logged with the approver.", "owner_role": "records_manager", "frequency": "quarterly", "type": "preventive", "status": "active", "data_class": "confidential", "domain": "records"},
    {"control_id": "REC-03", "title": "Immutable audit trail of transactions", "description": "Every transaction and approval is written to an append-only audit log that cannot be edited, with the actor and time.", "owner_role": "engineering_lead", "frequency": "continuous", "type": "detective", "status": "active", "data_class": "restricted", "domain": "records"},
    {"control_id": "REC-04", "title": "Backup and restore testing", "description": "Records are backed up daily and a restore from backup is tested every quarter to prove the records can be retrieved.", "owner_role": "platform_lead", "frequency": "quarterly", "type": "detective", "status": "active", "data_class": "internal", "domain": "records"},
    {"control_id": "REC-05", "title": "Customer record accuracy review", "description": "A sample of customer records is checked against source documents each month and corrections are logged.", "owner_role": "data_steward", "frequency": "monthly", "type": "detective", "status": "active", "data_class": "confidential", "domain": "records"},
    {"control_id": "REC-06", "title": "Regulatory evidence retrieval", "description": "Evidence for a regulator request can be retrieved, with its history, within the deadline the regulator sets.", "owner_role": "compliance_officer", "frequency": "event_driven", "type": "detective", "status": "draft", "data_class": "confidential", "domain": "records"},
    {"control_id": "MON-01", "title": "Transaction monitoring alert thresholds", "description": "Transactions are screened against configured thresholds and unusual activity raises an alert for an analyst to review.", "owner_role": "financial_crime_lead", "frequency": "continuous", "type": "detective", "status": "active", "data_class": "restricted", "domain": "monitoring"},
    {"control_id": "MON-02", "title": "Daily reconciliation of ledgers", "description": "The general ledger is reconciled to the payment systems every day and breaks are investigated and cleared.", "owner_role": "finance_controller", "frequency": "daily", "type": "detective", "status": "active", "data_class": "confidential", "domain": "monitoring"},
    {"control_id": "MON-03", "title": "Security incident detection and escalation", "description": "Security events are collected centrally, suspicious ones raise an incident, and serious incidents are escalated to the incident manager.", "owner_role": "security_lead", "frequency": "continuous", "type": "detective", "status": "active", "data_class": "confidential", "domain": "monitoring"},
    {"control_id": "MON-04", "title": "Regulatory breach reporting", "description": "A breach of a regulatory requirement is reported to the compliance officer and to the regulator inside the required time.", "owner_role": "compliance_officer", "frequency": "event_driven", "type": "detective", "status": "active", "data_class": "confidential", "domain": "monitoring"},
    {"control_id": "MON-05", "title": "Service availability monitoring", "description": "Availability and error rates of critical services are measured continuously and an alert fires when they cross the agreed objective.", "owner_role": "platform_lead", "frequency": "continuous", "type": "detective", "status": "active", "data_class": "internal", "domain": "monitoring"},
    {"control_id": "MON-06", "title": "Management information and exception reporting", "description": "A monthly report of control exceptions, limit breaches and open issues is produced for senior management review.", "owner_role": "risk_manager", "frequency": "monthly", "type": "detective", "status": "active", "data_class": "internal", "domain": "monitoring"},
    {"control_id": "TPM-01", "title": "Vendor due diligence before onboarding", "description": "A new supplier is assessed for financial health, security and regulatory standing before a contract is signed.", "owner_role": "procurement_lead", "frequency": "event_driven", "type": "preventive", "status": "active", "data_class": "internal", "domain": "third_party"},
    {"control_id": "TPM-02", "title": "Outsourcing agreement required clauses", "description": "Every outsourcing contract includes audit rights, data protection, subcontracting limits and exit terms.", "owner_role": "legal_counsel", "frequency": "event_driven", "type": "preventive", "status": "active", "data_class": "internal", "domain": "third_party"},
    {"control_id": "TPM-03", "title": "Annual vendor performance and risk review", "description": "Critical suppliers are reviewed each year against their service levels and risk rating, and findings are followed up.", "owner_role": "procurement_lead", "frequency": "annual", "type": "detective", "status": "active", "data_class": "internal", "domain": "third_party"},
    {"control_id": "TPM-04", "title": "Vendor access to systems restricted and expiring", "description": "Supplier staff get named accounts with the minimum access, and the access expires at the end of the contract.", "owner_role": "security_lead", "frequency": "continuous", "type": "preventive", "status": "active", "data_class": "confidential", "domain": "third_party"},
    {"control_id": "TPM-05", "title": "Exit plan for critical outsourced services", "description": "A tested plan exists for each critical outsourced service to bring it in house or move it to another provider.", "owner_role": "operations_manager", "frequency": "annual", "type": "preventive", "status": "active", "data_class": "internal", "domain": "third_party"},
    {"control_id": "TPM-06", "title": "Subcontractor and fourth party register", "description": "The firm keeps a register of the subcontractors its suppliers rely on and reviews concentration risk.", "owner_role": "risk_manager", "frequency": "semi_annual", "type": "detective", "status": "active", "data_class": "internal", "domain": "third_party"},
]

#: Fictional obligations in the shape the mapper takes (the register's own records carry more).
#: ``expect_controls`` is the test oracle, not part of the protocol; the mapper never reads it.
OBLIGATIONS: list[dict[str, Any]] = [
    {"id": "SYN-OB-001", "section": "5.1(a)", "version": "2027.1", "scope": "all regulated entities",
     "text": "A firm must require strong authentication, using more than one factor, for every "
             "person signing in to systems that hold customer data.",
     "expect_controls": ["ACC-01"]},
    {"id": "SYN-OB-002", "section": "5.1(b)", "version": "2027.1", "scope": "all regulated entities",
     "text": "A firm must review at least quarterly which people hold access to its systems and "
             "remove entitlements that are no longer needed.",
     "expect_controls": ["ACC-02"]},
    {"id": "SYN-OB-003", "section": "5.2", "version": "2027.1", "scope": "payment firms",
     "text": "No single person may both initiate and authorise a payment; the functions must be "
             "separated and enforced by the system.",
     "expect_controls": ["ACC-06"]},
    {"id": "SYN-OB-004", "section": "6.1", "version": "2027.1", "scope": "all regulated entities",
     "text": "Changes to production systems must be approved by an authorised person other than "
             "the author before they are released.",
     "expect_controls": ["CHG-01", "CHG-02"]},
    {"id": "SYN-OB-005", "section": "6.3", "version": "2027.1", "scope": "all regulated entities",
     "text": "A firm must be able to reverse a failed software release and restore the previous "
             "version.",
     "expect_controls": ["CHG-05"]},
    {"id": "SYN-OB-006", "section": "7.1", "version": "2027.1", "scope": "all regulated entities",
     "text": "Records of customer transactions must be retained for the period the schedule "
             "requires and securely destroyed once that period has ended.",
     "expect_controls": ["REC-01", "REC-02"]},
    {"id": "SYN-OB-007", "section": "7.4", "version": "2027.1", "scope": "payment firms",
     "text": "A firm must keep a tamper-proof trail of who approved and executed each transaction.",
     "expect_controls": ["REC-03"]},
    {"id": "SYN-OB-008", "section": "8.2", "version": "2027.1", "scope": "financial crime",
     "text": "Transactions must be monitored against thresholds and unusual activity must raise "
             "an alert for review by an analyst.",
     "expect_controls": ["MON-01"]},
    {"id": "SYN-OB-009", "section": "8.5", "version": "2027.1", "scope": "all regulated entities",
     "text": "A firm must detect security incidents and escalate serious incidents to senior "
             "management without delay.",
     "expect_controls": ["MON-03"]},
    {"id": "SYN-OB-010", "section": "9.1", "version": "2027.1", "scope": "outsourcing",
     "text": "Before entering an outsourcing arrangement a firm must carry out due diligence on "
             "the supplier, covering its security and financial standing.",
     "expect_controls": ["TPM-01"]},
    {"id": "SYN-OB-011", "section": "9.2", "version": "2027.1", "scope": "outsourcing",
     "text": "Supplier personnel may access the firm's systems only with the minimum access needed, "
             "and that access must end when the contract ends.",
     "expect_controls": ["TPM-04"]},
    {"id": "SYN-OB-012", "section": "9.4", "version": "2027.1", "scope": "outsourcing",
     "text": "A firm must be able to exit an outsourced critical service without disruption and "
             "must maintain a tested plan for doing so.",
     "expect_controls": ["TPM-05"]},
]

#: Control -> code ground truth for the fixture repository below: symbols whose names say what the
#: control does. The mapper should rank at least one of them among its proposals.
EXPECT_CODE: dict[str, list[str]] = {
    "ACC-01": ["symbol:auth/mfa.py:require_second_factor"],
    "ACC-02": ["symbol:auth/access_review.py:recertify_user_access"],
    "ACC-03": ["symbol:auth/provisioning.py:revoke_access_on_leaver",
               "symbol:auth/provisioning.py:grant_access_on_approval"],
    "ACC-05": ["symbol:auth/password_policy.py:check_password_strength"],
    "ACC-06": ["symbol:payments/release.py:assert_creator_is_not_approver"],
    "CHG-01": ["symbol:changes/approval.py:approve_change_request"],
    "REC-02": ["symbol:records/retention.py:dispose_expired_records"],
    "REC-03": ["symbol:audit/ledger.py:append_audit_entry"],
    "MON-01": ["symbol:monitoring/transactions.py:screen_transaction_against_thresholds"],
    "TPM-01": ["symbol:vendors/onboarding.py:run_vendor_due_diligence"],
    "TPM-04": ["symbol:vendors/onboarding.py:expire_vendor_access"],
}

#: A tiny fictional code repository (Python), in the shape ``code_index.index_files`` takes. Functions
#: call one another so the code graph has edges for the neighbour scoring to use.
CODE_FILES: list[dict[str, str]] = [
    {"path": "auth/mfa.py", "language": "python", "source": """
def verify_totp(user, code):
    return bool(code) and len(code) == 6


def require_second_factor(user, password_ok, code):
    if not password_ok:
        return False
    return verify_totp(user, code)
"""},
    {"path": "auth/password_policy.py", "language": "python", "source": """
def check_password_strength(password):
    return len(password) >= 12 and any(c.isdigit() for c in password)


def lock_account_after_failed_logins(account, failures):
    if failures >= 5:
        account["locked"] = True
    return account
"""},
    {"path": "auth/access_review.py", "language": "python", "source": """
def remove_entitlement(user, role):
    user["roles"].remove(role)


def recertify_user_access(users, keep):
    for user in users:
        for role in list(user["roles"]):
            if (user["id"], role) not in keep:
                remove_entitlement(user, role)
"""},
    {"path": "auth/provisioning.py", "language": "python", "source": """
def grant_access_on_approval(request, approver):
    if approver == request["requester"]:
        raise PermissionError("self approval")
    return {"user": request["requester"], "roles": request["roles"]}


def revoke_access_on_leaver(user):
    user["roles"] = []
    user["active"] = False
    return user
"""},
    {"path": "payments/release.py", "language": "python", "source": """
def assert_creator_is_not_approver(payment, approver):
    if payment["created_by"] == approver:
        raise PermissionError("segregation of duties")


def release_payment(payment, approver):
    assert_creator_is_not_approver(payment, approver)
    payment["state"] = "released"
    return payment
"""},
    {"path": "audit/ledger.py", "language": "python", "source": """
_ENTRIES = []


def append_audit_entry(actor, action, subject):
    _ENTRIES.append({"actor": actor, "action": action, "subject": subject})
    return len(_ENTRIES)
"""},
    {"path": "records/retention.py", "language": "python", "source": """
def is_within_retention_period(record, today):
    return (today - record["created"]).days <= record["retention_days"]


def dispose_expired_records(records, today):
    return [r for r in records if is_within_retention_period(r, today)]
"""},
    {"path": "changes/approval.py", "language": "python", "source": """
def assert_reviewer_is_not_author(change, reviewer):
    if change["author"] == reviewer:
        raise PermissionError("author cannot review own change")


def approve_change_request(change, reviewer):
    assert_reviewer_is_not_author(change, reviewer)
    change["approved_by"] = reviewer
    return change
"""},
    {"path": "monitoring/transactions.py", "language": "python", "source": """
def raise_alert(transaction, reason):
    return {"transaction": transaction["id"], "reason": reason}


def screen_transaction_against_thresholds(transaction, limit):
    if transaction["amount"] > limit:
        return raise_alert(transaction, "over threshold")
    return None
"""},
    {"path": "vendors/onboarding.py", "language": "python", "source": """
def run_vendor_due_diligence(vendor):
    return {"vendor": vendor["name"], "security_ok": bool(vendor.get("soc_report"))}


def expire_vendor_access(account, today):
    if today >= account["contract_end"]:
        account["active"] = False
    return account
"""},
]
