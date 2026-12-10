"""The collector: where installs' heartbeats and "Improve BOSS" batches land (collector mode).

docs/product/RUN_SCORECARDS.md ("Collector"). Part of BOSS itself, running on the configured host,
active only when an operator turns Collector mode on in Govern › Sharing; every route answers
404 otherwise. Unauthenticated by design (installs have no account), so everything that arrives
is bounded and validated before it is stored:

  * ≤ 256 KB compressed, ≤ 2 MB after a BOUNDED gunzip (a zip bomb stops at the cap);
  * schema version 1, validated by the same allow-list the client uses (unknown fields dropped);
  * 30 requests per IP per hour and 6 per install id per day, counted in the database for every
    API process (fixed windows: the hour, the UTC day). The IP is stored only as a keyed hash in
    its window's counter, which is deleted after the window;
  * idempotent per (install_id, day) for the heartbeat and per (install_id, batch day) for each
    batch: a repeat answers {"ok": true, "duplicate": true}.

Stored by the random install id only, kept 18 months, then rolled into monthly counts and deleted.
"""
from __future__ import annotations

import collections
import csv
import hashlib
import hmac
import io
import json
import time
import zlib
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import text

from . import improve_allowlist as allow

MAX_GZ = 256 * 1024
MAX_RAW = 2 * 1024 * 1024
IP_PER_HOUR = 30
INSTALL_PER_DAY = 6
RETENTION_DAYS = 548  # 18 months
DELETE_SKEW_S = 600


class CollectorError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def enabled(connection) -> bool:
    from .improve_boss import switches

    return bool(switches(connection)["collector"]["on"])


# ------------------------------------------------------------------------------------------
# Limits
# ------------------------------------------------------------------------------------------


class _Window:
    """A limit of `limit` per `seconds` per key, counted in the database for the whole install
    (shared_state.take_slot, BOSSAPP-1641): every API worker process shares one count, so N
    processes never let N x the limit through, and a restart forgets nothing. Fixed windows (the
    hour, the UTC day): the window is in the key. Keys are stored only as a keyed hash."""

    def __init__(self, name: str, limit: int, seconds: int):
        self.name, self.limit, self.seconds = name, limit, seconds

    def _key(self, key: str, now: float) -> str:
        try:
            from ..identity.authn_support import keyed_hash

            hashed = keyed_hash(f"collector:{self.name}", key)
        except Exception:  # noqa: BLE001 — no server key (a bare test): a plain digest
            hashed = hashlib.sha256(f"collector:{self.name}|{key}".encode()).hexdigest()
        return f"{_LIMIT_KEY}{self.name}:{hashed}:{int(now // self.seconds)}"

    def allow(self, key: str, now: Optional[float] = None, *, db: Any = None) -> bool:
        from .. import shared_state

        at = time.time() if now is None else now
        return shared_state.take_slot(self._key(key, at), self.limit,
                                      ttl=2 * self.seconds, db=db)

    def reset(self) -> None:
        from .. import shared_state

        shared_state.forget_prefix(f"{_LIMIT_KEY}{self.name}:")


_LIMIT_KEY = "improve_collector.limit:"
IP_LIMIT = _Window("ip", IP_PER_HOUR, 3600)
INSTALL_LIMIT = _Window("install", INSTALL_PER_DAY, 86400)
#: NEW install ids one address may introduce per day before the rest are marked suspicious and
#: kept out of every count (the proof card cannot be inflated by minting ids).
NEW_INSTALLS_PER_IP_DAY = 3
NEW_INSTALL_LIMIT = _Window("new_install", NEW_INSTALLS_PER_IP_DAY, 86400)


def ip_key(ip: str) -> str:
    """The bucket key for an address: a hash, held in memory for an hour, never stored."""
    return hashlib.sha256(("boss-collector|" + (ip or "")).encode()).hexdigest()[:24]


def unpack(body: bytes, content_encoding: Optional[str], *, cap_gz: int = MAX_GZ) -> Any:
    """Bounded: refuse big bodies, inflate at most MAX_RAW bytes, parse JSON."""
    if len(body) > cap_gz:
        raise CollectorError(413, "too_large")
    raw = body
    if (content_encoding or "").lower().strip() == "gzip" or body[:2] == b"\x1f\x8b":
        try:
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw = d.decompress(body, MAX_RAW + 1)
            if len(raw) > MAX_RAW or d.unconsumed_tail:
                raise CollectorError(413, "too_large_inflated")
        except zlib.error as error:
            raise CollectorError(400, "bad_gzip") from error
    elif len(raw) > MAX_RAW:
        raise CollectorError(413, "too_large")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise CollectorError(400, "bad_json") from error


