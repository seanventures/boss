"""Postgres-backed rate limits (identity_rate_limits; IDENTITY.md §4.10). Owned by S1; used by S1
(sign-in, MFA, reset, email methods, sign-up, claim) and S3 (token exchange 60/min per run).
FROZEN IN PHASE 0: the signature and the bucket names.
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

BUCKETS = frozenset({
    "signin.ip", "signin.account", "mfa.user", "reset.account", "reset.ip", "email_signin.account",
    "email_signin.ip", "signup.account", "signup.ip", "api_key_failure.ip", "token_exchange.run",
    "setup_claim.ip", "setup_link.key",
    # F3/L2: the password soft lock counts failures per (account, device) and (account, IP), so
    # an attacker's failures lock only the attacker's own device and address, never the victim's.
    "signin.account_device", "signin.account_ip",
    # BOSS as an OIDC provider (§6.6 S6.10; amendment AP-4): per IP and per client on authorize and
    # token, and client-secret failures (N in the window lock the client's secret auth).
    "oidc.authorize.ip", "oidc.token.ip", "oidc.token.client", "oidc.client_auth_failure.client",
    # Customer pools (amendment AP-5): the console's sign-in limits, in the pool user's own realm.
    "oidc.signin.account", "oidc.signin.ip", "oidc.signup.ip", "oidc.mfa.user", "oidc.email_code.account",
    # A run's public hook door (services/run_hooks.py, BOSSAPP-1516): per caller address and per
    # token, counted before anything is looked up, so a guesser learns nothing from being slowed.
    "run_hook.ip", "run_hook.token",
    # The API's high-cost paths (apps/api/app/main.py DbRateLimiter, BOSSAPP-1506/1640): per
    # (client address, project, actor), shared by every API process.
    "api.high_cost",
    # The start card's model judgment, once per JUDGE_EVERY_S per (person, project)
    # (apps/api/app/routers/project_experience.py).
    "staffing.judge",
})


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    retry_after_seconds: Optional[int] = None


# ---- the window -----------------------------------------------------------------------------------
#
# A limit of N per W seconds holds for EVERY span of W seconds, not per calendar window. The old
# fixed windows (one row per W-aligned window) forgot every attempt at each boundary: 20 sign-ins
# at 12:00:59 and 20 more at 12:01:00 all passed (2x the limit in two seconds), and a burst that
# straddled the boundary was never limited at all (the A1 guard flaked exactly so on a slow gate).
# Now each window is counted in SLICES short slices (one row per slice) and a hit sums every slice
# that overlaps the last W seconds. The oldest slice is counted whole, so the span looked at is W to
# W + one slice long: the error only ever errs towards limiting, never towards letting more through.

#: The first key of every hit's advisory lock (pg_advisory_xact_lock(int, int)): "RL".
LOCK_NAMESPACE = 0x524C

#: How many rows one window is counted in (a 60 s window: 1 s slices; an hour: 1 min slices).
SLICES = 60

# ---- the sweep ------------------------------------------------------------------------------------
#
# Slices mean ~60 rows per window per key, and the only sweep used to run from the password
# sign-in path (1 % of sign-ins): an install with run-hook, token-exchange or OIDC traffic but few
# sign-ins never swept. Every hit now sweeps, now and then, a bounded number of the oldest rows, so
# the table stays in proportion to the traffic whichever bucket carries it.

#: The longest window any caller may use (the hourly limits). `hit` refuses a longer one, so a row
#: older than RETAIN_SECONDS can never be inside any caller's span.
MAX_WINDOW_SECONDS = 3600
#: How old a row is before a sweep may delete it: the longest window plus a margin as long again
#: (well past its one-slice overhang and any clock skew between API processes).
RETAIN_SECONDS = 2 * MAX_WINDOW_SECONDS
#: The share of hits that sweep, and the most rows one sweep deletes.
PURGE_PROBABILITY = 0.01
PURGE_BATCH = 500


def slice_seconds(window_seconds: int) -> int:
    return max(1, window_seconds // SLICES)


def slice_start(now: float, window_seconds: int) -> int:
    g = slice_seconds(window_seconds)
    return int(now // g) * g


def span_start(now: float, window_seconds: int) -> int:
    """The start of the oldest slice a hit at `now` still counts (covers at least [now - W, now]).
    It is the slice that holds `now - W`, so it is always a slice boundary: when W is not a whole
    number of slices (W = 125 s, 2 s slices) `slice_start(now) - W` would fall inside a slice and
    the `>=` read would drop that slice's events although some are inside the last W seconds."""
    return slice_start(now - window_seconds, window_seconds)


def decide(slices: list[tuple[float, int]], *, limit: int, window_seconds: int, now: float) -> RateDecision:
    """The decision for a hit already counted in `slices` ((slice start epoch, count), every slice
    since span_start). Denied: Retry-After is when enough of the oldest slices have aged out that
    one more attempt would be within the limit."""
    total = sum(count for _, count in slices)
    if total <= limit:
        return RateDecision(True)
    need, dropped = total + 1 - limit, 0
    g = slice_seconds(window_seconds)
    for start, count in sorted(slices):
        dropped += count
        if dropped >= need:
            # slice `start` is outside the span once slice_start(T) - W > start; T = start + W + g
            # is always enough (slice_start(T) > T - g).
            return RateDecision(False, max(1, int(math.ceil(start + window_seconds + g - now))))
    return RateDecision(False, window_seconds + g)   # unreachable: limit >= 1


