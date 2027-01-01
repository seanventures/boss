"""Approval limits by role, from the configuration overlay (SPEC §5.3, overlay `limits.*`).

The overlay shape is case-core's (`case_mgmt/config.py` OVERLAY_KEYS `limits`): `matrix` maps a
decision kind and a risk band to an APPROVER CHAIN, a list of tiers satisfied in order
(`["checker", "mlro"]` = a checker reviews, then the MLRO approves); `case_close` is a list of
exposure rows (the first whose `max_exposure` covers the exposure; `null` = no upper bound);
`users_max_exposure` gives a personal limit per user id or SSO group (the tightest wins); and
`fp_close_requires_checker` says by band whether an alert FP close needs a checker at all. This
module owns the ROUTING over it, and satisfies case-core's `ApprovalPolicy` protocol
(`required_chain`, `personal_limit`).

WHAT AN OVERLAY CAN NOT CHANGE (SPEC §9): the four-eyes rules are not keys, so no overlay can
turn them off, and a key that tries is refused by name; an empty chain (no checker) is legal only
for an alert FP close; SAR filing, SAR withdrawal and reopen are MLRO-only; and a chain names only
checker or mlro (an admin never approves). `validate_limits_overlay` returns every problem with
its reason, so the Customization Agent can explain the refusal.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional

from .model import Band, DecisionKind

TIER_RANK = {"none": 0, "checker": 1, "mlro": 2}
APPROVER_ROLES = ("checker", "mlro")
BANDS = tuple(b.value for b in Band)


def _all(chain: list[str]) -> dict[str, list[str]]:
    return {b: list(chain) for b in BANDS}


#: SPEC §5.3, the default matrix (equal to case-core's `_DEFAULT_LIMITS_MATRIX`).
DEFAULT_MATRIX: dict[str, Any] = {
    "alert_fp_close": {"low": [], "medium": ["checker"], "high": ["checker"], "critical": ["mlro"]},
    "case_close": [
        {"max_exposure": 10000, "low": ["checker"], "medium": ["checker"], "high": ["checker"],
         "critical": ["mlro"]},
        {"max_exposure": 250000, "low": ["checker"], "medium": ["checker"], "high": ["mlro"],
         "critical": ["mlro"]},
        {"max_exposure": None, **_all(["mlro"])},
    ],
    "risk_rating_change": {"low": ["checker"], "medium": ["checker"], "high": ["mlro"],
                           "critical": ["mlro"]},
    "exit_relationship": _all(["mlro"]),
    # a recommended SAR/STR: a checker reviews, then the MLRO approves (J1 step 7, AT-15)
    "sar_recommendation": _all(["checker", "mlro"]),
    "sar_filing": _all(["mlro"]),
    "sar_withdraw": _all(["mlro"]),
    "reopen": _all(["mlro"]),
}
#: SPEC §9 `alert.fp_close_requires_checker`: low false, others true.
DEFAULT_FP_REQUIRES_CHECKER = {"low": False, "medium": True, "high": True, "critical": True}
#: SPEC §5.3 "investigator plus mlro" for a critical FP close: who may be the maker, by band.
DEFAULT_FP_MAKER_ROLES = {"low": ("analyst", "investigator"), "medium": ("analyst", "investigator"),
                          "high": ("analyst", "investigator"), "critical": ("investigator",)}

#: Rows whose chain is fixed: always exactly the MLRO.
MLRO_ONLY_ROWS = ("sar_filing", "sar_withdraw", "reopen")
_FORBIDDEN_KEYS = {
    "four_eyes": "four-eyes cannot be turned off: a maker never approves their own decision",
    "allow_self_approval": "a maker never approves their own decision (four-eyes is not configurable)",
    "admin_can_approve": "an admin cannot approve anything (segregation of duties)",
    "agents_can_decide": "agent identities can never make an approval, filing or close (a human decides)",
    "narrative_editor_can_approve": "a narrative editor counts as a maker and cannot approve",
    "same_approver_multiple_tiers": "one person cannot approve two tiers of the same decision",
}
_KNOWN_KEYS = {"matrix", "users_max_exposure", "fp_close_requires_checker"}


class LimitsConfigError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _chain_errors(path: str, chain: Any, *, allow_empty: bool) -> list[str]:
    if not isinstance(chain, list):
        return [f"{path}: an approver chain is a list of roles (checker, mlro)"]
    out = []
    for role in chain:
        if role == "admin":
            out.append(f"{path}: an admin cannot approve anything (segregation of duties)")
        elif role not in APPROVER_ROLES:
            out.append(f"{path}: {role!r} cannot approve (checker or mlro)")
    if not chain and not allow_empty:
        out.append(f"{path}: an empty chain (no checker) is only allowed for an alert FP close; "
                   "every case decision needs a second person")
    return out


def _band_row_errors(path: str, row: Any, *, allow_empty: bool) -> list[str]:
    if not isinstance(row, Mapping):
        return [f"{path}: must map each band ({', '.join(BANDS)}) to an approver chain"]
    out = []
    for band in BANDS:
        if band not in row:
            out.append(f"{path}.{band}: missing")
        else:
            out += _chain_errors(f"{path}.{band}", row[band], allow_empty=allow_empty)
    return out


def validate_limits_overlay(limits: Mapping[str, Any]) -> list[str]:
    """Every problem with an overlay's `limits` section, at once (empty = valid)."""
    problems: list[str] = []
    for key in limits:
        if key in _FORBIDDEN_KEYS:
            problems.append(f"limits.{key}: {_FORBIDDEN_KEYS[key]}")
        elif key not in _KNOWN_KEYS:
            problems.append(f"limits.{key}: unknown key")
    matrix = limits.get("matrix") or {}
    if not isinstance(matrix, Mapping):
        return problems + ["limits.matrix: must be a mapping"]
    for key, rows in matrix.items():
        path = f"limits.matrix.{key}"
        if key not in DEFAULT_MATRIX:
            problems.append(f"{path}: unknown decision kind")
        elif key == "case_close":
            problems += _case_close_errors(rows)
        else:
            problems += _band_row_errors(path, rows, allow_empty=key == "alert_fp_close")
            if key in MLRO_ONLY_ROWS and isinstance(rows, Mapping) and any(
                    rows.get(b) != ["mlro"] for b in BANDS):
                problems.append(f"{path}: is always the MLRO's decision (not configurable)")
    fp_req = limits.get("fp_close_requires_checker")
    if fp_req is not None and (not isinstance(fp_req, Mapping) or any(
            b not in BANDS or not isinstance(v, bool) for b, v in fp_req.items())):
        problems.append("limits.fp_close_requires_checker: must map bands to true/false")
    users = limits.get("users_max_exposure") or {}
    if not isinstance(users, Mapping):
        problems.append("limits.users_max_exposure: must map a user id or SSO group to a limit")
    else:
        for who, entry in users.items():
            try:
                if _limit_value(entry) < 0:
                    raise InvalidOperation
            except (InvalidOperation, TypeError, ValueError):
                problems.append(f"limits.users_max_exposure.{who}: must be a number >= 0")
    return problems


