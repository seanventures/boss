"""A build records where its package managers fetch from (enterprise validation BUILD-03).

Python and Go installs through a corporate mirror and CA could not be verified from BOSS: no
build record said which index or proxy each package manager was given, or which CA they trusted.
Each attempt now records it (finalize_ctx.package_sources) and the build's diagnostics print it:
npm, pip, Go and Maven with the origin and whether it is the operator's mirror or the public
default, the outbound proxy, and the extra CA's fingerprints and trust variables. Hosts and
fingerprints only: never a path, a credential or a certificate body.

Breaks if the evidence drops a package manager, leaks more than an origin, or stops a build.
"""
from __future__ import annotations

import base64
import json

import pytest

from boss_engine.services import enterprise_network as en

MIRROR = {"BOSS_NPM_REGISTRY": "https://npm.mirror.example/repository/npm-group/",
          "BOSS_PIP_INDEX_URL": "https://pypi.mirror.example/repository/pypi/simple",
          "BOSS_GOPROXY": "https://go.mirror.example/repository/go,direct",
          "BOSS_GOSUMDB": "sum.golang.org+033de0ae+Ac4zctda0e5eza+HJyk9SxEdh+s3Ky7cMfyrJ6Gi8CUTJ",
          "BOSS_UPSTREAM_PROXY": "http://proxy.example:3128"}


def _ca(tmp_path, n=2):
    pem = "".join("-----BEGIN CERTIFICATE-----\n"
                  + base64.b64encode(f"cert-{i}".encode()).decode() + "\n-----END CERTIFICATE-----\n"
                  for i in range(n))
    path = tmp_path / "extra-ca.pem"
    path.write_text(pem)
    return str(path)


def test_each_package_manager_names_its_mirror_proxy_and_ca(tmp_path):
    ca = _ca(tmp_path)
    found = en.package_sources(MIRROR, ca_path=ca,
                               trust_env={"SSL_CERT_FILE": ca, "PIP_CERT": ca,
                                          "NODE_EXTRA_CA_CERTS": ca})
    assert found["npm"] == {"origin": "https://npm.mirror.example", "from": "BOSS_NPM_REGISTRY"}
    assert found["pip"] == {"origin": "https://pypi.mirror.example", "from": "BOSS_PIP_INDEX_URL"}
    assert found["go"]["origin"] == "https://go.mirror.example,direct"
    assert found["go"]["sumdb"] == "sum.golang.org"
    assert found["maven"]["from"] == "public default"
    assert found["proxy"] == "proxy.example:3128"
    assert found["ca"]["certificates"] == 2 and all(p.startswith("sha256:") for p in found["ca"]["sha256"])
    assert found["ca"]["trusted_by"] == ["SSL_CERT_FILE", "PIP_CERT", "NODE_EXTRA_CA_CERTS"]
    words = "\n".join(en.package_sources_words(found))
    assert "pip: https://pypi.mirror.example (BOSS_PIP_INDEX_URL)" in words
    assert "Go modules: https://go.mirror.example,direct (BOSS_GOPROXY), checksums sum.golang.org" in words
    assert "extra CA: 2 certificate(s)" in words and "PIP_CERT" in words
    # Origins only: no repository path, no certificate body.
    assert "repository" not in str(found) and "BEGIN CERTIFICATE" not in str(found)


def test_no_mirror_says_public_defaults_and_no_ca(tmp_path):
    found = en.package_sources({}, ca_path=str(tmp_path / "absent.pem"), trust_env={})
    assert {k: found[k]["from"] for k in ("npm", "pip", "go", "maven")} == {
        k: "public default" for k in ("npm", "pip", "go", "maven")}
    assert found["proxy"] is None and found["ca"] == {"configured": False}
    assert "extra CA: none" in "\n".join(en.package_sources_words(found))


def test_the_build_records_it_and_never_fails_over_it():
    from boss_engine.services import code_task_service as cts

    src = open(cts.__file__).read()
    once = src[src.index("def _run_code_task_once"):src.index("def _run_code_task(")]
    assert "_record_package_sources(engine, run_id)" in once
    calls = []

    class Boom:
        def begin(self):
            calls.append("begin")
            raise RuntimeError("db down")

    cts._record_package_sources(Boom(), "crun_x")   # never raises


