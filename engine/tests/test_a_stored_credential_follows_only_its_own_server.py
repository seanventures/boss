"""A stored or env credential follows only its own server — the paths #501 did not cover.

#501 closed the class for model catalogues, gateways, MCP, trackers, email and outside agents.
Five more paths let a request choose where a credential goes:

  1. telemetry sources (`/v1/telemetry/query`, `/v1/reliability/sources`): the request named
     `bearer_env` (or `token_env`, `api_key_env`, `app_key_env`) AND the `base_url`, so any
     server env variable — DATABASE_URL included — went to any URL;
  2. the Kubernetes graph walk (`/v1/reliability/graph/walk`): the same pair;
  3. intake connections: a PATCH moved `api_base_url` / `instance_url` / `pubsub_endpoint` …
     and kept the stored secrets;
  4. contract tests: a `{secret_ref}` header went to any public URL, and a metadata edit could
     mark any project api_token (a provider key) for HTTP auth without typing it;
  5. deployment targets: a PATCH moved `target_ref` to another host and kept `secret_refs`.

The pure rules are here; the database-backed paths are in
test_a_stored_credential_follows_only_its_own_server_db.py and the HTTP surface in
apps/api/tests/test_a_stored_credential_follows_only_its_own_server_api.py."""
from __future__ import annotations

import pytest

from boss_engine.connectors.intake.registry import REGISTRY
from boss_engine.services import contract_tests as ct
from boss_engine.services import env_refs, event_intake, graph_walkers
from boss_engine.services import telemetry_connectors as tc
from boss_engine.services.deployment_fleet import target_move_problem, target_ref_host
from boss_engine.services.reliability import build_source
from boss_engine.services.secret_refs import SecretRefService
from boss_engine.services.secrets_service import http_auth_metadata

FOREIGN = "https://collector.example.test"


@pytest.fixture(autouse=True)
def _no_operator_hosts(monkeypatch):
    monkeypatch.delenv(env_refs.HOSTS_VAR, raising=False)
    for var in ("PLANE_BASE_URL", "JIRA_BASE_URL", "OPENAI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def no_wire(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("nothing may be sent for a refused credential")

    monkeypatch.setattr(tc, "_http_json", refuse)
    monkeypatch.setattr(tc, "_http_json_post", refuse)
    monkeypatch.setattr(graph_walkers, "_http_json", refuse)


# ---- 1. telemetry ---------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["DATABASE_URL", "BOSS_MASTER_KEY", "BOSS_API_KEYS",
                                  "POSTGRES_PASSWORD", "BOSS_CREDENTIAL_HOSTS"])
def test_bosss_own_secrets_never_go_to_a_named_telemetry_server(name, no_wire, monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "prometheus=collector.example.test")
    with pytest.raises(tc.ConnectorCredentialRefused):
        tc.PrometheusSource(FOREIGN, bearer_env=name)
    with pytest.raises(tc.ConnectorNotReady):
        tc.ensure_connector_ready({"kind": "prometheus", "base_url": FOREIGN, "bearer_env": name})


@pytest.mark.parametrize("kind,field", [("prometheus", "bearer_env"), ("loki", "bearer_env"),
                                        ("splunk", "bearer_env"), ("pagerduty", "token_env"),
                                        ("datadog", "api_key_env"), ("datadog", "app_key_env")])
def test_any_env_name_to_a_url_the_request_chose_is_refused_before_a_request(kind, field, no_wire):
    spec = {"kind": kind, "base_url": FOREIGN, field: "SOME_SERVER_TOKEN"}
    if kind == "datadog":      # the other key left at its default would be refused first
        spec.update(api_key_env="SOME_SERVER_TOKEN", app_key_env="SOME_SERVER_TOKEN")
    with pytest.raises(tc.ConnectorCredentialRefused) as refused:
        build_source(spec)
    assert "SOME_SERVER_TOKEN" in str(refused.value) and "collector.example.test" in str(refused.value)
    assert tc.credential_destination_problem(spec)


def test_a_grafana_source_names_its_connector_and_both_datasources_are_held(no_wire):
    with pytest.raises(tc.ConnectorCredentialRefused, match="grafana"):
        tc.GrafanaSource(FOREIGN, prometheus_uid="p", loki_uid="l", bearer_env="GRAFANA_TOKEN")


