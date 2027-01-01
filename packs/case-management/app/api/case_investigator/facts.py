"""The case facts the investigator reads: the case, its subject, accounts, transactions,
counterparties and notes.

STUB SEAM (case-core): the Customer / Account / Counterparty / Transaction / Case / Note models
and their tables belong to the case-core stream (SPEC §3.1). The investigator only READS them,
through :class:`CaseFacts`. :class:`SyntheticCaseFacts` answers from the Phase 1 seeded
synthetic bank (``boss_engine.connectors.packs.SyntheticDataset``) so the screening flow, the
graph and the assistant run end to end today; case-core's repository replaces it by implementing
the same protocol. Nothing here writes a case, and nothing here can move a case's state.

Amounts are decimal major units (the dataset's ``amount_minor`` / 100). Every record is
synthetic.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Optional, Protocol

_SLUG = re.compile(r"[^a-z0-9]+")


def counterparty_id_of(name: str) -> str:
    return "cp_" + _SLUG.sub("_", name.strip().lower()).strip("_")


@dataclass(frozen=True)
class Customer:
    customer_id: str
    display_name: str
    type: str
    country: str
    date_of_birth: Optional[str]
    kyc_risk_rating: str
    pep_status: str
    segment: str = "retail"


@dataclass(frozen=True)
class Account:
    account_id: str
    customer_id: str
    product: str
    currency: str
    opened_on: str


@dataclass(frozen=True)
class Counterparty:
    counterparty_id: str
    name: str
    country: str = "ZZ"
    #: A counterparty that is itself a customer of the bank (SPEC §3.1 ``is_customer``).
    customer_id: Optional[str] = None


@dataclass(frozen=True)
class Transaction:
    txn_id: str
    account_id: str
    booked_at: str
    amount: Decimal
    currency: str
    direction: str
    channel: str
    counterparty_id: str
    memo: str = ""


@dataclass(frozen=True)
class Note:
    note_id: str
    case_id: str
    body: str
    author: str
    visibility: str = "team"


@dataclass(frozen=True)
class Case:
    case_id: str
    case_type: str
    subject_customer_ids: tuple
    flagged_txn_ids: tuple = ()
    state: str = "investigating"
    owner_id: Optional[str] = None


class CaseFacts(Protocol):
    """Read-only access to one tenant's case facts (case-core implements it)."""

    def case(self, case_id: str) -> Optional[Case]: ...
    def customer(self, customer_id: str) -> Optional[Customer]: ...
    def accounts_of(self, customer_id: str) -> list[Account]: ...
    def account(self, account_id: str) -> Optional[Account]: ...
    def transactions_of(self, account_id: str) -> list[Transaction]: ...
    def transaction(self, txn_id: str) -> Optional[Transaction]: ...
    def counterparty(self, counterparty_id: str) -> Optional[Counterparty]: ...
    def transactions_with(self, counterparty_id: str) -> list[Transaction]: ...
    def notes_of(self, case_id: str) -> list[Note]: ...


@dataclass
class MemoryCaseFacts:
    """A plain in-memory :class:`CaseFacts`, filled by :class:`SyntheticCaseFacts` or a test."""

    cases: dict = field(default_factory=dict)
    customers: dict = field(default_factory=dict)
    accounts: dict = field(default_factory=dict)
    transactions: dict = field(default_factory=dict)
    counterparties: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)

    def case(self, case_id: str) -> Optional[Case]:
        return self.cases.get(case_id)

    def customer(self, customer_id: str) -> Optional[Customer]:
        return self.customers.get(customer_id)

    def accounts_of(self, customer_id: str) -> list[Account]:
        return sorted((a for a in self.accounts.values() if a.customer_id == customer_id),
                      key=lambda a: a.account_id)

    def account(self, account_id: str) -> Optional[Account]:
        return self.accounts.get(account_id)

    def transactions_of(self, account_id: str) -> list[Transaction]:
        return sorted((t for t in self.transactions.values() if t.account_id == account_id),
                      key=lambda t: (t.booked_at, t.txn_id))

    def transaction(self, txn_id: str) -> Optional[Transaction]:
        return self.transactions.get(txn_id)

    def counterparty(self, counterparty_id: str) -> Optional[Counterparty]:
        return self.counterparties.get(counterparty_id)

    def transactions_with(self, counterparty_id: str) -> list[Transaction]:
        return sorted((t for t in self.transactions.values()
                       if t.counterparty_id == counterparty_id),
                      key=lambda t: (t.booked_at, t.txn_id))

    def notes_of(self, case_id: str) -> list[Note]:
        return sorted((n for n in self.notes.values() if n.case_id == case_id),
                      key=lambda n: n.note_id)

    # -- filling (tests and the synthetic seed only; never the assistant) -----------------------
    def add_case(self, case: Case) -> Case:
        self.cases[case.case_id] = case
        return case

    def add_note(self, note: Note) -> Note:
        self.notes[note.note_id] = note
        return note

    def add_transaction(self, txn: Transaction) -> Transaction:
        self.transactions[txn.txn_id] = txn
        return txn