def _today() -> date:
    return datetime.now(timezone.utc).date()


# ------------------------------------------------------------------------------------------
# Ingest, delete, share
# ------------------------------------------------------------------------------------------


def ingest(connection, payload: Any, *, ip: str = "") -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("v") != allow.SCHEMA_VERSION:
        raise CollectorError(422, "unsupported_version")
    clean, dropped = allow.sanitize(payload, allow.ENVELOPE)
    install_id, day_s = clean.get("install_id"), clean.get("day")
    if not install_id or not day_s:
        raise CollectorError(422, "invalid_envelope")
    day = date.fromisoformat(day_s)
    today = _today()
    if not today - timedelta(days=8) <= day <= today + timedelta(days=1):
        raise CollectorError(422, "day_out_of_range")
    if not IP_LIMIT.allow(ip_key(ip)):
        raise CollectorError(429, "rate_limited_ip")
    if not INSTALL_LIMIT.allow(install_id):
        raise CollectorError(429, "rate_limited_install")
    hb = clean.get("heartbeat") or {}
    batches = clean.get("batches") or []
    known = connection.execute(text("SELECT 1 FROM tm_installs WHERE install_id = :id"),
                               {"id": install_id}).scalar()
    # AN ID'S HASH IS ITS FIRST ONE, wherever it was first seen — a heartbeat or a shared run. A
    # later envelope with another hash is someone else claiming the id (re-check D): refused, so
    # it can neither register its own hash nor take over the id's delete.
    # An envelope with NO hash for an id that has one is refused the same way (re-check 4, item
    # 4): every BOSS client sends its hash, so a bare heartbeat is someone writing as this id.
    held = registered_hash(connection, install_id)
    offered = clean.get("secret_hash")
    if held and offered != held:
        raise CollectorError(409, "install_id_taken")
    suspicious = bool(not known and not NEW_INSTALL_LIMIT.allow(ip_key(ip)))
    ctx = (batches[-1].get("context") if batches else None) or {}
    connection.execute(text("""
        INSERT INTO tm_installs (install_id, secret_hash, first_seen_day, last_seen_day, version,
                                 edition, install_method, os, arch, improve_on, suspicious)
        VALUES (:id, :h, :d, :d, :v, :e, :m, :os, :arch, :imp, :sus)
        ON CONFLICT (install_id) DO UPDATE SET
          secret_hash = COALESCE(tm_installs.secret_hash, EXCLUDED.secret_hash),
          first_seen_day = LEAST(tm_installs.first_seen_day, EXCLUDED.first_seen_day),
          last_seen_day = GREATEST(tm_installs.last_seen_day, EXCLUDED.last_seen_day),
          version = COALESCE(EXCLUDED.version, tm_installs.version),
          edition = COALESCE(EXCLUDED.edition, tm_installs.edition),
          install_method = COALESCE(EXCLUDED.install_method, tm_installs.install_method),
          os = COALESCE(EXCLUDED.os, tm_installs.os),
          arch = COALESCE(EXCLUDED.arch, tm_installs.arch),
          improve_on = EXCLUDED.improve_on"""),
        {"id": install_id, "h": held or offered, "d": day,
         "v": hb.get("version") or ctx.get("version"), "e": hb.get("edition") or ctx.get("edition"),
         "m": hb.get("install_method"), "os": hb.get("os"), "arch": hb.get("arch"),
         "imp": bool(batches), "sus": suspicious})
    new = 0
    if hb:
        new += connection.execute(text("""
            INSERT INTO tm_heartbeats (install_id, day, version, edition, install_method, os, arch,
                                       age_bucket, worked_24h)
            VALUES (:id, :d, :v, :e, :m, :os, :arch, :age, :w) ON CONFLICT DO NOTHING"""),
            {"id": install_id, "d": day, "v": hb.get("version"), "e": hb.get("edition"),
             "m": hb.get("install_method"), "os": hb.get("os"), "arch": hb.get("arch"),
             "age": hb.get("age"), "w": bool(hb.get("worked_24h"))}).rowcount
    for b in batches:
        if not b.get("day"):
            continue
        new += connection.execute(text("""
            INSERT INTO tm_batches (install_id, day, body) VALUES (:id, :d, CAST(:b AS JSONB))
            ON CONFLICT DO NOTHING"""),
            {"id": install_id, "d": date.fromisoformat(b["day"]), "b": json.dumps(b)}).rowcount
    return {"ok": True, "duplicate": new == 0, "stored": new, "dropped_fields": dropped}


