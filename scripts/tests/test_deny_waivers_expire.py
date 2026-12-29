"""A time-boxed cargo-deny waiver stops passing on its expiry date.

cargo-deny's `ignore` has no expiry field, so a waiver written "until X" would silently stay.
Every ignore in metatron/deny.toml whose comment carries `# expires: YYYY-MM-DD` fails here from
that date on: clear the advisory (upgrade) or decide again, with a new date.
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

DENY = Path(__file__).resolve().parents[2] / "metatron/deny.toml"
EXPIRES = re.compile(r"#\s*expires:\s*(\d{4}-\d{2}-\d{2})[^\n]*\n(?:\s*#[^\n]*\n)*\s*\{\s*id\s*=\s*\"([^\"]+)\"")


def test_every_dated_waiver_is_still_in_date():
    text = DENY.read_text(encoding="utf-8")
    waivers = EXPIRES.findall(text)
    assert waivers, "metatron/deny.toml has no dated waiver; the pattern may have drifted"
    today = dt.date.today()
    expired = [(adv, day) for day, adv in waivers if dt.date.fromisoformat(day) <= today]
    assert not expired, f"cargo-deny waivers past their expiry: {expired}"


def test_the_zbus_waiver_is_dated():
    ids = {adv for _, adv in EXPIRES.findall(DENY.read_text(encoding="utf-8"))}
    assert "RUSTSEC-2026-0724" in ids