def _case_close_errors(rows: Any) -> list[str]:
    if not isinstance(rows, list) or not rows:
        return ["limits.matrix.case_close: must be a non-empty list of exposure rows"]
    problems: list[str] = []
    last: Optional[Decimal] = None
    for i, row in enumerate(rows):
        path = f"limits.matrix.case_close[{i}]"
        problems += _band_row_errors(path, row, allow_empty=False)
        ceiling = row.get("max_exposure") if isinstance(row, Mapping) else None
        if ceiling is None:
            if i != len(rows) - 1:
                problems.append(f"{path}.max_exposure: only the last row is open-ended")
            continue
        try:
            c = Decimal(str(ceiling))
        except InvalidOperation:
            problems.append(f"{path}.max_exposure: not a number")
            continue
        if last is not None and c <= last:
            problems.append(f"{path}.max_exposure: ceilings must increase")
        last = c
    if isinstance(rows[-1], Mapping) and rows[-1].get("max_exposure") is not None:
        problems.append("limits.matrix.case_close: the last row must be open-ended "
                        "(max_exposure: null) so every exposure has an approver")
    return problems


def _limit_value(entry: Any) -> Decimal:
    value = entry.get("max_exposure") if isinstance(entry, Mapping) else entry
    if value is None or isinstance(value, bool):
        raise ValueError("no limit")
    return Decimal(str(value))


