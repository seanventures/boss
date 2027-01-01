"""The claims pack's synthetic generator: staff, FNOL reports and documents, all clearly
synthetic, built from the framework's ONE seeded generator (SyntheticDataset) so the policies a
claim names are the ones the policy-admin mock answers. Same seed, same world.

Every generated claim goes through the real service (FNOL -> coverage -> rules -> triage), so
seeded data exercises the same code a customer's data does. The generator deliberately mixes
clean claims with ones that should trip a rule (early loss, late report, near the sum insured,
a lapsed policy, an uncovered cause, injury, several rules at once) so every queue has work on a fresh install."""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any

from boss_engine.connectors.packs import SyntheticDataset
from boss_engine.connectors.packs.synthetic import EPOCH, FIRST_NAMES, SURNAMES

from .coverage import COVERED_CAUSES
from .triage import iso, parse_ts

STAFF_LAYOUT = (("intake_agent", 2), ("adjuster", 3), ("senior_adjuster", 2),
                ("claims_manager", 1), ("claims_director", 1), ("siu_investigator", 1),
                ("auditor", 1))

#: The smallest files each accepted type can be, for generated "uploads".
SAMPLE_FILES = {
    "application/pdf": b"%PDF-1.4\n% synthetic claim document\n1 0 obj <<>> endobj\n%%EOF\n",
    "image/jpeg": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00synthetic-photo\xff\xd9",
    "image/png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRsynthetic",
}


def staff(seed: int = 42) -> list[dict[str, Any]]:
    rng = random.Random(f"claims-staff-{seed}")
    rows = []
    for role, count in STAFF_LAYOUT:
        for i in range(count):
            name = f"{rng.choice(FIRST_NAMES)} {rng.choice(SURNAMES)}"
            rows.append({"id": f"stf_{role}_{i + 1}", "name": name, "role": role,
                         "kind": "user", "email": f"{role}.{i + 1}@claims.example.com",
                         "active": True, "synthetic": True})
    rows.append({"id": "svc_ai_assessor", "name": "AI assessor (service identity)",
                 "role": "ai_assessor", "kind": "agent", "email": "", "active": True,
                 "synthetic": True})
    return rows


def sample_document(media_type: str = "application/pdf", salt: str = "") -> bytes:
    base = SAMPLE_FILES[media_type]
    return base + f"\n% {salt}\n".encode() if salt and media_type == "application/pdf" \
        else base + salt.encode()


def sandbox_date(dataset: SyntheticDataset) -> datetime:
    """The business date the sandbox runs on: the day (from the seeded book itself) with the
    most active policies in force, so a fresh install has live cover to claim against. The
    book's dates are fixed (no wall clock), so the sandbox's clock is shifted to this date
    (service clock offset, stored in the DB); a real policy-admin system runs on real time."""
    active = [p for p in dataset.policies if p["status"] == "active"]
    candidates = sorted({parse_ts(p["start_at"]) + timedelta(days=15) for p in active}) or [EPOCH]

    def in_force(day: datetime) -> int:
        return sum(1 for p in active if parse_ts(p["start_at"]) <= day <= parse_ts(p["end_at"]))

    best = max(candidates, key=lambda d: (in_force(d), -d.timestamp()))
    return best.replace(hour=12, minute=0, second=0, microsecond=0)