class SyntheticCaseFacts(MemoryCaseFacts):
    """The Phase 1 synthetic bank as case facts: every customer, account and transaction of
    ``SyntheticDataset(seed)``, with counterparties keyed by name. Cases are opened explicitly
    (:meth:`open_case`), the way case-core's promote would."""

    def __init__(self, seed: int = 42):
        super().__init__()
        from boss_engine.connectors.packs.synthetic import SyntheticDataset

        self.dataset = SyntheticDataset(seed)
        by_name = {c["name"]: c["id"] for c in self.dataset.customers}
        for c in self.dataset.customers:
            self.customers[c["id"]] = Customer(
                customer_id=c["id"], display_name=c["name"], type="individual",
                country=c["country"], date_of_birth=c["date_of_birth"],
                kyc_risk_rating=c["risk_rating"],
                pep_status="domestic" if c["is_pep"] else "none")
        for a in self.dataset.accounts:
            self.accounts[a["id"]] = Account(
                account_id=a["id"], customer_id=a["customer_id"], product=a["type"],
                currency=a["currency"], opened_on=a["opened_at"][:10])
        for t in self.dataset.transactions:
            cp_id = counterparty_id_of(t["counterparty"])
            if cp_id not in self.counterparties:
                self.counterparties[cp_id] = Counterparty(
                    counterparty_id=cp_id, name=t["counterparty"],
                    customer_id=by_name.get(t["counterparty"]))
            self.transactions[t["id"]] = Transaction(
                txn_id=t["id"], account_id=t["account_id"], booked_at=t["posted_at"],
                amount=(Decimal(t["amount_minor"]) / 100).quantize(Decimal("0.01")),
                currency=t["currency"], direction=t["direction"], channel=t["channel"],
                counterparty_id=cp_id, memo=t["reference"])
        self._seq = 0

    def open_case(self, customer_id: str, *, flagged: Iterable[str] = (),
                  case_type: str = "aml", owner_id: str = "investigator-1") -> Case:
        self._seq += 1
        case = Case(case_id=f"CASE-2026-{self._seq:04d}", case_type=case_type,
                    subject_customer_ids=(customer_id,), flagged_txn_ids=tuple(flagged),
                    owner_id=owner_id)
        return self.add_case(case)

    def subject_transactions(self, customer_id: str) -> list[Transaction]:
        out: list[Transaction] = []
        for a in self.accounts_of(customer_id):
            out.extend(self.transactions_of(a.account_id))
        return out


def case_or_404(facts: CaseFacts, case_id: str) -> Case:
    from .common import Refused

    case = facts.case(case_id)
    if case is None:
        raise Refused(f"no case {case_id}", 404, code="not_found")
    return case


def jsonable(value: Any) -> Any:
    """A dataclass record as plain JSON values (Decimal as a string, never a float)."""
    from dataclasses import asdict, is_dataclass

    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


__all__ = ["Account", "Case", "CaseFacts", "Counterparty", "Customer", "MemoryCaseFacts", "Note",
           "SyntheticCaseFacts", "Transaction", "case_or_404", "counterparty_id_of", "jsonable"]