def registered_hash(connection, install_id: str) -> Optional[str]:
    """The secret hash an id registered FIRST — from its first heartbeat or batch, or its first
    shared run, whichever came earlier. Never a later one: that is how an id is taken over."""
    return connection.execute(text("""
        SELECT h FROM (
          SELECT secret_hash AS h, first_seen_day::timestamptz AS at, 1 AS pref FROM tm_installs
          WHERE install_id = :id AND secret_hash IS NOT NULL
          UNION ALL
          SELECT secret_hash, received_at, 0 FROM tm_shares
          WHERE install_id = :id AND secret_hash IS NOT NULL
        ) x ORDER BY at, pref LIMIT 1"""), {"id": install_id}).scalar()


def delete(connection, payload: Any, *, now: Optional[float] = None) -> dict[str, Any]:
    """A signed delete: the secret whose hash we hold, and an HMAC over the id and a fresh time."""
    if not isinstance(payload, dict):
        raise CollectorError(400, "bad_request")
    install_id, proof = str(payload.get("install_id") or ""), str(payload.get("proof") or "")
    sig = str(payload.get("sig") or "")
    try:
        ts = int(payload.get("ts"))
    except (TypeError, ValueError) as error:
        raise CollectorError(400, "bad_request") from error
    if abs((now or time.time()) - ts) > DELETE_SKEW_S:
        raise CollectorError(401, "stale")
    stored = registered_hash(connection, install_id)
    if not stored:
        return {"ok": True, "deleted": 0}  # nothing held: the answer is the same either way
    want = hmac.new(proof.encode(), f"delete|{install_id}|{ts}".encode(),
                    hashlib.sha256).hexdigest()
    if not (hmac.compare_digest(hashlib.sha256(proof.encode()).hexdigest(), stored)
            and hmac.compare_digest(want, sig)):
        raise CollectorError(401, "bad_signature")
    n = 0
    for table in ("tm_heartbeats", "tm_batches", "tm_shares", "tm_installs"):
        n += connection.execute(text(f"DELETE FROM {table} WHERE install_id = :id"),
                                {"id": install_id}).rowcount
    return {"ok": True, "deleted": n}


def share(connection, payload: Any, *, ip: str = "") -> dict[str, Any]:
    from .core import make_id

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise CollectorError(422, "unsupported_version")
    self_fix = payload.get("kind") == "self_fix"
    clean, _ = allow.sanitize(payload, allow.SELF_FIX if self_fix else allow.SHARE)
    if not clean.get("install_id") or not (
            (clean.get("patch") and clean.get("class_signature")) if self_fix
            else clean.get("bundle")):
        raise CollectorError(422, "invalid_share")
    if not IP_LIMIT.allow(ip_key(ip)) or not INSTALL_LIMIT.allow("share:" + clean["install_id"]):
        raise CollectorError(429, "rate_limited")
    sid = make_id("tmsh")
    held = registered_hash(connection, clean["install_id"])
    # First seen wins, as for heartbeats: a later share carrying another hash — or none — is not
    # this install's, and is refused rather than filed under its id (re-check 4, item 4).
    if held and clean.get("secret_hash") != held:
        raise CollectorError(409, "install_id_taken")
    connection.execute(text(
        "INSERT INTO tm_shares (id, install_id, body, secret_hash) "
        "VALUES (:id, :i, CAST(:b AS JSONB), :h)"),
        {"id": sid, "i": clean["install_id"], "h": held or clean.get("secret_hash"),
         "b": json.dumps({k: v for k, v in clean.items() if k != "secret_hash"})})
    return {"ok": True, "id": sid}


# ------------------------------------------------------------------------------------------
# Retention
# ------------------------------------------------------------------------------------------


