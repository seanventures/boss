"""The pack's configuration: defaults, the customer overlay on top, and the rules no overlay can
change (SPEC §9).

The Solution Pack format (`docs/packs/FORMAT.md`) gives an overlay seven closed sections
(`roles`, `limits`, `fields`, `forms`, `rules`, `branding`, `integrations`), each a flat mapping
of key -> value. The spec's dotted keys map onto them one to one (`sla.warn_at_pct` is
`rules.sla_warn_at_pct`, `roles.analyst.sso_groups` is `roles.analyst_sso_groups`); the table is
`OVERLAY_KEYS` below and `boss-pack.yaml`'s `overlay_schema` is held equal to it by a test.

The generic overlay validator refuses an undeclared key or a wrong type. This module adds what
only the pack knows: the *values* a key may hold (bands ascending, retention above the floor, a
queue's shape, a custom field's data class) and the FROZEN rules (four-eyes, admin approvals,
agent decisions), each refused with the reason an admin is told.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

ROLES = ("analyst", "investigator", "checker", "mlro", "qa", "auditor", "admin")
BANDS = ("low", "medium", "high", "critical")
PRIORITIES = ("P1", "P2", "P3", "P4")
DATA_CLASSES = ("P", "C", "I")
ALERT_TYPES = ("aml_tm", "fraud_card", "fraud_payment", "kyc_review", "screening")
CASE_TYPES = ("aml", "fraud", "kyc")
CASE_OUTCOMES = ("no_action", "false_positive", "risk_rating_changed", "exit_relationship",
                 "sar_filed", "str_filed", "referred_fraud_ops")
RETENTION_FLOOR_YEARS = 5

_DEFAULT_QUEUES: list[dict[str, Any]] = [
    {"id": "aml-standard", "name": "AML – Standard", "alert_types": ["aml_tm"],
     "rule": {"band_in": ["low", "medium"]},
     "sla_hours": {"low": 120, "medium": 72, "high": None, "critical": None},
     "owner": "mlro", "members": ["analyst", "investigator"], "assignment": "pull", "max_wip": 25},
    {"id": "aml-high", "name": "AML – High risk", "alert_types": ["aml_tm"],
     "rule": {"band_in": ["high", "critical"]},
     "sla_hours": {"low": None, "medium": None, "high": 48, "critical": 24},
     "owner": "mlro", "members": ["analyst", "investigator"], "assignment": "pull", "max_wip": 15},
    {"id": "fraud-card", "name": "Fraud – Card", "alert_types": ["fraud_card"], "rule": {},
     "sla_hours": {"low": 24, "medium": 12, "high": 8, "critical": 4},
     "owner": "mlro", "members": ["analyst", "investigator"], "assignment": "pull",
     "max_wip": 30},
    {"id": "fraud-payments", "name": "Fraud – Payments", "alert_types": ["fraud_payment"],
     "rule": {}, "sla_hours": {"low": 24, "medium": 12, "high": 4, "critical": 2},
     "owner": "mlro", "members": ["analyst", "investigator"], "assignment": "pull",
     "max_wip": 30},
    {"id": "kyc-reviews", "name": "KYC reviews", "alert_types": ["kyc_review", "screening"],
     "rule": {}, "sla_hours": {"low": 240, "medium": 120, "high": 72, "critical": 48},
     "owner": "mlro", "members": ["analyst", "investigator"], "assignment": "pull", "max_wip": 25},
]
#: Not configurable: an alert no rule matches lands here, and that is itself a Vigil finding.
UNROUTED_QUEUE: dict[str, Any] = {
    "id": "unrouted", "name": "Unrouted", "alert_types": [], "rule": None,
    "sla_hours": {b: 24 for b in BANDS}, "owner": "admin", "members": ["analyst", "investigator"],
    "assignment": "pull", "max_wip": 0,
}
#: Escalated cases go to the MLRO queue (case SLA applies, not an alert SLA).
MLRO_QUEUE_ID = "mlro"

_DEFAULT_REASON_CODES = [
    {"code": "FP-EXPLAINED-BUSINESS", "label": "Explained by known business activity",
     "applies_to": ["alert", "case"]},
    {"code": "FP-CUSTOMER-CONFIRMED", "label": "Confirmed by the customer",
     "applies_to": ["alert"]},
    {"code": "FP-DATA-QUALITY", "label": "Monitoring data error", "applies_to": ["alert"]},
    {"code": "FP-DUPLICATE-UPSTREAM", "label": "Duplicate of an upstream alert",
     "applies_to": ["alert"]},
    {"code": "TP-ESCALATED", "label": "Suspicious: escalated", "applies_to": ["case"]},
    {"code": "TP-SAR", "label": "Suspicious: report filed", "applies_to": ["case"]},
    {"code": "NA-NO-CONCERN", "label": "Reviewed: no concern", "applies_to": ["case"]},
]

_DEFAULT_CHECKLIST = [
    {"id": "evidence_attached", "label": "All required evidence attached",
     "required_for_outcomes": list(CASE_OUTCOMES)},
    {"id": "screening_dispositioned", "label": "Every screening hit dispositioned",
     "required_for_outcomes": list(CASE_OUTCOMES)},
    {"id": "narrative_reviewed", "label": "Narrative reviewed by the investigator",
     "required_for_outcomes": ["sar_filed", "str_filed", "exit_relationship"]},
]

#: The limits matrix (SPEC §5.3): decision kind -> band -> the approver chain, in tier order.
#: `case_close` rows are picked by exposure: the first row whose `max_exposure` is >= the
#: case's exposure (null = no upper bound). The decisions stream owns routing over it.
_DEFAULT_LIMITS_MATRIX: dict[str, Any] = {
    "alert_fp_close": {"low": [], "medium": ["checker"], "high": ["checker"],
                       "critical": ["mlro"]},
    "case_close": [
        {"max_exposure": 10_000, "low": ["checker"], "medium": ["checker"],
         "high": ["checker"], "critical": ["mlro"]},
        {"max_exposure": 250_000, "low": ["checker"], "medium": ["checker"],
         "high": ["mlro"], "critical": ["mlro"]},
        {"max_exposure": None, "low": ["mlro"], "medium": ["mlro"], "high": ["mlro"],
         "critical": ["mlro"]},
    ],
    "risk_rating_change": {"low": ["checker"], "medium": ["checker"], "high": ["mlro"],
                           "critical": ["mlro"]},
    "exit_relationship": {b: ["mlro"] for b in BANDS},
    # A recommended SAR/STR: a checker reviews, then the MLRO approves (J1 step 7, AT-15).
    "sar_recommendation": {b: ["checker", "mlro"] for b in BANDS},
    "sar_filing": {b: ["mlro"] for b in BANDS},
    "reopen": {b: ["mlro"] for b in BANDS},
}

#: Scoring (SPEC §3.4): every component is 0..100 points, the weights sum to 1, so the score
#: is a weighted mean in 0..100. ALR-000123 (raw 75, TYP-FANOUT, KYC high, 48,000, 3 prior
#: alerts, no PEP) scores 11.25 + 27 + 20 + 14 + 10 + 0 = 82.25 -> 82 (AT-04).
_DEFAULT_WEIGHTS = {"source": 0.15, "typology": 0.30, "kyc": 0.20, "amount": 0.20,
                    "history": 0.10, "pep": 0.05}
_DEFAULT_POINTS: dict[str, Any] = {
    "typology": {"TYP-FANOUT": 90, "TYP-STRUCTURING": 85, "TYP-RAPID-MOVEMENT": 80,
                 "TYP-ACCOUNT-TAKEOVER": 85, "TYP-CARD-TESTING": 70, "TYP-MULE": 85,
                 "TYP-SCREENING-HIT": 75, "TYP-KYC-REFRESH": 30, "default": 50},
    "kyc": {"low": 10, "medium": 50, "high": 100, "unknown": 50},
    # amount tiers: [upper bound (exclusive), points]; the last tier has no bound.
    "amount": [[1_000, 10], [10_000, 30], [50_000, 70], [250_000, 85], [None, 100]],
    # prior alerts on the same subject: [at least n, points], highest n that applies wins.
    "history": [[0, 0], [1, 40], [2, 70], [3, 100]],
    "pep": {"none": 0, "domestic": 70, "foreign": 100, "rca": 60},
}

#: The single source of truth for every overlay key: section -> key -> (type, default,
#: description). boss-pack.yaml's overlay_schema must equal this (test_the_manifest_...).
OVERLAY_KEYS: dict[str, dict[str, tuple[str, Any, str]]] = {
    "branding": {
        "org_name": ("string", "Northbank (sample)", "Shown in the header and the evidence pack."),
        "logo": ("string", "asset:placeholder-logo", "An asset reference."),
        "primary_color": ("string", "#2457C5", "The theme's primary colour (hex)."),
        "evidence_footer": ("string", "Confidential: internal use", "Evidence pack footer."),
    },
    "roles": {
        **{f"{r}_sso_groups": ("array", [], f"SSO groups that map to the {r} role.")
           for r in ROLES},
        **{f"{r}_display_name": ("string", r, f"How the {r} role is shown.") for r in ROLES},
    },
    "limits": {
        "matrix": ("object", _DEFAULT_LIMITS_MATRIX,
                   "Approver chain per decision kind and risk band (SPEC §5.3)."),
        "users_max_exposure": ("object", {},
                               "Personal max_exposure per user or group; the tightest wins."),
        "fp_close_requires_checker": ("object",
                                      {"low": False, "medium": True, "high": True,
                                       "critical": True},
                                      "Whether an alert FP close needs a checker, by band."),
    },
    "fields": {
        "alert_types": ("array", list(ALERT_TYPES), "Alert types; add, never remove a used one."),
        "alert_reason_codes": ("array", _DEFAULT_REASON_CODES, "Close reason codes."),
        "case_outcomes": ("array", list(CASE_OUTCOMES),
                          "Case outcomes: renamable, sar_filed cannot be removed."),
        "alert_fields": ("array", [], "Custom alert fields {key, label, type, required, "
                                      "data_class, options}; data_class is required."),
        "case_fields": ("array", [], "Custom case fields, same shape as alert_fields."),
    },
    "forms": {
        "case_checklist": ("array", _DEFAULT_CHECKLIST,
                           "The proposal checklist {id, label, required_for_outcomes}."),
    },
    "rules": {
        "org_base_currency": ("string", "USD", "ISO 4217; limits are in this currency."),
        "org_timezone": ("string", "UTC", "IANA zone for SLA clocks and display."),
        "org_business_hours": ("object", {}, "Empty = 24x7; else SLAs count business hours."),
        "queues": ("array", _DEFAULT_QUEUES, "Queues {id, name, alert_types, rule, "
                                             "sla_hours{band}, owner, members, assignment, "
                                             "max_wip} (SPEC §5.1)."),
        "sla_warn_at_pct": ("integer", 75, "Amber at this % of the SLA."),
        "sla_pause_on_approval": ("boolean", False, "Pause the alert SLA in "
                                                    "pending_fp_approval."),
        "case_sla_days": ("object", {"P1": 5, "P2": 15, "P3": 30, "P4": 45},
                          "Case SLA in calendar days by priority."),
        "case_priority_rule": ("object", {"critical": "P1", "high": "P2", "medium": "P3",
                                          "low": "P4"}, "Risk band -> case priority."),
        "scoring_weights": ("object", _DEFAULT_WEIGHTS, "Score component weights (sum to 1)."),
        "scoring_points": ("object", _DEFAULT_POINTS, "Points per component value."),
        "scoring_bands": ("object", {"low": 40, "medium": 65, "high": 85},
                          "Upper bounds: low < 40 <= medium < 65 <= high < 85 <= critical."),
        "ingest_dedupe_window_days": ("integer", 30, "Merge window for an open duplicate."),
        "screening_lists": ("array", ["sanctions", "pep", "adverse_media"], "Lists screened."),
        "screening_min_score": ("integer", 80, "A hit at or above; 60-79 is weak."),
        "screening_auto_on_case_open": ("boolean", True, "Screen when a case opens."),
        "screening_linked_party_depth": ("integer", 1, "0-2 hops of linked parties."),
        "ai_enabled": ("boolean", True, "The AI investigator assistant."),
        "ai_features": ("array", ["triage_hint", "network_summary", "similar_cases",
                                  "narrative_draft", "sar_prefill"], "Assistant features."),
        "ai_redact_pii_to_model": ("boolean", True, "Tokenise P fields before a model call."),
        "sar_template": ("string", "generic-sar-v1", "SAR template."),
        "sar_deadline_days": ("integer", 30, "Days from detection to file."),
        "sar_withdraw_requires_checker": ("boolean", True, "A withdrawal is maker-checker'd."),
        "retention": ("object", {"alert_closed_fp_years": 5, "case_years": 5, "sar_years": 5,
                                 "anchor": "closure"},
                      "Retention in years; floor 5 unless retention_override_reason."),
        "retention_override_reason": ("string", "", "Recorded reason for going below 5 years."),
        "export_pii": ("boolean", False, "Unmask P fields in exports to non-case roles."),
        "auditor_pii_unmasked": ("boolean", False, "Auditors see P fields unmasked."),
        "qa_rules": ("array", [
            {"population": "closed_fp_alerts", "rate_pct": 5, "min": 10, "max": 200,
             "stratify_by": "analyst", "schedule": "0 6 * * 1"},
            {"population": "closed_cases", "rate_pct": 10, "min": 5, "max": 100,
             "stratify_by": "analyst", "schedule": "0 6 * * 1"},
            {"population": "sar_cases", "rate_pct": 100, "min": 0, "max": 1000,
             "stratify_by": "analyst", "schedule": "0 6 * * 1"},
        ], "QA sampling rules (SPEC §8.2)."),
        "qa_checklist": ("array", ["reason_code_correct", "evidence_sufficient",
                                   "narrative_accurate", "screening_complete", "sla_met"],
                         "QA checklist items."),
        "vigil": ("object", {"breach_risk_horizon_hours": 4, "unrouted_after_hours": 1,
                             "sar_deadline_warn_days": 5}, "Vigil thresholds."),
        "notifications": ("object", {"default": ["in_app", "email"]}, "Channels per event."),
    },
    "integrations": {
        "ingest_sources": ("array", [
            {"id": "sample-sftp", "kind": "sftp", "path": "/inbound/alerts/",
             "schema": "alert-csv/v1", "mapping": {}, "expected_every_hours": 24},
        ], "Alert sources {id, kind: sftp|folder|rest, path or endpoint, schema, mapping, "
           "expected_every_hours}; secrets are vault references only."),
        "screening_provider": ("string", "mock", "A real vendor is a governed build."),
        "core_banking_provider": ("string", "mock", "A real core is a governed build."),
    },
}

#: Changes no overlay can make (SPEC §9 "Rules the overlay cannot change"). None of these has
#: an overlay key, so the generic validator already refuses them as undeclared; the reason is
#: what the Customization Agent explains, keyed by the words an admin is likely to ask for.
FROZEN_RULES: dict[str, str] = {
    "four_eyes": "Four-eyes cannot be turned off: a maker never approves their own decision, a "
                 "narrative editor counts as a maker, and one person never approves two tiers.",
    "admin_approves": "An admin cannot approve anything: administration and case decisions are "
                      "segregated duties.",
    "agents_decide": "No agent identity may close an alert, approve a case, or file a report; "
                     "the AI drafts and a person decides.",
    "audit_events": "Audit events cannot be removed: the audit log is append-only and "
                    "hash-chained.",
    "retention_floor": f"Retention below {RETENTION_FLOOR_YEARS} years needs a recorded "
                       "retention_override_reason.",
    "sar_visibility": "SAR existence and content stay restricted to the MLRO, the assigned "
                      "investigator, its approvers and auditors (tipping-off protection).",
}


class ConfigError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("invalid case-management configuration: " + "; ".join(errors))


def defaults() -> dict[str, dict[str, Any]]:
    return {s: {k: copy.deepcopy(v[1]) for k, v in keys.items()}
            for s, keys in OVERLAY_KEYS.items()}


def overlay_schema() -> dict[str, Any]:
    """The manifest's `overlay_schema` section, generated from OVERLAY_KEYS."""
    return {s: {"keys": {k: {"type": t, "default": copy.deepcopy(d), "description": desc}
                         for k, (t, d, desc) in keys.items()}}
            for s, keys in OVERLAY_KEYS.items()}


