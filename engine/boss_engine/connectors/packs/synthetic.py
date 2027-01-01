"""The ONE seeded synthetic-data generator the pack-connector mocks share (G12).

``SyntheticDataset(seed)`` builds, eagerly and deterministically, the world every mock answers
from: customers, accounts, transactions, insurance policies with endorsements and claims, a
sanctions/PEP watchlist, and alert payloads. Two datasets built from the same seed are equal,
byte for byte; a different seed gives a different world.

Hard rules:
  * CLEARLY SYNTHETIC: every person's surname comes from :data:`SURNAMES` (Testerman,
    Mockridge, ...), every email is under example.com/example.org, every company name carries
    "Example", and every record says ``"synthetic": true``.
  * IPs only from TEST-NET-1 (192.0.2.0/24, RFC 5737).
  * No credentials, no real names, no wall clock: dates are derived from a fixed epoch
    (2025-01-01) so the data never depends on when a test runs.
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from typing import Any

#: Fixed epoch all dates derive from. Never `now()`: determinism.
EPOCH = datetime(2025, 1, 1, tzinfo=timezone.utc)

FIRST_NAMES = (
    "Avery", "Blake", "Casey", "Dana", "Emery", "Finley", "Harper", "Indigo",
    "Jules", "Kai", "Lane", "Morgan", "Noor", "Oakley", "Parker", "Quinn",
    "Reese", "Sasha", "Tatum", "Umber", "Vesper", "Wren", "Xen", "Yael", "Zephyr",
)
#: Surnames that read as test data on sight.
SURNAMES = (
    "Testerman", "Mockridge", "Sampleton", "Fakenham", "Placeholder", "Specimen",
    "Dummyfield", "Exampleby", "Fixtureson", "Stubbins", "Syntheticus", "Mockworth",
)
COMPANY_WORDS = ("Blue", "Amber", "Cedar", "Delta", "Ember", "Fjord", "Granite", "Harbor")
COMPANY_KINDS = ("Widgets", "Logistics", "Holdings", "Trading", "Textiles", "Foods")
COUNTRIES = ("ZZ", "XA", "XB", "XC", "XD", "XE")        # user-assigned ISO codes: no real state
CURRENCIES = ("USD", "EUR", "GBP")
ACCOUNT_TYPES = ("checking", "savings", "credit_card")
TXN_CHANNELS = ("card", "transfer", "direct_debit", "atm", "wire")
POLICY_PRODUCTS = ("home", "motor", "travel", "term_life")
CLAIM_CAUSES = ("water_damage", "collision", "lost_luggage", "storm", "theft")
ALERT_KINDS = ("aml_structuring", "velocity", "sanctions_hit", "dormant_reactivated")


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


class SyntheticDataset:
    """One deterministic world per seed. Mocks read it; nothing mutates it."""

    def __init__(self, seed: int = 0, *, customers: int = 12):
        self.seed = int(seed)
        rng = random.Random(f"boss-packs-{self.seed}")
        self.customers: list[dict[str, Any]] = []
        self.accounts: list[dict[str, Any]] = []
        self.transactions: list[dict[str, Any]] = []
        self.policies: list[dict[str, Any]] = []
        self.claims: list[dict[str, Any]] = []
        self.watchlist: list[dict[str, Any]] = []
        self.alerts: list[dict[str, Any]] = []

        for i in range(customers):
            first = rng.choice(FIRST_NAMES)
            last = rng.choice(SURNAMES)
            cid = f"cus_{self.seed:04d}{i:04d}"
            self.customers.append({
                "id": cid,
                "name": f"{first} {last}",
                "email": f"{first.lower()}.{last.lower()}@example.com",
                "country": rng.choice(COUNTRIES),
                "date_of_birth": (date(1960, 1, 1)
                                  + timedelta(days=rng.randrange(0, 16000))).isoformat(),
                "risk_rating": rng.choice(("low", "low", "medium", "high")),
                "is_pep": rng.random() < 0.15,
                "last_login_ip": f"192.0.2.{rng.randrange(1, 255)}",
                "synthetic": True,
            })
            for a in range(rng.randrange(1, 4)):
                acc_id = f"acc_{self.seed:04d}{i:04d}{a}"
                currency = rng.choice(CURRENCIES)
                self.accounts.append({
                    "id": acc_id, "customer_id": cid,
                    "type": rng.choice(ACCOUNT_TYPES), "currency": currency,
                    "opened_at": _iso(EPOCH - timedelta(days=rng.randrange(30, 2000))),
                    "balance_minor": rng.randrange(-50_000, 5_000_000),
                    "synthetic": True,
                })
                for t in range(rng.randrange(3, 9)):
                    other = rng.choice(COMPANY_WORDS) + " " + rng.choice(COMPANY_KINDS)
                    self.transactions.append({
                        "id": f"txn_{self.seed:04d}{i:04d}{a}{t:02d}",
                        "account_id": acc_id, "currency": currency,
                        "posted_at": _iso(EPOCH + timedelta(days=rng.randrange(0, 90),
                                                            minutes=rng.randrange(0, 1440))),
                        "amount_minor": rng.randrange(50, 250_000),
                        "direction": rng.choice(("debit", "credit")),
                        "channel": rng.choice(TXN_CHANNELS),
                        "counterparty": f"{other} Example Ltd",
                        "reference": f"ref-{rng.randrange(10**7):07d}",
                        "synthetic": True,
                    })

        # Insurance: a policy for roughly half the customers; endorsements and claims on some.
        for i, customer in enumerate(self.customers):
            if rng.random() < 0.5:
                continue
            pid = f"pol_{self.seed:04d}{i:04d}"
            start = EPOCH - timedelta(days=rng.randrange(0, 700))
            endorsements = []
            for e in range(rng.randrange(0, 3)):
                endorsements.append({
                    "id": f"{pid}_end{e}",
                    "effective_at": _iso(start + timedelta(days=rng.randrange(10, 300))),
                    "change": rng.choice(("sum_insured_increase", "address_change",
                                          "add_named_driver", "excess_change")),
                    "premium_delta_minor": rng.randrange(-5_000, 25_000),
                    "synthetic": True,
                })
            self.policies.append({
                "id": pid, "customer_id": customer["id"],
                "holder_name": customer["name"],
                "product": rng.choice(POLICY_PRODUCTS),
                "status": rng.choice(("active", "active", "active", "lapsed")),
                "annual_premium_minor": rng.randrange(20_000, 300_000),
                "sum_insured_minor": rng.randrange(1_000_000, 100_000_000),
                "start_at": _iso(start), "end_at": _iso(start + timedelta(days=365)),
                "endorsements": endorsements,
                "synthetic": True,
            })
            if rng.random() < 0.4:
                self.claims.append({
                    "id": f"clm_{self.seed:04d}{i:04d}",
                    "policy_id": pid,
                    "opened_at": _iso(start + timedelta(days=rng.randrange(5, 350))),
                    "cause": rng.choice(CLAIM_CAUSES),
                    "amount_claimed_minor": rng.randrange(10_000, 2_000_000),
                    "status": rng.choice(("open", "open", "paid", "declined")),
                    "synthetic": True,
                })

        # Sanctions/PEP watchlist: standalone entries, plus aliases of a few customers so a
        # screen can hit. Every name is built from the synthetic pools.
        for w in range(10):
            first = rng.choice(FIRST_NAMES)
            last = rng.choice(SURNAMES)
            self.watchlist.append({
                "id": f"wl_{self.seed:04d}{w:03d}",
                "name": f"{first} {last}",
                "aliases": [f"{first[0]}. {last}"],
                "list": rng.choice(("SANCTIONS-EX", "PEP-EX")),
                "country": rng.choice(COUNTRIES),
                "kind": "person",
                "synthetic": True,
            })
        for w, customer in enumerate(self.customers):
            if customer["is_pep"]:
                self.watchlist.append({
                    "id": f"wl_{self.seed:04d}c{w:03d}",
                    "name": customer["name"],
                    "aliases": [],
                    "list": "PEP-EX",
                    "country": customer["country"],
                    "kind": "person",
                    "synthetic": True,
                })
        for w in range(4):
            word = rng.choice(COMPANY_WORDS)
            kind = rng.choice(COMPANY_KINDS)
            self.watchlist.append({
                "id": f"wl_{self.seed:04d}e{w:03d}",
                "name": f"{word} {kind} Example Ltd",
                "aliases": [f"{word} {kind}"],
                "list": "SANCTIONS-EX",
                "country": rng.choice(COUNTRIES),
                "kind": "entity",
                "synthetic": True,
            })

        # Alert payloads (what a monitoring system drops as files).
        for n in range(8):
            txn = rng.choice(self.transactions)
            self.alerts.append({
                "id": f"alert_{self.seed:04d}{n:03d}",
                "kind": rng.choice(ALERT_KINDS),
                "raised_at": _iso(EPOCH + timedelta(days=90, minutes=n * 17)),
                "account_id": txn["account_id"],
                "transaction_id": txn["id"],
                "source_ip": f"192.0.2.{rng.randrange(1, 255)}",
                "severity": rng.choice(("low", "medium", "high")),
                "synthetic": True,
            })

    # ---- lookups the mocks share -------------------------------------------------------------

    def customer(self, customer_id: str) -> dict[str, Any] | None:
        return next((c for c in self.customers if c["id"] == customer_id), None)

    def account(self, account_id: str) -> dict[str, Any] | None:
        return next((a for a in self.accounts if a["id"] == account_id), None)

    def transaction(self, transaction_id: str) -> dict[str, Any] | None:
        return next((t for t in self.transactions if t["id"] == transaction_id), None)

    def policy(self, policy_id: str) -> dict[str, Any] | None:
        return next((p for p in self.policies if p["id"] == policy_id), None)

    def claim(self, claim_id: str) -> dict[str, Any] | None:
        return next((c for c in self.claims if c["id"] == claim_id), None)


__all__ = ["EPOCH", "FIRST_NAMES", "SURNAMES", "SyntheticDataset"]