def retention(connection, *, now: Optional[datetime] = None) -> dict[str, int]:
    """Older than 18 months: roll into monthly counts, then delete."""
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=RETENTION_DAYS)).date()
    connection.execute(text("""
        INSERT INTO tm_rollups (month, metric, dims, value)
        SELECT date_trunc('month', day)::date, 'active_installs',
               COALESCE(edition, '') || '|' || COALESCE(version, ''), COUNT(DISTINCT install_id)
        FROM tm_heartbeats WHERE day < :c GROUP BY 1, 3
        ON CONFLICT (month, metric, dims) DO UPDATE SET value = GREATEST(tm_rollups.value, EXCLUDED.value)"""),
        {"c": cutoff})
    connection.execute(text("""
        INSERT INTO tm_rollups (month, metric, dims, value)
        SELECT date_trunc('month', day)::date, 'batches', '', COUNT(*)
        FROM tm_batches WHERE day < :c GROUP BY 1
        ON CONFLICT (month, metric, dims) DO UPDATE SET value = tm_rollups.value + EXCLUDED.value"""),
        {"c": cutoff})
    out = {}
    for table, col in (("tm_heartbeats", "day"), ("tm_batches", "day"),
                       ("tm_shares", "received_at")):
        out[table] = connection.execute(text(f"DELETE FROM {table} WHERE {col} < :c"),
                                        {"c": cutoff}).rowcount
    out["tm_installs"] = connection.execute(text(
        "DELETE FROM tm_installs WHERE last_seen_day < :c"), {"c": cutoff}).rowcount
    return out


# ------------------------------------------------------------------------------------------
# The dashboard (Observability › Installs)
# ------------------------------------------------------------------------------------------

#: Installs counted anywhere: never one marked suspicious (too many new ids from one address).
_OK = "(SELECT install_id FROM tm_installs WHERE NOT suspicious)"
_SEEN = (f"(SELECT install_id, day FROM tm_heartbeats WHERE install_id IN {_OK} "
         f"UNION SELECT install_id, day FROM tm_batches WHERE install_id IN {_OK})")


def _range_floor(label: str) -> int:
    return {"0": 0, "1": 1, "2-5": 2, "6-20": 6, "21-100": 21, "101-500": 101, "500+": 501}.get(label, 0)


