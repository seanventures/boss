"""THE SOURCE ALLOWLIST (BOSSAPP-1676, #542 review blocker 2). A user-configured source may
reach a PUBLIC address whose host the org (sources.allowed_hosts) or the operator
(BOSS_CREDENTIAL_HOSTS) allows. A NON-PUBLIC address (loopback, RFC 1918, ULA, CGNAT, the
install's own) only inside a network the operator lists in BOSS_VIGIL_PRIVATE_SOURCES: never by
a name match, never by an org setting. The address actually connected to is checked with the
same policy, so a DNS answer that changes after the check cannot rebind the request."""
from __future__ import annotations

import socket

import pytest

from boss_engine.vigil.settings import SettingsError, VigilSettings
from boss_engine.vigil.sources import base
from boss_engine.vigil.sources.base import (BlockedAddress, SourcePolicy, SourceUnreachable,
                                            check_source_url)

PUBLIC = "93.184.216.34"


def _dns(table):
    def resolve(host, _port, *_a):
        if host not in table:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (ip, 0)) for ip in table[host]]
    return resolve


DNS = _dns({"prom.example.com": [PUBLIC], "a.metrics.example.com": ["93.184.216.35"],
            "inside.example.com": ["10.20.1.5"], "loop.example.com": ["127.0.0.1"],
            "ula.example.com": ["fd12:3456::1"], "cgnat.example.com": ["100.64.1.1"],
            "meta.example.org": ["169.254.169.254"],
            "split.example.com": [PUBLIC, "192.168.1.1"]})


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("BOSS_CREDENTIAL_HOSTS", raising=False)
    monkeypatch.delenv(base.PRIVATE_SOURCES_VAR, raising=False)


def test_an_allowed_name_or_public_network_passes():
    assert check_source_url("https://prom.example.com/api", ["prom.example.com"],
                            resolve=DNS) == [PUBLIC]
    assert check_source_url("http://a.metrics.example.com:9090", ["*.metrics.example.com"],
                            resolve=DNS)
    assert check_source_url("http://a.metrics.example.com", ["93.184.216.0/24"], resolve=DNS)


def test_a_host_on_no_list_is_refused_naming_where_to_add_it():
    with pytest.raises(SourceUnreachable) as caught:
        check_source_url("https://prom.example.com", ["other.example.com"], resolve=DNS)
    assert "allowlist" in caught.value.message and "BOSS_CREDENTIAL_HOSTS" in caught.value.message


@pytest.mark.parametrize("host", ["inside.example.com", "loop.example.com", "ula.example.com",
                                  "cgnat.example.com", "split.example.com"])
def test_a_name_match_never_unlocks_a_private_address(host, monkeypatch):
    with pytest.raises(SourceUnreachable) as caught:
        check_source_url(f"http://{host}", [host], resolve=DNS)
    assert "BOSS_VIGIL_PRIVATE_SOURCES" in caught.value.message
    # Nor does the operator's credential-host list: it names hosts, not private networks.
    monkeypatch.setenv("BOSS_CREDENTIAL_HOSTS", f"prometheus={host}")
    with pytest.raises(SourceUnreachable):
        check_source_url(f"http://{host}", [], resolve=DNS)


def test_only_the_operator_s_private_networks_allow_a_private_address(monkeypatch):
    monkeypatch.setenv(base.PRIVATE_SOURCES_VAR, "10.20.0.0/16, fd12:3456::/32")
    assert check_source_url("http://inside.example.com", [], resolve=DNS) == ["10.20.1.5"]
    assert check_source_url("http://ula.example.com", [], resolve=DNS)
    with pytest.raises(SourceUnreachable):                    # 127.0.0.1 is not in them
        check_source_url("http://loop.example.com", [], resolve=DNS)


def test_metadata_and_link_local_are_refused_even_for_the_operator(monkeypatch):
    monkeypatch.setenv(base.PRIVATE_SOURCES_VAR, "169.254.0.0/16")
    for url in ("http://meta.example.org", "http://169.254.169.254/latest"):
        with pytest.raises(SourceUnreachable):
            check_source_url(url, ["meta.example.org"], resolve=DNS)


@pytest.mark.parametrize("entry", ["0.0.0.0/0", "::/0", "127.0.0.0/8", "10.0.0.0/8",
                                   "192.168.1.0/24", "fc00::/7", "100.64.0.0/10", "localhost",
                                   "prometheus", "grafana.svc", "db.internal", "10.1.2.3"])
def test_the_org_setting_refuses_internal_ranges_and_names(entry):
    with pytest.raises(SettingsError):
        VigilSettings().merged({"sources": {"allowed_hosts": [entry]}})


def test_a_non_public_network_in_the_org_list_unlocks_nothing():
    """Belt and braces: even if one were stored before the validator refused them."""
    pol = SourcePolicy.of(["10.0.0.0/8", "0.0.0.0/0"])
    assert pol.nets == ()
    assert pol.refuses("inside.example.com", "10.20.1.5")


def test_the_connected_address_is_checked_too(monkeypatch):
    """A rebinding answer: the check saw a public address, the connection would get a private
    one. checked_addresses applies the request's policy to what it is about to connect to."""
    answers = iter([[PUBLIC], ["10.20.1.5"]])
    monkeypatch.setattr(base, "_resolve", lambda h, *a: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in next(answers)])
    assert check_source_url("http://prom.example.com", ["prom.example.com"])
    token = base._POLICY.set(SourcePolicy.of(["prom.example.com"]))
    try:
        with pytest.raises(BlockedAddress):
            base.checked_addresses("prom.example.com", 80)
    finally:
        base._POLICY.reset(token)


def test_every_request_of_a_configured_source_is_checked_again(monkeypatch):
    from boss_engine.vigil.sources.prometheus import PrometheusMetricSource

    src = PrometheusMetricSource("https://prom.example.com", name="p")
    src.allowed_hosts = ("other.example.com",)
    monkeypatch.setattr(base, "_resolve", DNS)
    opened = []
    monkeypatch.setattr(base, "_opener", lambda: opened.append(1))
    with pytest.raises(SourceUnreachable):
        src.label_values("region")
    assert not opened           # refused before anything left the process
    assert base._POLICY.get() is None    # the request's policy did not leak


def test_the_allowlist_is_decided_before_any_lookup():
    """A host on no list is refused without resolving it (no DNS dependency, no lookup leak)."""
    def no_dns(*_a, **_k):
        raise AssertionError("resolved a host that is on no list")

    with pytest.raises(SourceUnreachable) as caught:
        check_source_url("https://unlisted.example.com", ["prom.example.com"], resolve=no_dns)
    assert "allowlist" in caught.value.message