SECRET = "s3cr3tTOKENvalue"


@pytest.mark.parametrize("name,value", [
    ("BOSS_PIP_INDEX_URL", f"u:{SECRET}@mirror.example/simple"),          # user info, no scheme
    ("BOSS_PIP_INDEX_URL", SECRET),                                        # a bare token
    ("BOSS_NPM_REGISTRY", f"https://u:{SECRET}@npm.example/"),             # user info in a URL
    ("BOSS_NPM_REGISTRY", f"https://npm.example/?token={SECRET}"),         # token in the query
    ("BOSS_GOPROXY", f"u:{SECRET}@mirror.example/simple,direct"),          # a Go entry
    ("BOSS_GOPROXY", f"https://go.example|https://u:{SECRET}@go2.example"),  # pipe-separated
    ("BOSS_GOPROXY", f"https://go.example,{SECRET}"),                      # a non-literal word
    ("BOSS_UPSTREAM_PROXY", f"http://u:{SECRET}@proxy.example:3128"),
    ("BOSS_GOSUMDB", f"sum.golang.org https://u:{SECRET}@sum.example"),
    ("BOSS_PIP_INDEX_URL", f"https://mirror.example%40{SECRET}/x"),       # token in the host
    ("BOSS_NPM_REGISTRY", f"https://mirror.example;{SECRET}"),              # token after a ';'
    ("BOSS_GOPROXY", f"https://go.example|https://go2.example%40{SECRET}"),
    ("BOSS_GOSUMDB", f"sum.golang.org%40{SECRET}"),                        # the name word
])
def test_a_refused_setting_is_recorded_as_refused_never_as_its_value(tmp_path, name, value):
    """Review of #387: an origin was taken from a value check_url never saw, so a token in a
    malformed setting reached the run record. Only a value check_url takes gets an origin."""
    found = en.package_sources({name: value}, ca_path=str(tmp_path / "none.pem"), trust_env={})
    assert SECRET not in json.dumps(found)
    assert en.REFUSED_ORIGIN in json.dumps(found)
    assert SECRET not in "\n".join(en.package_sources_words(found))


def test_goproxy_is_validated_entry_by_entry_on_both_separators():
    """`|` is a GOPROXY separator too: a URL after it must pass check_url like any other."""
    assert en.problems({"BOSS_GOPROXY": "https://go.example|https://u:tok@go2.example"})
    assert en.problems({"BOSS_GOPROXY": "https://go.example,notaurl"})
    assert not en.problems({"BOSS_GOPROXY": "https://go.example|https://go2.example,direct"})
    assert not en.problems({"BOSS_GOPROXY": "off"})
    assert en.problems({"BOSS_PIP_INDEX_URL": "https://mirror.example;tok"})
    assert not en.problems({"BOSS_PIP_INDEX_URL": "https://10.0.0.5:8443/simple"})
    assert not en.problems({"BOSS_GOSUMDB": "sum.golang.org+033de0ae+Ac4zctda0e5eza+HJyk9SxEdh"})
    assert en.registry_endpoints({"BOSS_GOPROXY": "https://go.example|https://go2.example:8443,direct"}) \
        == [("go.example", 443), ("go2.example", 8443)]


@pytest.mark.parametrize("url,origin", [
    ("https://nexus_int.example/repository/pypi/simple", "https://nexus_int.example"),
    ("https://mirror.example./simple", "https://mirror.example."),
    ("https://[2001:db8::10]:8443/simple", "https://[2001:db8::10]:8443"),
])
def test_real_registry_hosts_stay_accepted(tmp_path, url, origin):
    """Review of #387: the host rule must not refuse what worked before (package_environment
    fails closed): an `_` in a label, a trailing dot. An IPv6 origin keeps its brackets."""
    assert not en.problems({"BOSS_PIP_INDEX_URL": url})
    assert en.package_environment({"BOSS_PIP_INDEX_URL": url})["PIP_INDEX_URL"] == url
    found = en.package_sources({"BOSS_PIP_INDEX_URL": url}, ca_path=str(tmp_path / "x"), trust_env={})
    assert found["pip"] == {"origin": origin, "from": "BOSS_PIP_INDEX_URL"}