def dashboard(connection) -> dict[str, Any]:
    today = _today()
    active = {}
    for name, days in (("daily", 1), ("weekly", 7), ("monthly", 30)):
        active[name] = int(connection.execute(text(
            f"SELECT COUNT(DISTINCT install_id) FROM {_SEEN} s WHERE day > :d"),
            {"d": today - timedelta(days=days)}).scalar() or 0)
    total = int(connection.execute(text("SELECT COUNT(*) FROM tm_installs WHERE NOT suspicious")).scalar() or 0)
    held = int(connection.execute(text("SELECT COUNT(*) FROM tm_installs WHERE suspicious")).scalar() or 0)
    new_weeks = [{"week": r[0].isoformat(), "n": int(r[1])} for r in connection.execute(text("""
        SELECT date_trunc('week', first_seen_day)::date AS w, COUNT(*) FROM tm_installs
        WHERE first_seen_day > :d AND NOT suspicious GROUP BY 1 ORDER BY 1"""), {"d": today - timedelta(weeks=12)}).all()]
    cohorts_raw = connection.execute(text(f"""
        WITH c AS (SELECT install_id, date_trunc('week', first_seen_day)::date AS cohort
                   FROM tm_installs WHERE first_seen_day > :d AND NOT suspicious)
        SELECT c.cohort, ((date_trunc('week', s.day)::date - c.cohort) / 7) AS k,
               COUNT(DISTINCT s.install_id) AS n
        FROM c JOIN {_SEEN} s ON s.install_id = c.install_id
        GROUP BY 1, 2 ORDER BY 1, 2"""), {"d": today - timedelta(weeks=8)}).all()
    cohorts: dict[str, list[int]] = {}
    for cohort, k, n in cohorts_raw:
        row = cohorts.setdefault(cohort.isoformat(), [0] * 8)
        if 0 <= int(k) < 8:
            row[int(k)] = int(n)
    cohort_rows = [{"week": w, "size": v[0], "pct": [round(100 * x / v[0]) if v[0] else 0 for x in v]}
                   for w, v in sorted(cohorts.items())]
    eligible = connection.execute(text(f"""
        SELECT COUNT(*) AS n,
               COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM {_SEEN} s WHERE s.install_id = i.install_id
                                AND s.day >= i.first_seen_day + 30)) AS kept
        FROM tm_installs i WHERE i.first_seen_day <= :d AND NOT i.suspicious"""),
        {"d": today - timedelta(days=30)}).mappings().first() or {}
    kept_pct = (round(100 * int(eligible["kept"] or 0) / int(eligible["n"]))
                if int(eligible.get("n") or 0) else None)

    def dist(column: str) -> list[dict[str, Any]]:
        return [{"key": r[0] or "unknown", "n": int(r[1])} for r in connection.execute(text(f"""
            SELECT {column}, COUNT(*) FROM tm_installs WHERE last_seen_day > :d AND NOT suspicious
            GROUP BY 1 ORDER BY 2 DESC LIMIT 12"""), {"d": today - timedelta(days=30)}).all()]

    # Opted-in installs: each one's newest batch in 30 days for state, every batch for flows.
    latest = connection.execute(text(f"""
        SELECT DISTINCT ON (install_id) install_id, body FROM tm_batches WHERE day > :d
          AND install_id IN {_OK}
        ORDER BY install_id, day DESC"""), {"d": today - timedelta(days=30)}).mappings().all()
    flows = connection.execute(text(
        f"SELECT body FROM tm_batches WHERE day > :d AND install_id IN {_OK} ORDER BY day DESC LIMIT 5000"),
        {"d": today - timedelta(days=30)}).scalars().all()
    scale_dist: dict[str, collections.Counter] = {k: collections.Counter() for k in allow.SCALE_FIELDS}
    scale_floor: dict[str, int] = {k: 0 for k in allow.SCALE_FIELDS}
    funnel = collections.Counter()
    for row in latest:
        body = row["body"] if isinstance(row["body"], dict) else json.loads(row["body"])
        for k, v in (body.get("scale") or {}).items():
            if k in scale_dist:
                scale_dist[k][v] += 1
                scale_floor[k] += _range_floor(v)
        for step, bucket in ((body.get("usage") or {}).get("funnel") or {}).items():
            if bucket:
                funnel[step] += 1
    ratings = collections.Counter()
    chips = collections.Counter()
    errors = collections.Counter()
    checkin = collections.Counter()
    groups: dict[tuple[str, str], dict[str, float]] = {}
    for raw in flows:
        body = raw if isinstance(raw, dict) else json.loads(raw)
        fb = body.get("feedback") or {}
        for rating, n in ((fb.get("ratings") or {}).get("build") or {}).items():
            ratings[rating] += int(n)
        for subject in (fb.get("chips") or {}).values():
            for chip, n in subject.items():
                chips[chip] += int(n)
        for per_kind in (fb.get("rejects") or {}).values():
            for chip, n in per_kind.items():
                chips[chip] += int(n)
        for a, n in (fb.get("checkin") or {}).items():
            checkin[a] += int(n)
        for cls, n in ((body.get("health") or {}).get("errors") or {}).items():
            errors[cls] += int(n)
        cards = body.get("scorecards") or {}
        units = [dict(r, n=1, score_mean=r.get("score"), merged=1 if r.get("pr_merged") else 0)
                 for r in cards.get("rows") or []] + list(cards.get("agg") or [])
        for u in units:
            if u.get("unit_kind") not in ("build", "quick_change"):
                continue
            for dim in ("harness", "model", "role_key"):
                key = (dim, str(u.get(dim) or "unknown"))
                g = groups.setdefault(key, {"n": 0, "score_sum": 0.0, "scored": 0, "merged": 0})
                n = int(u.get("n") or 0)
                g["n"] += n
                g["merged"] += int(u.get("merged") or 0)
                if u.get("score_mean") is not None:
                    g["score_sum"] += float(u["score_mean"]) * n
                    g["scored"] += n
    rated = sum(ratings.values())
    by: dict[str, list[dict[str, Any]]] = {"harness": [], "model": [], "role_key": []}
    from .scorecards import HARNESS_NAMES

    roles = allow.builtin_role_names()

    def name_of(dim: str, key: str) -> str:
        if dim == "harness":
            return HARNESS_NAMES.get(key, key.replace("_", " ").title())
        if dim == "role_key":
            return roles.get(key) or key.replace("_", " ").title()
        return key

    for (dim, key), g in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
        by[dim].append({"key": key, "name": name_of(dim, key), "n": int(g["n"]),
                        "score": round(g["score_sum"] / g["scored"], 3) if g["scored"] else None,
                        "merged": round(g["merged"] / g["n"], 3) if g["n"] else None})
    m = active["monthly"]
    proof = (f"{m} active install{'' if m == 1 else 's'} this month"
             + (f", {kept_pct}% still active after 30 days" if kept_pct is not None else ""))
    return {
        "proof": proof,
        "active": active, "total_installs": total, "kept_30d_pct": kept_pct, "held_back": held,
        "new_per_week": new_weeks, "cohorts": cohort_rows,
        "versions": dist("version"), "editions": dist("edition"), "os": dist("os"),
        "arch": dist("arch"), "methods": dist("install_method"),
        "opted_in": len(latest),
        "scale": {k: {"at_least": scale_floor[k],
                      "dist": [{"key": r, "n": scale_dist[k][r]} for r in allow.COUNT_RANGES
                               if scale_dist[k][r]]} for k in allow.SCALE_FIELDS},
        "ship": {"rated": rated, "yes": ratings["yes"], "with_changes": ratings["with_changes"],
                 "no": ratings["no"],
                 "rate": round(ratings["yes"] / rated, 3) if rated else None},
        "chips": [{"key": k, "n": n} for k, n in chips.most_common(12)],
        "funnel": [{"key": k, "n": funnel[k]} for k in allow.FUNNEL],
        "checkin": [{"key": k, "n": checkin[k]} for k in allow.PMF_ANSWERS],
        "by": {k: v[:12] for k, v in by.items()},
        "errors": [{"key": k, "n": n} for k, n in errors.most_common(12)],
        "installer": None,  # installer step failures are not reported (install.sh is unchanged)
        "self_fixes": self_fix_counts(connection),
    }