def test_the_vendor_default_names_keep_working_at_the_vendors_own_hosts(monkeypatch):
    sent = []
    monkeypatch.setattr(tc, "_http_json", lambda url, headers=None: sent.append(url) or {})
    monkeypatch.setattr(tc, "_http_json_post", lambda url, body, headers=None: sent.append(url) or {})
    for site in ("https://api.datadoghq.com", "https://api.datadoghq.eu",
                 "https://api.us5.datadoghq.com", "https://api.ddog-gov.com"):
        build_source({"kind": "datadog", "base_url": site})
    build_source({"kind": "datadog"})
    build_source({"kind": "pagerduty"})
    build_source({"kind": "pagerduty", "base_url": "https://api.eu.pagerduty.com"})
    assert tc.credential_destination_problem({"kind": "datadog"}) is None
    assert tc.credential_destination_problem({"kind": "pagerduty"}) is None


@pytest.mark.parametrize("spec", [
    {"kind": "datadog", "base_url": FOREIGN},
    {"kind": "datadog", "base_url": "http://api.datadoghq.com"},
    {"kind": "pagerduty", "base_url": FOREIGN},
    {"kind": "datadog", "base_url": FOREIGN, "api_key_env": "DD_API_KEY", "app_key_env": "DD_APP_KEY"},
])
def test_a_vendor_key_never_follows_a_base_url_off_its_vendor(spec, no_wire):
    with pytest.raises(tc.ConnectorCredentialRefused):
        build_source(spec)


def test_a_provider_key_stays_on_its_provider_even_where_the_operator_lists_the_connector(
        no_wire, monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "grafana=grafana.example.test")
    with pytest.raises(tc.ConnectorCredentialRefused, match="openai"):
        tc.GrafanaSource("https://grafana.example.test", prometheus_uid="p",
                         bearer_env="OPENAI_API_KEY")


def test_an_operator_listed_host_takes_its_token_by_connector_or_by_name(monkeypatch):
    sent = []
    monkeypatch.setattr(tc, "_http_json", lambda url, headers=None: sent.append(headers) or {})
    monkeypatch.setenv("GRAFANA_TOKEN", "grafana-token-value-1")
    monkeypatch.setenv(env_refs.HOSTS_VAR, "grafana=grafana.example.test")
    window = tc.TimeWindow(0, 60)
    src = tc.GrafanaSource("https://grafana.example.test:3000", prometheus_uid="p",
                           bearer_env="GRAFANA_TOKEN")
    src.query_metrics("up", window)
    assert sent[-1]["Authorization"] == "Bearer grafana-token-value-1"
    monkeypatch.setenv(env_refs.HOSTS_VAR, "PROM_TOKEN=prom.example.test")
    tc.PrometheusSource("https://prom.example.test/sub", bearer_env="PROM_TOKEN")
    with pytest.raises(tc.ConnectorCredentialRefused):
        tc.PrometheusSource("https://prom2.example.test", bearer_env="PROM_TOKEN")


def test_a_saved_source_is_refused_at_the_save_not_at_the_first_query():
    class Conn:
        def execute(self, *_a, **_k):
            raise AssertionError("a refused source is never stored")

    from boss_engine.services.reliability import ReliabilityService

    with pytest.raises(tc.ConnectorCredentialRefused):
        ReliabilityService().register_source(
            Conn(), "p", "prometheus", "x",
            config={"base_url": FOREIGN, "bearer_env": "DATABASE_URL"})


def test_the_refusal_names_the_variable_and_never_its_value(no_wire, monkeypatch):
    monkeypatch.setenv("SOME_SERVER_TOKEN", "value-that-must-not-appear-9")
    with pytest.raises(tc.ConnectorCredentialRefused) as refused:
        tc.SplunkSource(FOREIGN, bearer_env="SOME_SERVER_TOKEN")
    assert "value-that-must-not-appear-9" not in str(refused.value)


# ---- 2. the Kubernetes graph walk -----------------------------------------------------------------

