"""THE SOURCE ALLOWLIST (BOSSAPP-1676): a user-configured source URL must be on the org's
allowed hosts or the operator's BOSS_CREDENTIAL_HOSTS, checked against what it resolves to,
when it is saved, when a run builds it and before every request."""
from __future__ import annotations

import socket

import pytest

from boss_engine.vigil.sources import base
from boss_engine.vigil.sources.base import SourceUnreachable, check_source_url


def _dns(table):
    def resolve(host, _port):
        if host not in table:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in table[host]]
    return resolve


DNS = _dns({"prom.example.com": ["203.0.113.10"], "a.metrics.example.com": ["10.20.1.5"],
            "evil.example.net": ["10.20.1.6"], "meta.example.org": ["169.254.169.254"],
            "split.example.com": ["10.20.1.7", "192.168.1.1"]})


@pytest.fixture(autouse=True)
def _no_operator_hosts(monkeypatch):
    monkeypatch.delenv("BOSS_CREDENTIAL_HOSTS", raising=False)


def test_an_allowed_host_name_or_wildcard_passes():
    assert check_source_url("https://prom.example.com/api", ["prom.example.com"],
                            resolve=DNS) == ["203.0.113.10"]
    assert check_source_url("http://a.metrics.example.com:9090", ["*.metrics.example.com"],
                            resolve=DNS)


def test_a_host_on_no_list_is_refused_naming_where_to_add_it():
    with pytest.raises(SourceUnreachable) as caught:
        check_source_url("https://prom.example.com", ["other.example.com"], resolve=DNS)
    assert "allowlist" in caught.value.message and "BOSS_CREDENTIAL_HOSTS" in caught.value.message


def test_a_network_entry_allows_every_resolved_address_inside_it_only():
    assert check_source_url("http://evil.example.net", ["10.20.0.0/16"], resolve=DNS)
    with pytest.raises(SourceUnreachable):
        check_source_url("http://split.example.com", ["10.20.0.0/16"], resolve=DNS)


def test_metadata_and_link_local_answers_are_refused_whatever_the_list_says():
    with pytest.raises(SourceUnreachable):
        check_source_url("http://meta.example.org", ["meta.example.org"], resolve=DNS)
    with pytest.raises(SourceUnreachable):
        check_source_url("http://169.254.169.254/latest", ["169.254.0.0/16"], resolve=DNS)


def test_the_operator_list_counts_too(monkeypatch):
    monkeypatch.setenv("BOSS_CREDENTIAL_HOSTS", "prometheus=prom.example.com")
    assert check_source_url("https://prom.example.com", [], resolve=DNS)


def test_every_request_of_a_configured_source_is_checked_again(monkeypatch):
    from boss_engine.vigil.sources.prometheus import PrometheusMetricSource

    src = PrometheusMetricSource("https://prom.example.com", name="p")
    src.allowed_hosts = ("other.example.com",)
    monkeypatch.setattr(socket, "getaddrinfo", DNS)
    opened = []
    monkeypatch.setattr(base, "_opener", lambda: opened.append(1))
    with pytest.raises(SourceUnreachable):
        src.label_values("region")
    assert not opened           # refused before anything left the process
