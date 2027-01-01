"""The disputes service: every operation the API offers, each one unit of work.

Each call resolves the actor from the directory, authorizes the move (domain.authorize),
checks the state machine (domain.check_move), does the work, and appends its audit event — all
inside one store transaction, so a refusal part-way leaves nothing behind.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
from datetime import datetime
from typing import Any, Callable, Optional

from . import approvals as limits
from . import clock, sla, status
from .auth import resolve
from .config import Settings
from .domain import (
    CLOSED_STATES,
    EVIDENCE_KINDS,
    OPEN_STATES,
    PAYMENT_KINDS,
    Actor,
    DisputeError,
    allowed_actions,
    authorize,
    check_move,
)
from .network import CardNetwork, CoreBanking
from .payments import PaymentsRail

SYSTEM_MAKER = "system:policy"
MAX_EVIDENCE_BYTES = 5 * 1024 * 1024
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def _access_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))


def _bad(message: str, code: str = "bad_request", status_code: int = 422) -> DisputeError:
    return DisputeError(message, code=code, status=status_code)


class DisputeService:
    def __init__(self, store: Any, settings: Settings, *,
                 code_factory: Callable[[], str] = _access_code):
        self.store = store
        self.settings = settings
        self.code_factory = code_factory

    # ---- plumbing -------------------------------------------------------------------------
    def _now(self, tx: Any) -> datetime:
        return clock.now(tx, self.settings.sandbox)

    def _load(self, tx: Any, dispute_id: str) -> dict[str, Any]:
        found = tx.get("dispute", dispute_id)
        if found is None:
            raise DisputeError(f"no dispute {dispute_id}", code="not_found", status=404)
        return found

    def _audit(self, tx: Any, actor: Actor, action: str, now: datetime, *,
               dispute: Optional[dict[str, Any]] = None, from_state: Optional[str] = None,
               detail: Optional[dict[str, Any]] = None, actor_id: Optional[str] = None) -> None:
        tx.append_audit({
            "at": sla.iso(now), "actor_id": actor_id or actor.id,
            "actor_kind": "system" if actor_id == SYSTEM_MAKER else actor.kind,
            "actor_roles": [] if actor_id == SYSTEM_MAKER else list(actor.roles),
            "action": action, "dispute_id": dispute["id"] if dispute else None,
            "from_state": from_state, "to_state": dispute["state"] if dispute else None,
            "detail": detail or {},
        })

    def _move(self, dispute: dict[str, Any], to: Optional[str], action: str, actor: Actor,
              now: datetime) -> Optional[str]:
        before = dispute["state"]
        if to and to != before:
            dispute["state"] = to
            dispute.setdefault("history", []).append(
                {"at": sla.iso(now), "from": before, "to": to, "action": action,
                 "actor_id": actor.id})
        dispute["updated_at"] = sla.iso(now)
        return before

    @staticmethod
    def _may_read(actor: Actor, dispute: dict[str, Any]) -> None:
        """Staff read through their role; a customer reads only their own dispute."""
        if "customer" in actor.roles:
            if dispute.get("customer_id") != actor.customer_id:
                raise DisputeError("not found", code="not_found", status=404)
            return
        authorize(actor, "read")

    def view(self, dispute: dict[str, Any], now: datetime, actor: Actor) -> dict[str, Any]:
        out = {k: v for k, v in dispute.items() if k != "portal"}
        out["sla_status"] = sla.evaluate(dispute, now, self.settings)
        out["allowed_actions"] = [a for a in allowed_actions(dispute["state"]) if actor.has(a)]
        return out

    # ---- reference data --------------------------------------------------------------------
    def reason_codes(self, user_id: str) -> list[dict[str, Any]]:
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
        codes = CardNetwork(self.settings).reason_codes()
        if "customer" in actor.roles and self.settings.customer_reason_codes:
            codes = [c for c in codes if c["code"] in self.settings.customer_reason_codes]
        return codes

    def customers(self, user_id: str) -> list[dict[str, Any]]:
        """Cardholders a rep can raise a dispute for (staff only)."""
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            authorize(actor, "intake")
            if "customer" in actor.roles:
                raise DisputeError("not found", code="not_found", status=404)
        return [{"id": c["id"], "name": c["name"]}
                for c in CoreBanking(self.settings).customers()]

    def disputable_transactions(self, user_id: str, customer_id: str) -> list[dict[str, Any]]:
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            authorize(actor, "intake")
            if "customer" in actor.roles and actor.customer_id != customer_id:
                raise DisputeError("not found", code="not_found", status=404)
            now = self._now(tx)
            open_txns = {d["transaction"]["id"] for d in tx.list("dispute")
                         if d["state"] in OPEN_STATES}
        network = CardNetwork(self.settings)
        windows = {c["code"]: c["chargeback_days"] for c in network.reason_codes()}
        rows = []
        for txn in CoreBanking(self.settings).disputable_transactions(customer_id):
            age = (now.date() - sla.parse_ts(txn["posted_at"]).date()).days
            rows.append(dict(txn, age_days=age, already_disputed=txn["id"] in open_txns,
                             open_reason_codes=sorted(c for c, d in windows.items()
                                                      if age <= d)))
        return rows

    # ---- intake -----------------------------------------------------------------------------
    def intake(self, user_id: str, body: dict[str, Any]) -> dict[str, Any]:
        network, core = CardNetwork(self.settings), CoreBanking(self.settings)
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            authorize(actor, "intake")
            now = self._now(tx)
            customer_id = actor.customer_id if "customer" in actor.roles else body.get(
                "customer_id")
            if not customer_id:
                raise _bad("customer_id is required")
            customer = core.customer(customer_id)
            txn = core.transaction(str(body.get("transaction_id") or ""))
            account = next((a for a in core.accounts(customer_id)
                            if a["id"] == txn["account_id"]), None)
            if account is None:
                raise DisputeError("not found", code="not_found", status=404)
            if txn["direction"] != "debit" or txn["channel"] != "card":
                raise _bad("only a card payment (a card debit) can be disputed",
                           code="not_disputable")
            code = str(body.get("reason_code") or "")
            reason = network.reason(code)
            if ("customer" in actor.roles and self.settings.customer_reason_codes
                    and code not in self.settings.customer_reason_codes):
                raise _bad(f"reason {code} is not offered on the customer form",
                           code="reason_not_offered")
            posted = sla.parse_ts(txn["posted_at"]).date()
            if (now.date() - posted).days > reason["chargeback_days"]:
                raise _bad(f"the {reason['chargeback_days']}-day window to dispute this "
                           f"payment for reason {code} has closed",
                           code="outside_chargeback_window")
            if any(d["transaction"]["id"] == txn["id"] and d["state"] in OPEN_STATES
                   for d in tx.list("dispute")):
                raise DisputeError("this payment already has an open dispute",
                                   code="duplicate", status=409)
            description = str(body.get("description") or "").strip()
            if not description:
                raise _bad("describe what went wrong (description)")
            fields = self._extra_fields(body.get("fields") or {})
            number = tx.next_number(f"dispute-{now.year}")
            access_code = self.code_factory()
            dispute: dict[str, Any] = {
                "id": f"DSP-{now.year}-{number:05d}",
                "state": "submitted",
                "channel": "customer" if "customer" in actor.roles else "agent",
                "customer_id": customer_id,
                "customer_name": customer["name"],
                "account_id": account["id"],
                "transaction": {k: txn[k] for k in ("id", "account_id", "posted_at",
                                                    "amount_minor", "currency",
                                                    "counterparty", "reference")},
                "reason_code": code,
                "reason": {k: reason[k] for k in ("label", "category", "chargeback_days",
                                                  "representment_days")},
                "description": description,
                "fields": fields,
                "evidence": [], "notes": [], "approvals": [], "payments": [],
                "network": None, "assignee_id": None, "outcome": None,
                "provisional_credit": {"status": "not_offered", "amount_minor": 0,
                                       "currency": txn["currency"], "payment": None},
                "flags": [],
                "history": [],
                "submitted_at": sla.iso(now), "updated_at": sla.iso(now),
                "created_by": actor.id,
                "portal": {"code_hash": status.hash_code(access_code)},
                "synthetic": True,
            }
            dispute["sla"] = sla.clocks_for(dispute, self.settings, reason["chargeback_days"])
            self._audit(tx, actor, "dispute.submitted", now, dispute=dispute,
                        detail={"channel": dispute["channel"], "reason_code": code,
                                "amount_minor": txn["amount_minor"],
                                "currency": txn["currency"]})
            wants_credit = body.get("provisional_credit", True) is not False
            usd = limits.amount_usd(txn["amount_minor"], txn["currency"], self.settings)
            if (self.settings.offer_provisional_credit and wants_credit
                    and usd <= self.settings.max_provisional_credit_usd
                    and limits.required_role(usd, self.settings)):
                self._propose(tx, dispute, "provisional_credit", txn["amount_minor"], actor,
                              now, reason="provisional credit while the dispute is worked",
                              maker_id=SYSTEM_MAKER)
            else:
                sla.mark_not_applicable(dispute, "provisional_credit")
            dispute = tx.put("dispute", dispute)
            return {"dispute": self.view(dispute, now, actor), "access_code": access_code}

    def _extra_fields(self, values: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(values, dict):
            raise _bad("fields is a mapping of field key -> value")
        declared = {f.get("key"): f for f in self.settings.intake_extra_fields}
        out: dict[str, Any] = {}
        for key, value in values.items():
            if key not in declared:
                raise _bad(f"field {key} is not on this bank's intake form",
                           code="unknown_field")
            out[key] = str(value)
        missing = [k for k, f in declared.items() if f.get("required") and not out.get(k)]
        if missing:
            raise _bad("required field(s) missing: " + ", ".join(missing),
                       code="missing_field")
        return out

    # ---- reads ------------------------------------------------------------------------------
    def list(self, user_id: str, *, state: Optional[str] = None, sla_status: Optional[str] = None,
             mine: bool = False) -> list[dict[str, Any]]:
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            now = self._now(tx)
            if "customer" in actor.roles:
                rows = [d for d in tx.list("dispute") if d["customer_id"] == actor.customer_id]
            else:
                authorize(actor, "read")
                rows = tx.list("dispute")
        out = []
        for d in rows:
            if state == "open" and d["state"] not in OPEN_STATES:
                continue
            if state and state != "open" and d["state"] != state:
                continue
            if mine and d.get("assignee_id") != actor.id:
                continue
            v = self.view(d, now, actor)
            if sla_status and v["sla_status"]["status"] != sla_status:
                continue
            out.append(v)
        order = {"breached": 0, "at_risk": 1, "on_track": 2, "met": 3, "n/a": 4}

        def next_due(v: dict[str, Any]) -> str:
            dues = [c["due"] for c in v["sla_status"]["clocks"]
                    if c["due"] and c["status"] in ("on_track", "at_risk", "breached")]
            return min(dues) if dues else "9999"

        out.sort(key=lambda v: (v["state"] in CLOSED_STATES,
                                order[v["sla_status"]["status"]], next_due(v), v["id"]))
        return out

    def get(self, user_id: str, dispute_id: str) -> dict[str, Any]:
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            dispute = self._load(tx, dispute_id)
            self._may_read(actor, dispute)
            now = self._now(tx)
            view = self.view(dispute, now, actor)
            view["approval_items"] = [tx.get("approval", a) for a in dispute["approvals"]]
            return view

    # ---- case work ---------------------------------------------------------------------------
    def _act(self, user_id: str, dispute_id: str, action: str,
             work: Callable[[Any, Actor, dict[str, Any], datetime], Optional[str]],
             ) -> dict[str, Any]:
        """The one shape of every case move: resolve, authorize, check the move, work, audit."""
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            dispute = self._load(tx, dispute_id)
            authorize(actor, action, dispute)
            target = check_move(dispute, action)
            now = self._now(tx)
            before = dispute["state"]
            detail: dict[str, Any] = {}
            dispute["_detail"] = detail
            moved = work(tx, actor, dispute, now) or target
            dispute.pop("_detail", None)
            self._move(dispute, moved, action, actor, now)
            self._audit(tx, actor, f"dispute.{action}", now, dispute=dispute,
                        from_state=before, detail=detail)
            dispute = tx.put("dispute", dispute)
            return self.view(dispute, now, actor)

    def claim(self, user_id: str, dispute_id: str, assignee_id: Optional[str] = None
              ) -> dict[str, Any]:
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> None:
            target = assignee_id or actor.id
            if target != actor.id and not ({"supervisor", "manager"} & set(actor.roles)):
                raise DisputeError("only a supervisor or manager assigns work to someone else",
                                   code="forbidden", status=403)
            user = tx.get("user", target)
            if user is None or not ({"analyst", "supervisor", "manager"}
                                    & set(user.get("roles") or ())):
                raise _bad(f"{target} cannot work disputes", code="bad_assignee")
            d["assignee_id"] = target
            d["_detail"]["assignee_id"] = target
            sla.mark_met(d, "acknowledge", now)
        return self._act(user_id, dispute_id, "claim", work)

    def add_evidence(self, user_id: str, dispute_id: str, body: dict[str, Any]
                     ) -> dict[str, Any]:
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> None:
            kind = str(body.get("kind") or "")
            if kind not in EVIDENCE_KINDS:
                raise _bad(f"kind is one of {', '.join(EVIDENCE_KINDS)}")
            title = str(body.get("title") or "").strip()
            if not title:
                raise _bad("title is required")
            content = b""
            if body.get("content_base64"):
                try:
                    content = base64.b64decode(str(body["content_base64"]), validate=True)
                except (binascii.Error, ValueError):
                    raise _bad("content_base64 is not valid base64") from None
            if len(content) > MAX_EVIDENCE_BYTES:
                raise _bad("a file is at most 5 MB", code="too_large")
            item = {
                "id": f"EVD-{tx.next_number('evidence'):06d}", "kind": kind, "title": title,
                "description": str(body.get("description") or ""),
                "filename": str(body.get("filename") or "") or None,
                "size": len(content), "sha256": hashlib.sha256(content).hexdigest()
                if content else None,
                "data_class": "confidential", "added_by": actor.id,
                "added_by_kind": actor.kind, "source": "customer"
                if "customer" in actor.roles else "bank", "at": sla.iso(now),
            }
            if content:
                tx.put_blob(item["id"], d["id"], item["sha256"], content)
            d["evidence"].append(item)
            d["_detail"].update({"evidence_id": item["id"], "kind": kind,
                                 "sha256": item["sha256"]})
        return self._act(user_id, dispute_id, "add_evidence", work)

    def add_note(self, user_id: str, dispute_id: str, body: dict[str, Any]) -> dict[str, Any]:
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> None:
            text = str(body.get("text") or "").strip()
            if not text:
                raise _bad("text is required")
            d["notes"].append({"id": f"NTE-{tx.next_number('note'):06d}", "text": text,
                               "author_id": actor.id, "author_kind": actor.kind,
                               "at": sla.iso(now)})
            d["_detail"]["author_kind"] = actor.kind
        return self._act(user_id, dispute_id, "add_note", work)

    def file_chargeback(self, user_id: str, dispute_id: str) -> dict[str, Any]:
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> None:
            bank_evidence = [e for e in d["evidence"] if e["kind"] != "merchant_response"]
            need = self.settings.evidence_required_to_file
            if len(bank_evidence) < need:
                raise DisputeError(f"attach at least {need} piece(s) of evidence before "
                                   "filing", code="evidence_required", status=409)
            due = sla.parse_ts(d["sla"]["file_chargeback"]["due"])
            if now > due:
                raise DisputeError("the card network's chargeback window has closed",
                                   code="deadline_passed", status=409)
            opened = CardNetwork(self.settings).open(d, now.date().isoformat())
            d["network"] = {"id": opened["id"], "status": opened["status"],
                            "opened_on": opened["opened_on"],
                            "representment_due": opened["representment_due"],
                            "representment": None, "outcome": None,
                            "evidence_ids": [e["id"] for e in bank_evidence]}
            sla.mark_met(d, "file_chargeback", now)
            sla.start_clock(d, "representment", now, sla.end_of(
                datetime.fromisoformat(opened["representment_due"]).date()))
            d["_detail"].update({"network_status": opened["status"],
                                 "representment_due": opened["representment_due"]})
        return self._act(user_id, dispute_id, "file_chargeback", work)

    def record_representment(self, user_id: str, dispute_id: str, body: dict[str, Any]
                             ) -> dict[str, Any]:
        """The merchant's answer arrives through the network (in the sandbox, the analyst
        records it, as the network would deliver it)."""
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> None:
            summary = str(body.get("evidence") or "").strip()
            if not summary:
                raise _bad("evidence: summarize what the merchant sent")
            answered = CardNetwork(self.settings).represent(d, now.date().isoformat(), summary)
            d["network"].update({"status": answered["status"],
                                 "representment": answered["representment"]})
            d["evidence"].append({
                "id": f"EVD-{tx.next_number('evidence'):06d}", "kind": "merchant_response",
                "title": "Merchant representment", "description": summary, "filename": None,
                "size": 0, "sha256": None, "data_class": "confidential",
                "added_by": actor.id, "added_by_kind": actor.kind, "source": "network",
                "at": sla.iso(now)})
            sla.mark_met(d, "representment", now)
            d["_detail"]["network_status"] = answered["status"]
        return self._act(user_id, dispute_id, "record_representment", work)

    def network_decision(self, user_id: str, dispute_id: str, body: dict[str, Any]
                         ) -> dict[str, Any]:
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> str:
            outcome = body.get("outcome")
            if d["state"] == "chargeback_filed" and outcome:
                raise _bad("with no representment the network decides by its deadline; "
                           "leave outcome out")
            decided = CardNetwork(self.settings).decide(d, now.date().isoformat(), outcome)
            d["network"].update({"status": decided["status"], "outcome": decided["outcome"]})
            won = decided["outcome"] == "issuer_won"
            d["outcome"] = "cardholder_won" if won else "merchant_won"
            sla.mark_met(d, "resolution", now)
            if d["sla"]["representment"].get("due") and not d["sla"]["representment"].get(
                    "met_at"):
                sla.mark_not_applicable(d, "representment")
            self._settle_credit(tx, d, actor, now, won=won)
            d["_detail"].update({"network_outcome": decided["outcome"]})
            return "closed_won" if won else "closed_lost"
        return self._act(user_id, dispute_id, "network_decision", work)

    def reject(self, user_id: str, dispute_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._close(user_id, dispute_id, "reject", body)

    def withdraw(self, user_id: str, dispute_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._close(user_id, dispute_id, "withdraw", body)

    def _close(self, user_id: str, dispute_id: str, action: str, body: dict[str, Any]
               ) -> dict[str, Any]:
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> None:
            reason = str(body.get("reason") or "").strip()
            if not reason:
                raise _bad("reason is required")
            d["close_reason"] = reason
            sla.mark_met(d, "resolution", now)
            for key in ("acknowledge", "file_chargeback", "representment"):
                sla.mark_not_applicable(d, key)
            self._settle_credit(tx, d, actor, now, won=False)
            d["_detail"]["reason"] = reason
        return self._act(user_id, dispute_id, action, work)

    def _settle_credit(self, tx: Any, d: dict[str, Any], actor: Actor, now: datetime, *,
                       won: bool) -> None:
        """What a closed dispute does to the cardholder's money. Nothing moves here: every
        movement is PROPOSED for a person to approve."""
        credit = d["provisional_credit"]
        pending = [tx.get("approval", a) for a in d["approvals"]]
        pending = [a for a in pending if a and a["status"] == "pending"]
        if won:
            if credit["status"] == "credited":
                credit["status"] = "final"
                sla.mark_met(d, "provisional_credit", now)
                self._audit(tx, actor, "credit.made_final", now, dispute=d,
                            detail={"payment_id": credit["payment"]["id"]})
            elif not any(a["kind"] in ("provisional_credit", "refund") for a in pending):
                self._propose(tx, d, "refund", d["transaction"]["amount_minor"], actor, now,
                              reason="the cardholder won the dispute",
                              maker_id=SYSTEM_MAKER)
            return
        for approval in pending:
            if approval["kind"] in ("provisional_credit", "refund"):
                approval.update(status="cancelled", decided_at=sla.iso(now),
                                comment="the dispute closed against the cardholder")
                tx.put("approval", approval)
                self._audit(tx, actor, "payment.cancelled", now, dispute=d,
                            detail={"approval_id": approval["id"]})
        if credit["status"] == "proposed":
            credit["status"] = "declined"
            sla.mark_not_applicable(d, "provisional_credit")
        if credit["status"] == "credited" and not any(a["kind"] == "reverse_credit"
                                                      for a in pending):
            self._propose(tx, d, "reverse_credit", credit["amount_minor"], actor, now,
                          reason="the dispute closed against the cardholder",
                          maker_id=SYSTEM_MAKER)

    # ---- money: propose, approve, reject ---------------------------------------------------
    def _propose(self, tx: Any, d: dict[str, Any], kind: str, amount_minor: int, actor: Actor,
                 now: datetime, *, reason: str, maker_id: Optional[str] = None
                 ) -> Optional[dict[str, Any]]:
        currency = d["transaction"]["currency"]
        usd = limits.amount_usd(amount_minor, currency, self.settings)
        role = limits.required_role(usd, self.settings)
        if role is None:
            if maker_id == SYSTEM_MAKER:        # policy proposals never fail the move they follow
                d["flags"].append({"flag": "payment_above_every_limit", "kind": kind,
                                   "at": sla.iso(now)})
                self._audit(tx, actor, "payment.escalation_needed", now, dispute=d,
                            detail={"kind": kind, "amount_usd": usd}, actor_id=SYSTEM_MAKER)
                return None
            limits.require_approvable(usd, self.settings)
        approval = {
            "id": f"APR-{tx.next_number('approval'):06d}", "dispute_id": d["id"],
            "kind": kind, "amount_minor": int(amount_minor), "currency": currency,
            "amount_usd": usd, "required_role": role, "maker_id": maker_id or actor.id,
            "reason": reason, "status": "pending", "created_at": sla.iso(now),
            "decided_by": None, "decided_at": None, "comment": None, "payment": None,
        }
        tx.put("approval", approval)
        d["approvals"].append(approval["id"])
        if kind == "provisional_credit":
            d["provisional_credit"].update(status="proposed", amount_minor=int(amount_minor))
        self._audit(tx, actor, "payment.proposed", now, dispute=d,
                    detail={"approval_id": approval["id"], "kind": kind,
                            "amount_minor": int(amount_minor), "currency": currency,
                            "amount_usd": usd, "required_role": role},
                    actor_id=maker_id if maker_id == SYSTEM_MAKER else None)
        return approval

    def propose_payment(self, user_id: str, dispute_id: str, body: dict[str, Any]
                        ) -> dict[str, Any]:
        def work(tx: Any, actor: Actor, d: dict[str, Any], now: datetime) -> None:
            kind = str(body.get("kind") or "")
            if kind not in PAYMENT_KINDS:
                raise _bad(f"kind is one of {', '.join(PAYMENT_KINDS)}")
            pending = [tx.get("approval", a) for a in d["approvals"]]
            if any(a and a["status"] == "pending" and a["kind"] == kind for a in pending):
                raise DisputeError(f"a {kind.replace('_', ' ')} is already waiting for "
                                   "approval", code="duplicate", status=409)
            credit = d["provisional_credit"]
            disputed = d["transaction"]["amount_minor"]
            if kind == "provisional_credit":
                if d["state"] not in OPEN_STATES:
                    raise _bad("a provisional credit is for an open dispute",
                               code="invalid_payment")
                if credit["status"] in ("credited", "final"):
                    raise _bad("a provisional credit is already on the account",
                               code="invalid_payment")
            if kind == "reverse_credit" and credit["status"] != "credited":
                raise _bad("there is no provisional credit on the account to reverse",
                           code="invalid_payment")
            if kind == "refund" and (d["state"] != "closed_won"
                                     or credit["status"] in ("credited", "final")
                                     or any(p["kind"] == "refund" for p in d["payments"])):
                raise _bad("a refund is for a won dispute with no credit paid yet",
                           code="invalid_payment")
            default = credit["amount_minor"] if kind == "reverse_credit" else disputed
            try:
                amount = int(body.get("amount_minor") or default)
            except (TypeError, ValueError):
                raise _bad("amount_minor is a whole number of minor units") from None
            if amount <= 0 or amount > disputed:
                raise _bad("the amount is above zero and at most the disputed amount",
                           code="invalid_amount")
            reason = str(body.get("reason") or "").strip()
            if not reason:
                raise _bad("reason is required")
            approval = self._propose(tx, d, kind, amount, actor, now, reason=reason)
            d["_detail"].update({"approval_id": approval["id"] if approval else None})
        return self._act(user_id, dispute_id, "propose_payment", work)

    def list_approvals(self, user_id: str, state: Optional[str] = "pending"
                       ) -> list[dict[str, Any]]:
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            authorize(actor, "read")
            rows = [a for a in tx.list("approval") if state in (None, "all")
                    or a["status"] == state]
            disputes = {d["id"]: d for d in tx.list("dispute")}
        mine = limits.actor_limit_usd(actor, self.settings)
        out = []
        for a in rows:
            d = disputes.get(a["dispute_id"]) or {}
            why_not = None
            if not actor.is_person:
                why_not = "agents never approve"
            elif a["maker_id"] == actor.id:
                why_not = "you made it (four eyes)"
            elif a["amount_usd"] > mine:
                why_not = f"above your limit ({mine:,.2f} USD)"
            elif not actor.has("approve"):
                why_not = "your role does not approve"
            out.append(dict(a, dispute_state=d.get("state"),
                            counterparty=(d.get("transaction") or {}).get("counterparty"),
                            customer_name=d.get("customer_name"),
                            can_approve=a["status"] == "pending" and why_not is None,
                            why_not=why_not if a["status"] == "pending" else None))
        out.sort(key=lambda a: (a["status"] != "pending", a["created_at"], a["id"]))
        return out

    def approve(self, user_id: str, approval_id: str, comment: str = "") -> dict[str, Any]:
        rail = PaymentsRail(self.settings)
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            authorize(actor, "approve")
            approval = tx.get("approval", approval_id)
            if approval is None:
                raise DisputeError(f"no approval {approval_id}", code="not_found", status=404)
            if approval["status"] != "pending":
                raise DisputeError(f"approval {approval_id} is {approval['status']}",
                                   code="invalid_transition", status=409)
            limits.check_checker(actor, approval, self.settings)
            d = self._load(tx, approval["dispute_id"])
            now = self._now(tx)
            on = now.date().isoformat()
            credit = d["provisional_credit"]
            if approval["kind"] == "reverse_credit":
                if credit["status"] != "credited":
                    raise DisputeError("there is no provisional credit to reverse",
                                       code="invalid_transition", status=409)
                payment = rail.reverse(original=credit["payment"], key=approval["id"], on=on,
                                       reason=f"{d['id']} reversal")
                credit["status"] = "reversed"
            else:
                payment = rail.credit(
                    account_id=d["account_id"], amount_minor=approval["amount_minor"],
                    currency=approval["currency"], kind=approval["kind"],
                    key=approval["id"], on=on, reference=d["id"])
                payment["idempotency_key"] = approval["id"]
                if approval["kind"] == "provisional_credit":
                    credit.update(status="final" if d["state"] == "closed_won" else "credited",
                                  payment=payment, amount_minor=approval["amount_minor"])
                    sla.mark_met(d, "provisional_credit", now)
            approval.update(status="executed", decided_by=actor.id, decided_at=sla.iso(now),
                            comment=comment or None,
                            payment={k: payment[k] for k in ("id", "status", "value_date",
                                                             "direction", "amount_minor",
                                                             "currency")})
            d["payments"].append({"approval_id": approval["id"], "kind": approval["kind"],
                                  **approval["payment"]})
            d["updated_at"] = sla.iso(now)
            tx.put("approval", approval)
            self._audit(tx, actor, "payment.approved", now, dispute=d,
                        detail={"approval_id": approval["id"], "kind": approval["kind"],
                                "amount_minor": approval["amount_minor"],
                                "currency": approval["currency"],
                                "maker_id": approval["maker_id"],
                                "payment_id": payment["id"]})
            tx.put("dispute", d)
            return approval

    def reject_approval(self, user_id: str, approval_id: str, comment: str) -> dict[str, Any]:
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            authorize(actor, "approve")
            approval = tx.get("approval", approval_id)
            if approval is None:
                raise DisputeError(f"no approval {approval_id}", code="not_found", status=404)
            if approval["status"] != "pending":
                raise DisputeError(f"approval {approval_id} is {approval['status']}",
                                   code="invalid_transition", status=409)
            if approval["maker_id"] == actor.id:
                raise DisputeError("four eyes: the maker cannot decide their own payment",
                                   code="maker_cannot_check", status=403)
            if not str(comment or "").strip():
                raise _bad("say why (comment)")
            d = self._load(tx, approval["dispute_id"])
            now = self._now(tx)
            approval.update(status="rejected", decided_by=actor.id, decided_at=sla.iso(now),
                            comment=comment)
            if approval["kind"] == "provisional_credit":
                d["provisional_credit"]["status"] = "declined"
                sla.mark_not_applicable(d, "provisional_credit")
            d["updated_at"] = sla.iso(now)
            tx.put("approval", approval)
            self._audit(tx, actor, "payment.rejected", now, dispute=d,
                        detail={"approval_id": approval["id"], "kind": approval["kind"]})
            tx.put("dispute", d)
            return approval

    # ---- audit, status, sandbox ---------------------------------------------------------------
    def audit_trail(self, user_id: str, dispute_id: Optional[str] = None
                    ) -> list[dict[str, Any]]:
        with self.store.unit() as tx:
            authorize(resolve(tx, user_id), "read")
            return tx.audit_events(dispute_id)

    def verify_audit(self, user_id: str) -> dict[str, Any]:
        from .audit import verify_chain

        with self.store.unit() as tx:
            authorize(resolve(tx, user_id), "read")
            return verify_chain(tx.audit_events())

    def attachment(self, user_id: str, evidence_id: str) -> dict[str, Any]:
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            blob = tx.get_blob(evidence_id)
            if blob is None:
                raise DisputeError("not found", code="not_found", status=404)
            d = self._load(tx, blob["dispute_id"])
            self._may_read(actor, d)
            return blob

    def customer_status(self, reference: str, code: Optional[str]) -> dict[str, Any]:
        with self.store.unit() as tx:
            d = tx.get("dispute", reference)
        if d is None or not status.code_matches(d, code):
            raise DisputeError("no dispute with that reference and code", code="not_found",
                               status=404)
        return status.project(d)

    def summary(self, user_id: str) -> dict[str, Any]:
        rows = self.list(user_id)
        out: dict[str, Any] = {"by_state": {}, "by_sla": {}, "open": 0}
        for r in rows:
            out["by_state"][r["state"]] = out["by_state"].get(r["state"], 0) + 1
            if r["state"] in OPEN_STATES:
                out["open"] += 1
                s = r["sla_status"]["status"]
                out["by_sla"][s] = out["by_sla"].get(s, 0) + 1
        out["pending_approvals"] = len(self.list_approvals(user_id))
        return out

    def get_clock(self, user_id: str) -> dict[str, Any]:
        with self.store.unit() as tx:
            resolve(tx, user_id)
            return {"now": sla.iso(self._now(tx)), "sandbox": self.settings.sandbox}

    def set_clock(self, user_id: str, value: str) -> dict[str, Any]:
        if not self.settings.sandbox:
            raise DisputeError("the clock moves only in the sandbox", code="not_sandbox",
                               status=409)
        with self.store.unit() as tx:
            actor = resolve(tx, user_id)
            authorize(actor, "sandbox_clock")
            before = sla.iso(self._now(tx))
            try:
                after = clock.set_now(tx, value)
            except ValueError:
                raise _bad("now is an ISO timestamp") from None
            self._audit(tx, actor, "sandbox.clock_moved", sla.parse_ts(after),
                        detail={"from": before, "to": after})
            return {"now": after, "sandbox": True}