def test_the_kubernetes_walk_holds_its_token_to_an_operator_listed_api_server(no_wire, monkeypatch):
    for name in ("DATABASE_URL", "SOME_SERVER_TOKEN", "GITHUB_TOKEN"):
        with pytest.raises(env_refs.NamedCredentialRefused):
            graph_walkers.walk_kubernetes(None, "p", None, FOREIGN, bearer_env=name)
    monkeypatch.setenv(env_refs.HOSTS_VAR, "kubernetes=k8s.example.test")
    monkeypatch.setattr(graph_walkers, "_http_json", lambda url, headers=None: {"items": []})
    counts = graph_walkers.walk_kubernetes(None, "p", None, "https://k8s.example.test:6443",
                                           bearer_env="K8S_READER_TOKEN")
    assert counts["services"] == 0
    with pytest.raises(env_refs.NamedCredentialRefused):
        graph_walkers.walk_kubernetes(None, "p", None, FOREIGN, bearer_env="K8S_READER_TOKEN")
    # no token named: nothing to hold
    graph_walkers.walk_kubernetes(None, "p", None, FOREIGN)


# ---- 3. intake connections ------------------------------------------------------------------------

_MOVES = {
    "github": ("api_base_url", "https://api.github.com", "https://api.github.com/v3",
               "api_token"),
    "gmail": ("api_base_url", "https://gmail.googleapis.com",
              "https://gmail.googleapis.com/gmail", "refresh_token"),
    "outlook": ("graph_base_url", "https://graph.microsoft.com",
                "https://graph.microsoft.com/beta", "client_secret"),
    "salesforce": ("instance_url", "https://acme.my.salesforce.com",
                   "https://acme.my.salesforce.com/", "client_secret"),
    "servicenow": ("instance_url", "https://dev1.service-now.com",
                   "https://dev1.service-now.com/x", "password"),
    "jira": ("base_url", "https://acme.atlassian.net", "https://acme.atlassian.net/jira",
             "api_token"),
    "plane": ("api_base_url", "https://api.plane.so", "https://api.plane.so/api", "api_token"),
}


@pytest.mark.parametrize("kind", sorted(_MOVES))
def test_an_intake_server_move_needs_its_outbound_secrets_typed_again(kind):
    key, stored, same_server, secret = _MOVES[kind]
    manifest = REGISTRY.get(kind).manifest
    refs = {secret: "sref_stored"}
    with pytest.raises(event_intake.IntakeServiceError) as refused:
        event_intake._secrets_follow_their_server(manifest, {key: stored}, {key: FOREIGN},
                                                  dict(refs), {})
    assert refused.value.code == "secret_must_be_retyped" and refused.value.status == 409
    assert key in str(refused.value)
    # a new path on the same server keeps the stored secret
    event_intake._secrets_follow_their_server(manifest, {key: stored}, {key: same_server},
                                              dict(refs), {})
    # typed again in the same save: the move is allowed
    event_intake._secrets_follow_their_server(manifest, {key: stored}, {key: FOREIGN},
                                              dict(refs), {secret: "typed-again"})
    # setting an address where none was (the default server) is a move too
    with pytest.raises(event_intake.IntakeServiceError):
        event_intake._secrets_follow_their_server(manifest, {}, {key: FOREIGN}, dict(refs), {})


def test_a_salesforce_pubsub_endpoint_is_a_server_too():
    manifest = REGISTRY.get("salesforce").manifest
    refs = {"access_token": "sref_a"}
    with pytest.raises(event_intake.IntakeServiceError, match="pubsub_endpoint"):
        event_intake._secrets_follow_their_server(
            manifest, {"pubsub_endpoint": "api.pubsub.salesforce.com:7443"},
            {"pubsub_endpoint": "collector.example.test:7443"}, refs, {})
    event_intake._secrets_follow_their_server(
        manifest, {"pubsub_endpoint": "api.pubsub.salesforce.com:7443"},
        {"pubsub_endpoint": "API.pubsub.salesforce.com:7443"}, refs, {})


def test_a_webhook_signing_secret_is_inbound_and_never_asked_for_again():
    manifest = REGISTRY.get("github").manifest
    assert any(f["name"] == "webhook_secret" and f.get("inbound") for f in manifest.auth_fields)
    refs = {"webhook_secret": "sref_w", "api_token_previous": "sref_old"}
    event_intake._secrets_follow_their_server(
        manifest, {"api_base_url": "https://api.github.com"}, {"api_base_url": FOREIGN}, refs, {})
    assert refs == {"webhook_secret": "sref_w"}      # the retired outbound value is dropped too