def approver_tier(actor: Any) -> str:
    """The highest approver role the actor holds, or 'none'."""
    roles = getattr(actor, "roles", frozenset())
    tiers = [r for r in APPROVER_ROLES if r in roles]
    return max(tiers, key=TIER_RANK.__getitem__) if tiers else "none"


def chain_tier(chain: tuple[str, ...] | list[str]) -> str:
    """The top tier of a chain ('none' for an empty one)."""
    return max(chain, key=TIER_RANK.__getitem__) if chain else "none"


@dataclass(frozen=True)
class LimitsPolicy:
    """The effective limits: pack defaults with the overlay's `limits` on top (validated)."""

    matrix: Mapping[str, Any]
    fp_requires_checker: Mapping[str, bool]
    fp_maker_roles: Mapping[str, tuple[str, ...]]
    user_limits: Mapping[str, Decimal]

    @classmethod
    def from_overlay(cls, limits: Optional[Mapping[str, Any]] = None) -> "LimitsPolicy":
        limits = dict(limits or {})
        problems = validate_limits_overlay(limits)
        if problems:
            raise LimitsConfigError(problems)
        matrix = copy.deepcopy(DEFAULT_MATRIX)
        matrix.update(copy.deepcopy(dict(limits.get("matrix") or {})))
        fp_req = dict(DEFAULT_FP_REQUIRES_CHECKER)
        fp_req.update(limits.get("fp_close_requires_checker") or {})
        users = {str(k): _limit_value(v) for k, v in (limits.get("users_max_exposure") or {}).items()}
        return cls(matrix=matrix, fp_requires_checker=fp_req,
                   fp_maker_roles=dict(DEFAULT_FP_MAKER_ROLES), user_limits=users)

    # -- which chain a decision needs (case-core's ApprovalPolicy.required_chain) ----------------

    def chain_for(self, kind: DecisionKind, band: Band, *, exposure: Decimal = Decimal(0),
                  outcome: Optional[str] = None) -> tuple[tuple[str, ...], str]:
        """(the approver chain, the rule applied — recorded on the decision and in the pack)."""
        b = band.value
        if kind is DecisionKind.FP_CLOSE:
            if not self.fp_requires_checker.get(b, True):
                return (), f"alert_fp_close.{b}: no checker (fp_close_requires_checker.{b}=false)"
            chain = tuple(self.matrix["alert_fp_close"][b]) or ("checker",)
            return chain, f"alert_fp_close.{b} = {list(chain)}"
        row_key = {DecisionKind.RISK_RATING_CHANGE: "risk_rating_change",
                   DecisionKind.SAR_FILING: "sar_filing", DecisionKind.SAR_WITHDRAW: "sar_withdraw",
                   DecisionKind.REOPEN: "reopen"}.get(kind)
        if kind is DecisionKind.CASE_OUTCOME:
            row_key = {"sar_filed": "sar_recommendation", "str_filed": "sar_recommendation",
                       "risk_rating_changed": "risk_rating_change",
                       "exit_relationship": "exit_relationship"}.get(outcome or "")
            if row_key is None:
                for i, row in enumerate(self.matrix["case_close"]):
                    ceiling = row.get("max_exposure")
                    if ceiling is None or exposure <= Decimal(str(ceiling)):
                        label = f"<= {ceiling}" if ceiling is not None else "no upper bound"
                        return tuple(row[b]), f"case_close[{i}] (exposure {label}).{b} = {row[b]}"
        if row_key is None:
            raise ValueError(f"no limits rule for {kind}")
        chain = tuple(self.matrix[row_key][b])
        return chain, f"{row_key}.{b} = {list(chain)}"

    def required_chain(self, kind: str, band: str, exposure: Decimal,
                       outcome: Optional[str] = None) -> list[str]:
        """case-core's `ApprovalPolicy` protocol (statemachine.py), over the same routing."""
        k = {"alert_fp_close": DecisionKind.FP_CLOSE}.get(kind) or DecisionKind(kind)
        return list(self.chain_for(k, Band(band), exposure=Decimal(str(exposure)),
                                   outcome=outcome)[0])

    def personal_limit(self, actor: Any) -> Optional[Decimal]:
        """The tightest `users_max_exposure` entry for the actor's id or any of its groups."""
        keys = (getattr(actor, "id", None), *sorted(getattr(actor, "groups", ()) or ()))
        found = [self.user_limits[k] for k in keys if k in self.user_limits]
        return min(found) if found else None