_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
          "object": dict, "array": list}


def _type_ok(kind: str, value: Any) -> bool:
    if kind in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[kind])


def merge(overlay: Optional[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Defaults with the overlay on top. Unknown sections/keys and wrong types are refused here
    too, so the pack app never runs on a config the generic validator would refuse."""
    cfg = defaults()
    errors: list[str] = []
    for section, values in (overlay or {}).items():
        if section not in OVERLAY_KEYS:
            errors.append(f"{section}: not an overlay section")
            continue
        if not isinstance(values, Mapping):
            errors.append(f"{section}: a section is a mapping of key -> value")
            continue
        for key, value in values.items():
            spec = OVERLAY_KEYS[section].get(key)
            if spec is None:
                errors.append(f"{section}.{key}: not a key this pack declares"
                              + _frozen_hint(key))
                continue
            if not _type_ok(spec[0], value):
                errors.append(f"{section}.{key}: expected {spec[0]}")
                continue
            cfg[section][key] = copy.deepcopy(value)
    errors += validate_values(cfg)
    if errors:
        raise ConfigError(errors)
    return cfg


def _frozen_hint(key: str) -> str:
    k = key.lower()
    for name, words in (("four_eyes", ("four_eyes", "self_approv", "maker_checker")),
                        ("admin_approves", ("admin_approv", "admin_can")),
                        ("agents_decide", ("agent",)),
                        ("audit_events", ("audit",)),
                        ("sar_visibility", ("sar_visib", "sar_public"))):
        if any(w in k for w in words):
            return f" ({FROZEN_RULES[name]})"
    return ""


def _chains(matrix: Any):
    """Every approver chain in a limits matrix, with its path."""
    if isinstance(matrix, dict):
        for kind, rows in matrix.items():
            for i, row in enumerate(rows if isinstance(rows, list) else [rows]):
                if isinstance(row, dict):
                    for band in BANDS:
                        if band in row:
                            yield f"{kind}[{i}].{band}" if isinstance(rows, list) \
                                else f"{kind}.{band}", row[band]


def validate_values(cfg: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """What only this pack knows about a value (the frozen rules included)."""
    errors: list[str] = []
    rules, limits, fields = cfg["rules"], cfg["limits"], cfg["fields"]
    bands = rules["scoring_bands"]
    try:
        if not 0 < bands["low"] < bands["medium"] < bands["high"] <= 100:
            errors.append("rules.scoring_bands: low < medium < high, within 0..100")
    except (KeyError, TypeError):
        errors.append("rules.scoring_bands: needs numeric low, medium and high")
    weights = rules["scoring_weights"]
    if not isinstance(weights, dict) or abs(sum(float(v) for v in weights.values()) - 1) > 1e-6:
        errors.append("rules.scoring_weights: the weights must sum to 1")
    types = set(fields["alert_types"])
    seen: set[str] = set()
    for i, q in enumerate(rules["queues"]):
        where = f"rules.queues[{i}]"
        if not isinstance(q, dict) or not q.get("id") or not q.get("name"):
            errors.append(f"{where}: a queue needs an id and a name")
            continue
        if q["id"] in seen or q["id"] in (UNROUTED_QUEUE["id"], MLRO_QUEUE_ID):
            errors.append(f"{where}.id: '{q['id']}' is a duplicate or reserved queue id")
        seen.add(q["id"])
        for t in q.get("alert_types") or []:
            if t not in types:
                errors.append(f"{where}.alert_types: '{t}' is not a declared alert type")
        rule = q.get("rule") or {}
        if not isinstance(rule, dict) or set(rule) - {"band_in", "segment_in", "type_in"}:
            errors.append(f"{where}.rule: a rule is a mapping of band_in / segment_in / type_in")
        for band, hours in (q.get("sla_hours") or {}).items():
            if band not in BANDS or not (hours is None or (_type_ok("number", hours)
                                                           and hours > 0)):
                errors.append(f"{where}.sla_hours.{band}: a positive number of hours or null")
        if q.get("assignment", "pull") not in ("pull", "round_robin"):
            errors.append(f"{where}.assignment: pull or round_robin")
    for band in BANDS:
        if not isinstance(limits["fp_close_requires_checker"].get(band, True), bool):
            errors.append(f"limits.fp_close_requires_checker.{band}: a boolean")
    for path, chain in _chains(limits["matrix"]):
        if not isinstance(chain, list):
            errors.append(f"limits.matrix.{path}: an approver chain is a list of roles")
            continue
        for role in chain:
            if role == "admin":
                errors.append(f"limits.matrix.{path}: {FROZEN_RULES['admin_approves']}")
            elif role not in ("checker", "mlro"):
                errors.append(f"limits.matrix.{path}: '{role}' cannot approve "
                              "(checker or mlro)")
    for kind in ("sar_filing", "reopen"):
        for path, chain in _chains({kind: limits["matrix"].get(kind, {})}):
            if chain != ["mlro"]:
                errors.append(f"limits.matrix.{path}: {kind} is always the MLRO's decision")
    if "sar_filed" not in fields["case_outcomes"]:
        errors.append("fields.case_outcomes: sar_filed cannot be removed")
    for section in ("alert_fields", "case_fields"):
        keys: set[str] = set()
        for i, f in enumerate(fields[section]):
            where = f"fields.{section}[{i}]"
            if not isinstance(f, dict) or not f.get("key"):
                errors.append(f"{where}: a custom field needs a key")
                continue
            if f.get("data_class") not in DATA_CLASSES:
                errors.append(f"{where}.data_class: required, one of P, C, I")
            if f.get("type", "string") not in ("string", "number", "integer", "boolean",
                                               "date", "enum"):
                errors.append(f"{where}.type: string, number, integer, boolean, date or enum")
            if f["key"] in keys:
                errors.append(f"{where}.key: duplicate '{f['key']}'")
            keys.add(f["key"])
            applies = f.get("applies_to_types")
            if applies is not None and not set(applies) <= types:
                errors.append(f"{where}.applies_to_types: undeclared alert type")
    retention = rules["retention"]
    for key in ("alert_closed_fp_years", "case_years", "sar_years"):
        years = retention.get(key, RETENTION_FLOOR_YEARS)
        if not _type_ok("number", years) or years < 0:
            errors.append(f"rules.retention.{key}: a number of years")
        elif years < RETENTION_FLOOR_YEARS and not rules["retention_override_reason"].strip():
            errors.append(f"rules.retention.{key}: {FROZEN_RULES['retention_floor']}")
    if not 0 <= rules["screening_linked_party_depth"] <= 2:
        errors.append("rules.screening_linked_party_depth: 0, 1 or 2")
    if not 1 <= rules["sla_warn_at_pct"] <= 99:
        errors.append("rules.sla_warn_at_pct: between 1 and 99")
    for p in PRIORITIES:
        if not _type_ok("integer", rules["case_sla_days"].get(p)):
            errors.append(f"rules.case_sla_days.{p}: an integer number of days")
    for i, src in enumerate(cfg["integrations"]["ingest_sources"]):
        if not isinstance(src, dict) or src.get("kind") not in ("sftp", "folder", "rest"):
            errors.append(f"integrations.ingest_sources[{i}].kind: sftp, folder or rest")
    return errors


@dataclass(frozen=True)
class PackConfig:
    """The effective configuration, with typed accessors the domain code reads."""
    values: dict[str, dict[str, Any]] = field(default_factory=defaults)
    version: str = "defaults"

    @classmethod
    def from_overlay(cls, overlay: Optional[Mapping[str, Any]] = None,
                     version: str = "defaults") -> "PackConfig":
        return cls(values=merge(overlay), version=version)

    def get(self, section: str, key: str) -> Any:
        return self.values[section][key]

    @property
    def queues(self) -> list[dict[str, Any]]:
        return list(self.values["rules"]["queues"])

    def queue(self, queue_id: str) -> Optional[dict[str, Any]]:
        if queue_id == UNROUTED_QUEUE["id"]:
            return UNROUTED_QUEUE
        return next((q for q in self.queues if q["id"] == queue_id), None)

    def roles_for_groups(self, groups: list[str]) -> frozenset[str]:
        """SSO groups -> case roles (roles.<role>_sso_groups)."""
        roles = self.values["roles"]
        return frozenset(r for r in ROLES
                         if set(groups) & set(roles.get(f"{r}_sso_groups") or []))

    def fp_close_requires_checker(self, band: str) -> bool:
        return bool(self.values["limits"]["fp_close_requires_checker"].get(band, True))

    def reason_codes(self, applies_to: str) -> set[str]:
        return {r["code"] for r in self.values["fields"]["alert_reason_codes"]
                if applies_to in (r.get("applies_to") or ["alert", "case"])}

    def custom_fields(self, entity: str, alert_type: Optional[str] = None) -> list[dict]:
        out = []
        for f in self.values["fields"][f"{entity}_fields"]:
            applies = f.get("applies_to_types")
            if applies is None or alert_type is None or alert_type in applies:
                out.append(f)
        return out


__all__ = ["ALERT_TYPES", "BANDS", "CASE_OUTCOMES", "CASE_TYPES", "ConfigError",
           "DATA_CLASSES", "FROZEN_RULES", "MLRO_QUEUE_ID", "OVERLAY_KEYS", "PRIORITIES",
           "PackConfig", "ROLES", "UNROUTED_QUEUE", "defaults", "merge", "overlay_schema",
           "validate_values"]
