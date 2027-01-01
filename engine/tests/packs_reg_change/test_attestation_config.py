"""The attestation overlay keys (Phase 3, feat/p3-attest): the fragment the pack's boss-pack.yaml
merges into its overlay_schema is held equal to the keys reg_attest/config.py reads, so the
onboarding agent can only offer keys that do something, with the defaults the code uses."""
from __future__ import annotations

import json

from ._support import PACK_API
from reg_attest.config import OVERLAY_KEYS, AttestationConfig, load

FRAGMENT = PACK_API.parents[1] / "overlay-fragment.attestation.json"
TYPES = {str: "string", int: "integer"}


def test_the_overlay_fragment_matches_the_keys_the_code_reads():
    frag = json.loads(FRAGMENT.read_text(encoding="utf-8"))
    declared = {k: (section, spec["type"], spec["default"])
                for section, body in frag.items() if section != "//"
                for k, spec in body["keys"].items()}
    assert declared == {k: (s, TYPES[t], d) for k, (s, t, d) in OVERLAY_KEYS.items()}
    assert all(spec.get("description") for body in frag.values() if isinstance(body, dict)
               for spec in body["keys"].values())


def test_the_fragment_defaults_are_the_code_defaults():
    frag = json.loads(FRAGMENT.read_text(encoding="utf-8"))
    overlay = {s: {k: v["default"] for k, v in b["keys"].items()} for s, b in frag.items() if s != "//"}
    assert load(overlay) == AttestationConfig() == load(None)