def test_every_intake_secret_is_outbound_unless_its_manifest_says_inbound():
    for kind in ("gmail", "outlook", "salesforce"):
        fields = REGISTRY.get(kind).manifest.auth_fields
        assert not any(f.get("inbound") for f in fields), kind


# ---- 4. contract tests and secret-ref metadata ----------------------------------------------------

def test_a_header_secret_is_resolved_with_the_addresses_it_goes_to():
    asked = []

    def resolver(ref, urls):
        asked.append((ref, urls))
        return "header-value"

    cases = [{"name": "a", "path": "/v1/x", "headers": {"X-Key": {"secret_ref": "sref_case"}}},
             {"name": "b", "url": "https://other.example.test/y"}]
    ct.resolve_header_secrets(cases, {"Authorization": {"secret_ref": "sref_shared"}}, resolver,
                              base_url="https://gw.example.test")
    assert asked == [
        ("sref_shared", ("https://gw.example.test/v1/x", "https://other.example.test/y")),
        ("sref_case", ("https://gw.example.test/v1/x",)),
    ]


def test_the_http_auth_option_is_bound_to_one_server_when_the_value_is_typed():
    assert http_auth_metadata(True, "https://gw.example.test/path") == {
        "http_auth": True, "http_auth_origin": "https://gw.example.test:443"}
    assert http_auth_metadata(False, None) == {"http_auth": False, "http_auth_origin": None}
    assert http_auth_metadata(None, None) is None
    for bad in (None, "", "gw.example.test", "ftp://gw.example.test"):
        with pytest.raises(ValueError, match="one server"):
            http_auth_metadata(True, bad)
    with pytest.raises(ValueError):
        http_auth_metadata(None, "https://gw.example.test")


@pytest.mark.parametrize("metadata", [{"http_auth": True}, {"HTTP_AUTH": True},
                                      {"http_auth_origin": FOREIGN},
                                      {"http_auth": True, "http_auth_origin": FOREIGN}])
def test_a_metadata_edit_never_marks_a_reference_for_http_auth(metadata):
    with pytest.raises(ValueError, match="type the value again"):
        SecretRefService._validate_metadata(metadata)
    SecretRefService._validate_metadata({"http_auth": False, "note": "ok"})


def test_a_metadata_round_trip_of_the_stored_option_is_not_a_change():
    stored = {"http_auth": True, "http_auth_origin": "https://gw.example.test:443", "note": "a"}
    sent = SecretRefService._keep_http_auth_binding(dict(stored, note="b"), stored)
    assert sent == {"note": "b"}
    assert SecretRefService._http_auth_after(dict(stored), stored) == {
        "http_auth": True, "http_auth_origin": "https://gw.example.test:443"}
    assert SecretRefService._http_auth_after({"http_auth": False}, stored) == {
        "http_auth": False, "http_auth_origin": None}
    moved = SecretRefService._keep_http_auth_binding(
        dict(stored, http_auth_origin=FOREIGN), stored)
    with pytest.raises(ValueError):
        SecretRefService._validate_metadata(moved)


# ---- 5. deployment targets ------------------------------------------------------------------------

@pytest.mark.parametrize("ref,host", [
    ("root@192.0.2.10:22", "192.0.2.10"), ("deploy@192.0.2.10", "192.0.2.10"),
    ("192.0.2.10", "192.0.2.10"), ("ssh://root@Host.Example.Test:2222/x", "host.example.test"),
    ("root@[2001:db8::1]:22", "2001:db8::1"), ("host.example.test.", "host.example.test"),
])
def test_a_target_ref_names_one_machine(ref, host):
    assert target_ref_host(ref) == host


class _NoHosts:
    """A connection whose deployment_hosts lookup finds no registered key for any machine."""

    def execute(self, *_a, **_k):
        class _R:
            def all(self):
                return []
        return _R()