def fnol_reports(seed: int = 42, count: int = 12) -> list[dict[str, Any]]:
    """FNOL payloads over the seeded book of business, reported in the days before the sandbox
    date, with a spread of shapes so every rule and queue has work."""
    dataset = SyntheticDataset(seed)
    rng = random.Random(f"claims-fnol-{seed}")
    as_of = sandbox_date(dataset)
    live = sorted((p for p in dataset.policies if p["status"] == "active"
                   and parse_ts(p["start_at"]) <= as_of <= parse_ts(p["end_at"])),
                  key=lambda p: p["id"])
    lapsed = sorted((p for p in dataset.policies if p["status"] != "active"),
                    key=lambda p: p["id"])
    if not live:
        return []
    shapes = ("clean_small", "clean_standard", "early_loss", "late_report", "near_limit",
              "injury", "uncovered_cause", "lapsed", "siu_pattern")
    reports = []
    for i in range(count):
        shape = shapes[i % len(shapes)]
        if shape == "lapsed" and not lapsed:
            shape = "clean_standard"
        reported = as_of - timedelta(hours=1 + i * 2, minutes=rng.randrange(0, 50))
        if shape == "early_loss":
            policy = max(live, key=lambda p: (p["start_at"], p["id"]))
            loss = max(parse_ts(policy["start_at"]) + timedelta(days=2),
                       reported - timedelta(days=12))
        elif shape == "siu_pattern":
            # early in the cover, reported late, near the sum insured, a round figure: the
            # rules together cross the SIU threshold (each alone would not)
            old = [p for p in live if parse_ts(p["start_at"]) + timedelta(days=50) <= as_of]
            policy = (old or live)[0]
            loss = parse_ts(policy["start_at"]) + timedelta(days=5)
        elif shape == "lapsed":
            policy = rng.choice(lapsed)
            loss = reported - timedelta(days=rng.randrange(0, 3))
        else:
            delay = rng.randrange(40, 60) if shape == "late_report" else rng.randrange(0, 3)
            loss = reported - timedelta(days=delay)
            fits = [p for p in live if parse_ts(p["start_at"]) + timedelta(days=31) <= loss]
            policy = rng.choice(fits or live)
        loss = min(loss, reported)
        covered = COVERED_CAUSES[policy["product"]]
        cause = rng.choice(covered)
        if shape == "uncovered_cause":
            cause = next(c for cs in COVERED_CAUSES.values() for c in cs if c not in covered)
        sum_insured = int(policy["sum_insured_minor"])
        if shape == "clean_small":
            amount = rng.randrange(20_000, 150_000) + 37
        elif shape == "near_limit":
            amount = int(sum_insured * 0.95)
        elif shape == "siu_pattern":
            amount = (int(sum_insured * 0.98) // 100_000) * 100_000
            if amount < 0.9 * sum_insured:
                amount = int(sum_insured * 0.95)
        else:
            amount = min(rng.randrange(150_000, 2_500_000), sum_insured // 3) + 13
        holder = policy["holder_name"]
        first = holder.split(" ")[0].lower()
        reports.append({
            "shape": shape,
            "payload": {
                "policy_id": policy["id"], "channel": rng.choice(("agent", "phone", "portal")),
                "reported_at": iso(reported),
                "loss": {"date": loss.date().isoformat(), "cause": cause,
                         "description": f"Synthetic {cause.replace('_', ' ')} loss reported "
                                        f"for test purposes (case {i + 1}).",
                         "location": f"{rng.randrange(1, 99)} Example Street, Testville ZZ",
                         "injury": shape == "injury",
                         "police_reference": (f"PR-{rng.randrange(10**5):05d}"
                                              if cause == "theft" else ""),
                         "amount_claimed_minor": amount},
                "reporter": {"name": holder, "email": f"{first}.{i}@example.com",
                             "phone": f"+000 555 01{i:02d}", "relationship": "policyholder"},
                "payee": {"name": holder,
                          "account": f"ZZ00EXAMPLE{rng.randrange(10**4):04d}1111"},
            },
        })
    return reports


def seed_store(service, seed: int | None = None, count: int = 12) -> dict[str, Any]:
    """Load staff and `count` FNOL reports through the real service. Idempotent per store:
    a store that already holds staff is left alone. The seed is the policy-admin connector's
    own (`integrations.connector_seed`), so every generated claim names a policy it knows."""
    own = int(service.policy_admin.connector.seed)
    if seed is None:
        seed = own
    if seed != own:
        raise ValueError(f"seed {seed} differs from the policy-admin connector's seed {own}")
    if service.store.list("staff"):
        return {"seeded": False, "claims": len(service.store.list("claim"))}
    with service.store.transaction():
        for person in staff(seed):
            service.store.put("staff", person)
    intake = {"id": "stf_intake_agent_1", "kind": "user", "role": "intake_agent"}
    made = []
    clock = service.clock
    as_of = sandbox_date(SyntheticDataset(seed))
    service.clock = lambda: as_of
    for report in fnol_reports(seed, count):
        claim = service.submit_fnol(intake, report["payload"])
        made.append({"number": claim["number"], "shape": report["shape"],
                     "queue": claim["queue"]})
        service.add_document(intake, claim["id"], kind="photo", filename="damage.jpg",
                             content=sample_document("image/jpeg", claim["id"]),
                             declared_type="image/jpeg")
    service.clock = clock
    with service.store.transaction():
        service.store.put("setting", {"id": "sandbox_clock", "as_of": iso(as_of),
                                      "anchored_at": iso(clock())})
    return {"seeded": True, "claims": made, "sandbox_date": iso(as_of)}
