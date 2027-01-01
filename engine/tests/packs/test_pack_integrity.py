"""Pack integrity (G1): the checksum seals the content, a tampered pack is refused with a
clear error, and the optional signature verifies — or refuses — under the install's key."""
from __future__ import annotations

import pytest

from boss_engine.packs import PackIntegrityError, compute_checksum, seal, verify

from ._fixtures import hello_pack

TEST_KEY = "a-test-only-pack-signing-key"  # never a real credential


def test_the_shipped_hello_pack_checksum_is_its_content():
    manifest = hello_pack()
    assert manifest["integrity"]["checksum"] == compute_checksum(manifest)
    verify(manifest)  # and the full check passes


def test_a_tampered_pack_is_refused_with_a_clear_error():
    manifest = hello_pack()
    manifest["guardrails"]["maker_checker"]["enabled"] = False  # the tamper that matters
    with pytest.raises(PackIntegrityError) as refused:
        verify(manifest)
    message = str(refused.value)
    assert "checksum mismatch" in message and "modified after it was sealed" in message


def test_a_pack_with_no_integrity_block_is_refused():
    manifest = hello_pack()
    del manifest["integrity"]
    with pytest.raises(PackIntegrityError) as refused:
        verify(manifest)
    assert "no integrity.checksum" in str(refused.value)


def test_the_checksum_ignores_key_order_but_not_content():
    manifest = hello_pack()
    reordered = dict(reversed(list(manifest.items())))
    assert compute_checksum(manifest) == compute_checksum(reordered)
    changed = hello_pack()
    changed["pack"]["description"] += "!"
    assert compute_checksum(manifest) != compute_checksum(changed)


def test_seal_then_sign_round_trips_under_the_key():
    manifest = {k: v for k, v in hello_pack().items() if k != "integrity"}
    sealed = seal(manifest, key=TEST_KEY, key_id="test-1")
    assert sealed["integrity"]["signature"]["algorithm"] == "hmac-sha256"
    verify(sealed, verify_key=TEST_KEY)


def test_a_signature_under_the_wrong_key_is_refused():
    sealed = seal({k: v for k, v in hello_pack().items() if k != "integrity"}, key="other-key")
    with pytest.raises(PackIntegrityError) as refused:
        verify(sealed, verify_key=TEST_KEY)
    assert "signature does not verify" in str(refused.value)
    # and the key itself never leaks into the refusal
    assert TEST_KEY not in str(refused.value) and "other-key" not in str(refused.value)


def test_an_unsigned_pack_is_refused_when_the_install_verifies_signatures():
    manifest = hello_pack()  # shipped sealed but unsigned
    with pytest.raises(PackIntegrityError) as refused:
        verify(manifest, verify_key=TEST_KEY)
    assert "carries none" in str(refused.value)


def test_an_unknown_signature_algorithm_is_refused():
    sealed = seal({k: v for k, v in hello_pack().items() if k != "integrity"}, key=TEST_KEY)
    sealed["integrity"]["signature"]["algorithm"] = "rot13"
    with pytest.raises(PackIntegrityError) as refused:
        verify(sealed, verify_key=TEST_KEY)
    assert "unknown signature algorithm" in str(refused.value)


def test_without_a_configured_key_only_the_checksum_is_enforced():
    manifest = hello_pack()  # unsigned
    verify(manifest, verify_key=None)