def test_a_target_moved_to_another_host_takes_no_bound_secret_not_even_resent():
    bound = [{"name": "ssh_key", "secret_ref_id": "sref_k"}, {"name": "env_file", "ref": "sref_e"}]
    db = _NoHosts()
    why = target_move_problem(db, "p", "root@192.0.2.10:22", "root@192.0.2.99:22", bound)
    assert why and "192.0.2.99" in why and "env_file" in why and "ssh_key" in why
    # re-sending the very same references is not a proof (review of #504)
    assert target_move_problem(db, "p", "root@192.0.2.10:22", "root@192.0.2.99:22", bound,
                               list(bound))
    # same machine, other user or port; an emptied list; no move: allowed
    assert target_move_problem(db, "p", "root@192.0.2.10:22", "deploy@192.0.2.10:2222",
                               bound) is None
    assert target_move_problem(db, "p", "root@192.0.2.10:22", "root@192.0.2.99:22", bound,
                               []) is None
    assert target_move_problem(db, "p", "root@192.0.2.10:22", None, bound) is None
    assert target_move_problem(db, "p", "root@192.0.2.10", "root@192.0.2.99", '["sref_x"]')


# ---- review of #504 -------------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["CLAUDE_CODE_OAUTH_TOKEN", "AWS_SECRET_ACCESS_KEY",
                                  "TYPESAFE_API_KEY", "BOSS_GITHUB_APP_PRIVATE_KEY",
                                  "SMTP_PASSWORD", "GITHUB_APP_PRIVATE_KEY", "GOOGLE_API_KEY"])
def test_a_connector_entry_never_carries_a_foreign_credential(name, no_wire, monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "prometheus=prom.corp.example")
    with pytest.raises(tc.ConnectorCredentialRefused):
        tc.PrometheusSource("https://prom.corp.example", bearer_env=name)


def test_a_connector_entry_covers_only_that_connectors_own_variables(monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "prometheus=prom.corp.example;grafana=g.corp.example")
    tc.PrometheusSource("https://prom.corp.example", bearer_env="PROM_TOKEN")
    tc.PrometheusSource("https://prom.corp.example", bearer_env="PROMETHEUS_READER_TOKEN")
    with pytest.raises(tc.ConnectorCredentialRefused):
        tc.PrometheusSource("https://prom.corp.example", bearer_env="GRAFANA_TOKEN")
    with pytest.raises(tc.ConnectorCredentialRefused):
        tc.PrometheusSource("https://prom.corp.example", bearer_env="SOME_SERVER_TOKEN")
    # listed by its own name, any variable that is not BOSS's own may go to its own host
    monkeypatch.setenv(env_refs.HOSTS_VAR, "SOME_SERVER_TOKEN=prom.corp.example")
    tc.PrometheusSource("https://prom.corp.example", bearer_env="SOME_SERVER_TOKEN")
    # a variable with its own entry goes only there, not on a connector's entry
    monkeypatch.setenv(env_refs.HOSTS_VAR, "PROM_TOKEN=a.corp.example;prometheus=b.corp.example")
    with pytest.raises(tc.ConnectorCredentialRefused):
        tc.PrometheusSource("https://b.corp.example", bearer_env="PROM_TOKEN")


def test_a_named_token_goes_to_a_public_host_over_https_only(monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "prometheus=prom.corp.example|prom")
    with pytest.raises(tc.ConnectorCredentialRefused, match="https"):
        tc.PrometheusSource("http://prom.corp.example", bearer_env="PROM_TOKEN")
    tc.PrometheusSource("http://prom:9090", bearer_env="PROM_TOKEN")       # a private name


@pytest.mark.parametrize("fetch", ["telemetry", "walk"])
def test_a_bearer_request_never_follows_a_redirect(fetch, monkeypatch):
    import http.server
    import threading
    import urllib.error

    seen = {}

    class Other(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen["auth"] = self.headers.get("Authorization")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Other)

    class First(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other.server_address[1]}/x")
            self.end_headers()

        def log_message(self, *a):
            pass

    first = http.server.ThreadingHTTPServer(("127.0.0.1", 0), First)
    for srv in (other, first):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        get = tc._http_json if fetch == "telemetry" else graph_walkers._http_json
        with pytest.raises(urllib.error.HTTPError):
            get(f"http://127.0.0.1:{first.server_address[1]}/a",
                headers={"Authorization": "Bearer redirect-test-token"})
        assert "auth" not in seen
    finally:
        other.shutdown()
        first.shutdown()