def self_fix_counts(connection, *, limit: int = 50) -> list[dict[str, Any]]:
    """R17, spec §7.7: incoming BOSS self-fixes counted per class signature — how many shares,
    from how many installs, how many verified on the box, on which versions and engines — most
    installs first, so the cause hitting the most installs is on top."""
    rows = connection.execute(text("""
        SELECT body->>'class_signature' AS sig, COUNT(*) AS n,
               COUNT(DISTINCT install_id) AS installs,
               COUNT(*) FILTER (WHERE (body->>'verified_local')::boolean) AS verified,
               array_agg(DISTINCT body->'context'->>'version') AS versions,
               array_agg(DISTINCT body->>'engine') AS engines,
               max(received_at) AS last_at
        FROM tm_shares WHERE body->>'kind' = 'self_fix' AND body->>'class_signature' IS NOT NULL
        GROUP BY 1 ORDER BY installs DESC, n DESC LIMIT :n"""), {"n": limit}).mappings().all()
    return [{"signature": r["sig"], "n": int(r["n"]), "installs": int(r["installs"]),
             "verified": int(r["verified"]),
             "verified_rate": round(int(r["verified"]) / int(r["n"]), 3) if r["n"] else None,
             "versions": sorted(v for v in (r["versions"] or []) if v),
             "engines": sorted(e for e in (r["engines"] or []) if e),
             "last_at": r["last_at"].isoformat() if r["last_at"] else None} for r in rows]


def csv_export(connection) -> str:
    view = dashboard(connection)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["section", "key", "value"])
    w.writerow(["proof", "", view["proof"]])
    for k, v in view["active"].items():
        w.writerow(["active", k, v])
    w.writerow(["installs", "total", view["total_installs"]])
    w.writerow(["installs", "kept_30d_pct", view["kept_30d_pct"]])
    for r in view["new_per_week"]:
        w.writerow(["new_per_week", r["week"], r["n"]])
    for c in view["cohorts"]:
        w.writerow(["cohort", c["week"], " ".join(str(p) for p in c["pct"])])
    for section in ("versions", "editions", "os", "arch", "methods", "chips", "funnel", "errors",
                    "checkin"):
        for r in view[section]:
            w.writerow([section, r["key"], r["n"]])
    for k, v in view["scale"].items():
        w.writerow(["scale_at_least", k, v["at_least"]])
    for dim, rows in view["by"].items():
        for r in rows:
            w.writerow([f"scorecards_by_{dim}", r["key"], f"n={r['n']} score={r['score']} merged={r['merged']}"])
    w.writerow(["ship", "rate", view["ship"]["rate"]])
    return out.getvalue()