def _key(bucket: str, identifier: str) -> str:
    from .authn_support import keyed_hash

    return keyed_hash(f"ratelimit:{bucket}", (identifier or "").strip().lower())


def _utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _slices(db: Any, bucket: str, key_hash: str, *, since: int) -> list[tuple[float, int]]:
    from sqlalchemy import text

    rows = db.execute(text(
        "SELECT window_start, count FROM identity_rate_limits WHERE bucket = :b AND key_hash = :k "
        "AND window_start >= :w ORDER BY window_start"), {"b": bucket, "k": key_hash, "w": _utc(since)})
    return [((ws if ws.tzinfo else ws.replace(tzinfo=timezone.utc)).timestamp(), int(c)) for ws, c in rows]


def hit(bucket: str, identifier: str, *, limit: int, window_seconds: int, db: Any,
        count_denied: bool = True) -> RateDecision:
    """Count one event. `identifier` is HMAC'd with the server key before it is stored, so a typed
    email (or a password typed into the email box) never lands in the table. Allowed while the
    events of the last `window_seconds` (this one included) are at most `limit`.

    `count_denied=False` counts only the events it ALLOWS: a caller steadily over the limit still
    gets `limit` through every window (a throughput limit: the API's high-cost paths, the start
    card's judgment). The default counts every attempt, so a caller who keeps trying stays out
    (an abuse throttle: sign-in, reset, token exchange)."""
    if bucket not in BUCKETS:
        raise ValueError(f"unknown rate-limit bucket {bucket!r}")
    if limit < 1 or window_seconds < 1:
        raise ValueError("limit and window_seconds must be positive")
    if window_seconds > MAX_WINDOW_SECONDS:
        raise ValueError(f"window_seconds above {MAX_WINDOW_SECONDS} would be swept while in use")
    from sqlalchemy import text

    if should_sweep():
        sweep(db, now=time.time())
    key_hash = _key(bucket, identifier)
    # One hit per key at a time, for the whole transaction. The upsert's row lock serializes only
    # hits in the SAME slice; two in different slices (a second apart) would each read the sum
    # without the other's uncommitted count and both pass at the limit, and a sign-in holds its
    # transaction through the password check and the backoff sleep (up to 30 s), so the overshoot
    # grew with every in-flight request. The old fixed window serialized the whole window on its
    # one row; this keeps that guarantee. The two-int form is its own lock space (no collision
    # with the one-bigint audit/claim locks).
    db.execute(text("SELECT pg_advisory_xact_lock(:ns, hashtext(:lk))"),
               {"ns": LOCK_NAMESPACE, "lk": f"{bucket}:{key_hash}"})
    now = time.time()
    db.execute(text(
        "INSERT INTO identity_rate_limits (bucket, key_hash, window_start, count) "
        "VALUES (:b, :k, :w, 1) ON CONFLICT (bucket, key_hash, window_start) "
        "DO UPDATE SET count = identity_rate_limits.count + 1"),
        {"b": bucket, "k": key_hash, "w": _utc(slice_start(now, window_seconds))})
    slices = _slices(db, bucket, key_hash, since=span_start(now, window_seconds))
    decision = decide(slices, limit=limit, window_seconds=window_seconds, now=now)
    if not decision.allowed and not count_denied:
        # Take this event back out, under the same lock: a refused attempt is not counted.
        db.execute(text(
            "UPDATE identity_rate_limits SET count = count - 1 "
            "WHERE bucket = :b AND key_hash = :k AND window_start = :w"),
            {"b": bucket, "k": key_hash, "w": _utc(slice_start(now, window_seconds))})
    return decision


def peek(bucket: str, identifier: str, *, window_seconds: int, db: Any) -> int:
    """How many events the last `window_seconds` hold, without counting one."""
    now = time.time()
    return sum(c for _, c in _slices(db, bucket, _key(bucket, identifier),
                                     since=span_start(now, window_seconds)))


def reset(bucket: str, identifier: str, *, db: Any) -> None:
    """Forget every window of one identifier (a successful sign-in clears its failure count)."""
    from sqlalchemy import text

    db.execute(text("DELETE FROM identity_rate_limits WHERE bucket = :b AND key_hash = :k"),
               {"b": bucket, "k": _key(bucket, identifier)})


def should_sweep() -> bool:
    return random.random() < PURGE_PROBABILITY


def sweep_cutoff(now: float) -> datetime:
    """Rows whose slice starts before this are outside every caller's span."""
    return _utc(now - RETAIN_SECONDS)


def sweep(db: Any, *, now: float, batch: int = PURGE_BATCH) -> None:
    """Delete at most `batch` of the oldest rows past RETAIN_SECONDS. Rows another sweep (or a hit's
    upsert) holds are skipped, never waited on: a sweep never slows the request it rides on."""
    from sqlalchemy import text

    db.execute(text(
        "DELETE FROM identity_rate_limits WHERE ctid IN (SELECT ctid FROM identity_rate_limits "
        "WHERE window_start < :cut ORDER BY window_start LIMIT :n FOR UPDATE SKIP LOCKED)"),
        {"cut": sweep_cutoff(now), "n": max(1, int(batch))})


def purge(db: Any, *, older_than_seconds: int = RETAIN_SECONDS) -> None:
    """Delete every row older than `older_than_seconds` (never less than RETAIN_SECONDS)."""
    from sqlalchemy import text

    db.execute(text("DELETE FROM identity_rate_limits WHERE window_start < :cut"),
               {"cut": _utc(time.time() - max(int(older_than_seconds), RETAIN_SECONDS))})