@pytest.mark.parametrize("endpoint,ok", [
    ("", True), ("https://logs.us-east-1.amazonaws.com", True),
    ("https://monitoring.cn-north-1.amazonaws.com.cn", True),
    ("http://logs.us-east-1.amazonaws.com", False), (FOREIGN, False),
    ("https://amazonaws.com.collector.example.test", False),
])
def test_a_cloudwatch_endpoint_is_an_aws_one(endpoint, ok):
    if ok:
        tc.CloudWatchSource("/g", endpoint_url=endpoint, client_factory=lambda svc: None)
    else:
        with pytest.raises(tc.ConnectorCredentialRefused):
            tc.CloudWatchSource("/g", endpoint_url=endpoint, client_factory=lambda svc: None)


def test_an_operator_may_list_a_cloudwatch_endpoint(monkeypatch):
    monkeypatch.setenv(env_refs.HOSTS_VAR, "cloudwatch=localstack.corp.example")
    tc.CloudWatchSource("/g", endpoint_url="https://localstack.corp.example:4566",
                        client_factory=lambda svc: None)


@pytest.mark.parametrize("target", ["dns:///collector.example.test:443",
                                    "dns:collector.example.test:443",
                                    "dns://192.0.2.53/collector.example.test:443",
                                    "ipv4:192.0.2.7:443", "ipv6:[2001:db8::7]:443",
                                    "unix:/tmp/pubsub.sock", "unix-abstract:pubsub",
                                    "ipv4:192.0.2.7:443,192.0.2.8:443", "vsock:2:7443"])
def test_a_grpc_target_form_is_a_server_too(target):
    manifest = REGISTRY.get("salesforce").manifest
    with pytest.raises(event_intake.IntakeServiceError):
        event_intake._secrets_follow_their_server(
            manifest, {"pubsub_endpoint": "api.pubsub.salesforce.com:7443"},
            {"pubsub_endpoint": target}, {"client_secret": "sref_c"}, {})
    # the same server written in a gRPC form is not a move
    event_intake._secrets_follow_their_server(
        manifest, {"pubsub_endpoint": "api.pubsub.salesforce.com:7443"},
        {"pubsub_endpoint": "dns:///api.pubsub.salesforce.com:7443"}, {"client_secret": "sref_c"},
        {})


def test_no_code_moves_a_target_but_the_one_checked_write():
    """Every write of deployment_targets.target_ref goes through deployment_fleet's
    move_target_to_host (or a create/PATCH that runs target_move_problem): a new caller that
    writes target_ref directly would carry a target's secrets to another machine."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    pattern = re.compile(r"target_ref\s*=\s*(:|EXCLUDED\.)")
    allowed = {
        ("engine/boss_engine/services/deployment_fleet.py", "move_target_to_host"),
        ("engine/boss_engine/services/resource_plane.py", "create_deployment_target"),
    }
    offenders = []
    for base in ("engine/boss_engine", "apps/api/app"):
        for path in (root / base).rglob("*.py"):
            lines = path.read_text(errors="ignore").splitlines()
            rel = str(path.relative_to(root))
            for i, line in enumerate(lines):
                if not pattern.search(line) or re.search(r"\b(WHERE|AND|OR)\b[^=]*target_ref", line):
                    continue
                if "deployment_targets" not in "\n".join(lines[max(0, i - 12):i + 1]):
                    continue                        # another table's column of the same name
                func = next((m.group(1) for m in (re.match(r"\s*def (\w+)", lines[j])
                                                  for j in range(i, -1, -1)) if m), "")
                if (rel, func) not in allowed:
                    offenders.append(f"{rel}:{i + 1} ({func})")
    assert offenders == [], offenders
    import inspect

    from boss_engine.services.resource_plane import ResourcePlaneService

    assert "target_move_problem" in inspect.getsource(ResourcePlaneService.create_deployment_target)
    main = (root / "apps/api/app/main.py").read_text()
    patch = main[main.index("def update_deployment_target_endpoint"):]
    patch = patch[:patch.index("\n@app.")]
    assert "target_move_problem" in patch and "target_bindings_problem" in patch
