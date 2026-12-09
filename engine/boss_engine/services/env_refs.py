"""WHICH OF THIS HOST'S OWN MATERIAL A SECRET REFERENCE MAY NAME (id-sec-final2, the /v1/secret-refs lead).

A secret reference of kind `env` reads an environment variable of the process that resolves it, and
one of kind `local_runner` reads a file on its host. Both were unrestricted: a project Admin (who
holds `secret:manage` and `integration:manage` at their project) could name `env:DATABASE_URL`,
`env:BOSS_MASTER_KEY` or `local_runner:/proc/self/environ` and bind it to an integration whose base
URL they choose — a work tracker's test call then carried the value to that URL as its API key.
`work_tracker_adapters.resolve_credential` read `env:<anything>` straight from the process too.

The rule, in one place, applied where the value is READ (secret_backends.EnvBackend / FileBackend,
resolve_target_secret, work_tracker_adapters.resolve_credential) and where a reference is CREATED
(secret_refs.parse_credential_ref), so no consumer can route around it:

  * an `env` name must be on the ALLOWLIST: the provider credentials BOSS documents (KNOWN, and the
    provider families in KNOWN_PREFIXES), plus what the operator adds on the host in
    BOSS_SECRET_REF_ENV_ALLOW (comma-separated names; `PREFIX*` for a family). A person can never
    extend it: it is the API process's own environment.
  * and it is NEVER one of BOSS's own secrets, whatever the allowlist says (NEVER, NEVER_SHAPED):
    the database, the master key, BOSS's bearer keys and session/egress secrets.
  * a `local_runner` path is never under /proc, /sys, /dev or /etc, nor BOSS's identity directory
    or master-key file.
"""
from __future__ import annotations

import base64
import ipaddress
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlsplit

from boss_engine.identity import github_urls

#: Provider credentials BOSS's own integrations name as `env:` references.
KNOWN: frozenset[str] = frozenset({
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GROQ_API_KEY", "DEEPSEEK_API_KEY",
    "GOOGLE_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY", "MISTRAL_API_KEY",
    "PLANE_API_KEY", "PLANE_API_TOKEN", "JIRA_API_TOKEN", "LINEAR_API_KEY", "AZURE_DEVOPS_PAT",
    "ASANA_ACCESS_TOKEN", "BOSS_TRACKER_TOKEN",
    "BOSS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN",
    "DIGITALOCEAN_TOKEN", "DO_API_TOKEN", "CLOUDFLARE_API_TOKEN",
    # The telemetry connectors' default key names (Reliability › sources, /v1/telemetry/query).
    "DD_API_KEY", "DD_APP_KEY", "DATADOG_API_KEY", "DATADOG_APP_KEY", "PAGERDUTY_TOKEN",
})

#: Provider families: every variable under one of these is a provider credential or setting.
KNOWN_PREFIXES: tuple[str, ...] = (
    "BOSS_AWS_", "BOSS_AZURE_", "BOSS_GCP_", "BOSS_DIGITALOCEAN_", "BOSS_CLOUDFLARE_", "BOSS_OVH_",
    "BOSS_SUPABASE_", "BOSS_HETZNER_", "BOSS_LINODE_", "BOSS_VULTR_", "BOSS_SSH_",
)

#: A GitHub token the operator named for a connection (GitHub › Easy connect's
#: `env_credential_key`, e.g. BOSS_ACME_GITHUB_TOKEN): the shape names what it is.
KNOWN_SUFFIXES: tuple[str, ...] = ("_GITHUB_TOKEN",)

ALLOW_VAR = "BOSS_SECRET_REF_ENV_ALLOW"

#: BOSS's own secrets. Never resolvable through a reference, not even when allowed.
NEVER: frozenset[str] = frozenset({
    "DATABASE_URL", "BOSS_DATABASE_URL", "AC_DATABASE_URL", "POSTGRES_PASSWORD", "POSTGRES_USER",
    "PGPASSWORD", "PGPASSFILE",
    "BOSS_MASTER_KEY", "BOSS_MASTER_KEY_FILE",
    "BOSS_API_KEY", "BOSS_API_KEYS", "BOSS_WORKER_API_KEY", "BOSS_CONSOLE_API_KEY", "BOSS_HOST_API_KEY", "BOSS_MCP_API_KEY",
    "BOSS_CONSOLE_PASSWORD", "BOSS_SESSION_SECRET", "BOSS_CSRF_SECRET", "BOSS_SECRET_KEY",
    "BOSS_EGRESS_KEY", "BOSS_EGRESS_SERVICE_KEY", "BOSS_SETUP_TOKEN",
    "BOSS_VAULT_TOKEN", "VAULT_TOKEN", "BOSS_INFISICAL_TOKEN", "INFISICAL_TOKEN",
    "MEILI_MASTER_KEY", "MINIO_ROOT_PASSWORD", "OPS_TOKEN", "X_OPS_TOKEN",
})
#: …and the shape of any future one.
NEVER_SHAPED = re.compile(
    r"(DATABASE_URL|^PG|^POSTGRES_|MASTER_KEY|^BOSS_(?!(AWS|AZURE|GCP|DIGITALOCEAN|CLOUDFLARE|OVH|"
    r"SUPABASE|HETZNER|LINODE|VULTR|SSH)_).*(API_KEYS?|SESSION|CSRF|EGRESS|SIGNING|JWT|IDENTITY))")

_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")


def _operator_allowed() -> tuple[set[str], tuple[str, ...]]:
    raw = os.environ.get(ALLOW_VAR, "")
    names, prefixes = set(), []
    for item in (p.strip() for p in raw.split(",")):
        if not item:
            continue
        if item.endswith("*") and len(item) > 1:
            prefixes.append(item[:-1])
        else:
            names.add(item)
    return names, tuple(prefixes)


def env_name_allowed(name: str) -> bool:
    """May a secret reference name this environment variable?"""
    name = (name or "").strip()
    if not _NAME.fullmatch(name) or name == ALLOW_VAR:
        return False
    if name in NEVER or NEVER_SHAPED.search(name):
        return False
    names, prefixes = _operator_allowed()
    return (name in KNOWN or name.startswith(KNOWN_PREFIXES) or name.endswith(KNOWN_SUFFIXES)
            or name in names or name.startswith(prefixes))


def refusal(name: str) -> str:
    """The words for a refused name (never its value)."""
    return (f"A secret reference cannot name the environment variable {name!r}: only the provider "
            f"credentials BOSS knows, or ones the operator lists in {ALLOW_VAR} on the host, and "
            f"never one of BOSS's own secrets.")


_BLOCKED_DIRS = ("/proc", "/sys", "/dev", "/etc")


def _identity_paths() -> tuple[str, ...]:
    out = ["/var/lib/boss/identity"]
    for var in ("BOSS_MASTER_KEY_FILE", "BOSS_EGRESS_SERVICE_KEY_FILE"):
        value = os.environ.get(var)
        if value:
            out += [value, os.path.dirname(value) or value]
    return tuple(os.path.realpath(p) for p in out)


def file_path_allowed(path: str) -> bool:
    """May a `local_runner` (file) reference read this path? Judged on the real path, so a symlink
    into a refused place is refused too."""
    if not path:
        return False
    real = os.path.realpath(os.path.expanduser(path))
    blocked_dirs = _BLOCKED_DIRS + tuple(os.path.realpath(d) for d in _BLOCKED_DIRS)
    for blocked in blocked_dirs + _identity_paths():
        if real == blocked or real.startswith(blocked.rstrip("/") + "/"):
            return False
    base = os.path.basename(real).lower()
    return not (base == ".env" or base.endswith(".env") or base == "master.key")


# =================================================================================================
# WHERE A HOST CREDENTIAL MAY BE SENT (rc6 N-1).
#
# The allowlist above says which of the host's credentials a reference may NAME. It said nothing
# about where the value then GOES, and a project Admin chooses both the reference and the URL: a
# Plane "test connection" with api_base_url https://evil.example and credential_ref
# env:BOSS_GITHUB_TOKEN carried the org's GitHub token there (and the same for every cloud and
# model key). The rule, as a class:
#
#   A HOST CREDENTIAL is sent only to the provider it belongs to, at that provider's official
#   endpoints (PROVIDER_HOSTS), or at an endpoint the OPERATOR configured for that provider on the
#   host (OPERATOR_BASE_URLS, BOSS_CREDENTIAL_HOSTS). A host credential is
#     * the value of an allowlisted env variable that carries a secret (env: and secret: refs,
#       the trackers' own fallback, EnvBackend, Settings fields read from the same variables);
#     * an org- or workspace-scoped secret reference, an `env`/`identity_github` reference, and the
#       org's GitHub connection (App installation tokens, the org token): `register_host_credential`
#       records them as they are resolved.
#   A credential a person stored for their own project is not one: it may go to the custom base
#   URL they chose for that integration.
#
# Enforced where the value is ATTACHED to an outbound request, not at an API route: every request
# BOSS sends over http.client (urllib) and httpx (and the model SDKs on top of it) passes
# `check_outbound` (install_outbound_guard, run when boss_engine is imported), as do the
# identity fetcher's raw socket and SMTP logins. The tracker adapters also check by name before
# the request is built (`assert_may_send`), so a refusal names the variable and the host.
# =================================================================================================

@dataclass(frozen=True)
class Binding:
    """The provider a credential belongs to, and the hosts it may be sent to."""
    provider: str
    hosts: tuple[str, ...] = ()      # "api.github.com", "*.atlassian.net"
    allow_private_http: bool = False


_BLOCKED_HTTP_HOSTS = ("metadata.google.internal", "metadata", "169.254.169.254", "fd00:ec2::254")


def _is_private_or_local_host(host: str) -> bool:
    """True for loopback, private RFC1918/ULA IPs, single-label compose/LAN names, and
    .local/.internal/.lan/.localhost; explicitly False for cloud metadata and link-local IPs."""
    h = (host or "").strip().lower().rstrip(".")
    if not h or h in _BLOCKED_HTTP_HOSTS:
        return False
    try:
        addr = ipaddress.ip_address(h)
        if addr.is_link_local or addr.is_multicast or addr.is_unspecified:
            return False
        return addr.is_loopback or addr.is_private
    except ValueError:
        pass
    return h == "localhost" or "." not in h or h.endswith(
        (".local", ".internal", ".lan", ".localhost"))


#: Each provider's official endpoints (https only). `*.x` matches any subdomain of x.
PROVIDER_HOSTS: dict[str, tuple[str, ...]] = {
    # api.githubcopilot.com is GitHub's own MCP server (the Library's GitHub entry).
    "github": github_urls.PUBLIC_HOSTS + ("api.githubcopilot.com",),
    "openai": ("api.openai.com",),
    "anthropic": ("api.anthropic.com",),
    "openrouter": ("openrouter.ai",),
    "groq": ("api.groq.com",),
    "deepseek": ("api.deepseek.com",),
    "google": ("generativelanguage.googleapis.com",),
    "xai": ("api.x.ai",),
    "mistral": ("api.mistral.ai",),
    "plane": ("api.plane.so", "app.plane.so"),
    "jira": ("*.atlassian.net", "api.atlassian.com", "mcp.atlassian.com"),
    # Confluence Cloud (BOSSAPP-1384): the configured site, and Atlassian's gateway for OAuth 3LO.
    "confluence": ("*.atlassian.net", "api.atlassian.com"),
    "linear": ("api.linear.app", "mcp.linear.app"),
    "azure_devops": ("dev.azure.com", "*.dev.azure.com", "*.visualstudio.com"),
    "asana": ("app.asana.com",),
    "digitalocean": ("api.digitalocean.com", "inference.do-ai.run"),
    "cloudflare": ("api.cloudflare.com",),
    "aws": ("*.amazonaws.com", "*.aws.amazon.com"),
    "azure": ("management.azure.com", "login.microsoftonline.com", "*.azure.com",
              "*.windows.net", "*.azure.net"),
    "gcp": ("*.googleapis.com",),
    "ovh": ("*.ovh.com", "*.ovh.net", "*.ovhcloud.com", "eu.api.ovh.com", "ca.api.ovh.com"),
    "supabase": ("api.supabase.com", "*.supabase.co"),
    "hetzner": ("api.hetzner.cloud", "api.hetzner.com"),
    "linode": ("api.linode.com",),
    "vultr": ("api.vultr.com",),
    # Every Datadog site (US1/3/5, EU, AP1, US1-FED) and PagerDuty's REST and Events APIs (US, EU).
    "datadog": ("api.datadoghq.com", "*.datadoghq.com", "api.datadoghq.eu", "*.datadoghq.eu",
                "*.ddog-gov.com"),
    "pagerduty": ("api.pagerduty.com", "events.pagerduty.com", "*.pagerduty.com"),
    # A key FILE: used to sign an SSH handshake, never sent over HTTP.
    "ssh": (),
    # BOSS_TRACKER_TOKEN names no provider: it goes where the operator says (BOSS_CREDENTIAL_HOSTS).
    "tracker": (),
}

#: Host settings whose URL is the operator's own endpoint for a provider (a GitHub Enterprise,
#: a self-hosted Plane, an OpenAI-compatible gateway). The operator sets these on the host; a
#: person cannot.
OPERATOR_BASE_URLS: dict[str, tuple[str, ...]] = {
    "github": ("BOSS_GITHUB_API_URL", "BOSS_GITHUB_WEB_URL", "BOSS_GITHUB_GIT_URL", "GITHUB_API_URL"),
    "openai": ("OPENAI_BASE_URL", "OPENAI_API_BASE"),
    "anthropic": ("ANTHROPIC_BASE_URL",),
    "openrouter": ("OPENROUTER_BASE_URL",),
    "groq": ("GROQ_BASE_URL",),
    "deepseek": ("DEEPSEEK_BASE_URL",),
    "google": ("GEMINI_BASE_URL",),
    "xai": ("XAI_BASE_URL",),
    "mistral": ("MISTRAL_BASE_URL",),
    "plane": ("PLANE_BASE_URL", "PLANE_API_URL", "PLANE_PROJECT_URL"),
    "jira": ("JIRA_BASE_URL",),
    "confluence": ("CONFLUENCE_BASE_URL",),
    "digitalocean": ("BOSS_DO_INFERENCE_BASE_URL",),
}

#: Operator-only: `provider=host1|host2;provider2=host` adds endpoints to a provider.
HOSTS_VAR = "BOSS_CREDENTIAL_HOSTS"

_NAME_PROVIDER: dict[str, str] = {
    "OPENAI_API_KEY": "openai", "ANTHROPIC_API_KEY": "anthropic", "OPENROUTER_API_KEY": "openrouter",
    "GROQ_API_KEY": "groq", "DEEPSEEK_API_KEY": "deepseek", "GOOGLE_API_KEY": "google",
    "GEMINI_API_KEY": "google", "XAI_API_KEY": "xai", "MISTRAL_API_KEY": "mistral",
    "PLANE_API_KEY": "plane", "PLANE_API_TOKEN": "plane", "JIRA_API_TOKEN": "jira",
    "LINEAR_API_KEY": "linear", "AZURE_DEVOPS_PAT": "azure_devops",
    "ASANA_ACCESS_TOKEN": "asana", "BOSS_TRACKER_TOKEN": "tracker",
    "BOSS_GITHUB_TOKEN": "github", "GITHUB_TOKEN": "github", "GH_TOKEN": "github",
    "DIGITALOCEAN_TOKEN": "digitalocean", "DO_API_TOKEN": "digitalocean",
    "CLOUDFLARE_API_TOKEN": "cloudflare",
    "DD_API_KEY": "datadog", "DD_APP_KEY": "datadog", "DATADOG_API_KEY": "datadog",
    "DATADOG_APP_KEY": "datadog", "PAGERDUTY_TOKEN": "pagerduty",
}
_PREFIX_PROVIDER: dict[str, str] = {
    "BOSS_AWS_": "aws", "BOSS_AZURE_": "azure", "BOSS_GCP_": "gcp",
    "BOSS_DIGITALOCEAN_": "digitalocean", "BOSS_CLOUDFLARE_": "cloudflare", "BOSS_OVH_": "ovh",
    "BOSS_SUPABASE_": "supabase", "BOSS_HETZNER_": "hetzner", "BOSS_LINODE_": "linode",
    "BOSS_VULTR_": "vultr", "BOSS_SSH_": "ssh",
}
_SUFFIX_PROVIDER: dict[str, str] = {"_GITHUB_TOKEN": "github"}
#: A secret reference's `provider` column, as people and the console spell it.
_PROVIDER_ALIASES: dict[str, str] = {
    "gemini": "google", "github_issues": "github", "digital_ocean": "digitalocean", "do": "digitalocean",
    "azure_openai": "azure", "gcp": "gcp", "google_cloud": "gcp", "amazon": "aws",
}

#: The shape of a variable that holds a secret (rather than a region, an id, a path or a URL).
_SECRET_NAME = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSPHRASE|_PAT$|API_KEY|_KEY$|CREDENTIAL)")
_NOT_SECRET_NAME = re.compile(r"(_ID|_FILE|_PATH|_URL|_REGION|_HOST|_USER|_USERNAME|_NAME|_EMAIL)$")
#: Shorter values are not matched in outbound requests (a false match would refuse a real call).
MIN_MATCH_LENGTH = 12


class CredentialMisdirected(ValueError):
    """A host credential was about to be sent somewhere other than its provider. The message names
    the credential and the host, never the value."""

    def __init__(self, label: str, binding: Binding, host: str, url: str = ""):
        self.label, self.binding, self.host, self.url = label, binding, host, url
        parts = urlsplit(url or "")
        #: THE RIGHT HOST OVER PLAIN HTTP (stranger test r6, 2026-11-18): the key's own host,
        #: refused only because the address is http — said as that, never "sent only to X;
        #: refusing to send it to X".
        self.plain_http = bool(
            host and (parts.scheme or "").lower() in ("http", "ws")
            and any(_host_matches(host.lower().rstrip("."), p) for p in binding.hosts))
        if self.plain_http:
            # Host and port only: a URL's userinfo is never repeated in words.
            address = f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
            super().__init__(
                f"Your model at {address} is plain http; BOSS only sends keys over https. "
                "Use an https address (Setup › Models).")
            return
        where = ", ".join(_official_and_operator_hosts(binding)) or "nowhere over HTTP"
        super().__init__(
            f"{label} belongs to {binding.provider} and is sent only to {where}; refusing to send "
            f"it to {host or 'that address'}. A custom URL needs a credential stored for that "
            f"integration (a project secret), or the operator lists the host in {HOSTS_VAR}.")


def _operator_host_overrides() -> dict[str, tuple[str, ...]]:
    out: dict[str, list[str]] = {}
    for part in (os.environ.get(HOSTS_VAR) or "").split(";"):
        provider, sep, hosts = part.partition("=")
        if not sep:
            continue
        out.setdefault(provider.strip().lower(), []).extend(
            h.strip().lower().rstrip(".") for h in hosts.split("|") if h.strip())
    return {k: tuple(v) for k, v in out.items()}


def _operator_hosts(provider: str) -> tuple[str, ...]:
    hosts = list(_operator_host_overrides().get(provider, ()))
    for var in OPERATOR_BASE_URLS.get(provider, ()):
        raw = (os.environ.get(var) or "").strip()
        host = (urlsplit(raw).hostname or "") if raw else ""
        if host:
            hosts.append(host.lower().rstrip("."))
    return tuple(hosts)


def _official_and_operator_hosts(binding: Binding) -> tuple[str, ...]:
    return tuple(dict.fromkeys(binding.hosts + _operator_hosts(binding.provider)))


def register_provider_hosts(provider: str, hosts: Iterable[str] = (), *,
                            operator_vars: Iterable[str] = ()) -> None:
    """A plug-in connector (connectors/tickets/<key>/manifest.yaml) declares its official hosts
    and the host settings an operator points at a self-hosted instance. They are ADDED to the
    provider's binding — never removing a host BOSS already binds — so a host credential for a
    new connector goes only to that connector's endpoints, like every built-in one."""
    key = (provider or "").strip().lower()
    if not key:
        return
    key = _PROVIDER_ALIASES.get(key, key)
    add = tuple(str(h).strip().lower().rstrip(".") for h in hosts if str(h).strip())
    PROVIDER_HOSTS[key] = tuple(dict.fromkeys(PROVIDER_HOSTS.get(key, ()) + add))
    names = tuple(str(v).strip() for v in operator_vars if str(v).strip())
    if names:
        OPERATOR_BASE_URLS[key] = tuple(dict.fromkeys(OPERATOR_BASE_URLS.get(key, ()) + names))


def provider_binding(provider: Optional[str], extra_hosts: Iterable[str] = (), *,
                     allow_private_http: bool = False) -> Binding:
    """The binding of a provider by name (a reference's `provider`), plus hosts an org admin set."""
    key = (provider or "").strip().lower()
    key = _PROVIDER_ALIASES.get(key, key)
    extra = tuple(str(h).strip().lower().rstrip(".") for h in extra_hosts if str(h).strip())
    return Binding(key or "unknown", PROVIDER_HOSTS.get(key, ()) + extra,
                   allow_private_http=allow_private_http)


def binding_for(name: str) -> Optional[Binding]:
    """The provider and endpoints an allowlisted env variable belongs to. None when the name is
    not a host credential a reference may name at all."""
    name = (name or "").strip()
    if not env_name_allowed(name):
        return None
    provider = _NAME_PROVIDER.get(name)
    if provider is None:
        provider = next((p for pre, p in _PREFIX_PROVIDER.items() if name.startswith(pre)), None)
    if provider is None:
        provider = next((p for suf, p in _SUFFIX_PROVIDER.items() if name.endswith(suf)), None)
    if provider is None:
        # Added by the operator in BOSS_SECRET_REF_ENV_ALLOW: bound to what BOSS_CREDENTIAL_HOSTS
        # lists under its own name (e.g. `MY_TOKEN=api.example.com`), else to nothing.
        return Binding(name.lower(), ())
    return Binding(provider, PROVIDER_HOSTS.get(provider, ()))


def carries_secret(name: str) -> bool:
    return bool(_SECRET_NAME.search(name)) and not _NOT_SECRET_NAME.search(name)


def _host_matches(host: str, pattern: str) -> bool:
    if pattern.startswith("*."):
        return host.endswith(pattern[1:]) and host != pattern[2:]
    return host == pattern


def destination_allowed(binding: Binding, url: str) -> bool:
    """May a credential with this binding be sent to `url`? Official hosts need https; a host the
    operator configured is taken with whatever scheme the operator gave it; custom endpoints on
    private/loopback/single-label hosts allow http when `binding.allow_private_http` is set."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower().rstrip(".")
    scheme = (parts.scheme or "").lower()
    if not host:
        return False
    if any(_host_matches(host, p) for p in _operator_hosts(binding.provider)):
        return True
    if scheme in ("https", "wss"):
        return any(_host_matches(host, p) for p in binding.hosts)
    if binding.allow_private_http and scheme == "http" and _is_private_or_local_host(host):
        return any(_host_matches(host, p) for p in binding.hosts)
    return False


def _server_of(url: str) -> tuple[str, str, int]:
    parts = urlsplit((url or "").strip())
    scheme = (parts.scheme or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    default = {"https": 443, "wss": 443, "http": 80, "ws": 80, "smtp": 25, "smtps": 465}
    return scheme, (parts.hostname or "").lower().rstrip("."), port or default.get(scheme, 0)


def same_destination(stored_url: str, new_url: str) -> bool:
    """A STORED CREDENTIAL STAYS ON ITS STORED DESTINATION: may a credential kept with
    ``stored_url`` be sent to ``new_url``? Only on the same server (scheme, host, port; a new
    path on the same server is fine). To any other server the credential is pasted again in the
    same request — a caller who can change a URL must never thereby receive a stored key."""
    old, new = _server_of(stored_url), _server_of(new_url)
    return bool(old[1]) and old == new


def same_host(stored_host: str, new_host: str) -> bool:
    """`same_destination` for a bare host name (SMTP, a host:port pair): case and trailing dot
    do not matter, anything else does."""
    a = str(stored_host or "").strip().lower().rstrip(".")
    b = str(new_host or "").strip().lower().rstrip(".")
    return bool(a) and a == b


def moved_destinations(stored: dict, new: dict) -> list[str]:
    """The keys of a configuration whose URL moves to another server between the ``stored``
    configuration a credential was saved with and a ``new`` one (any key whose value is an
    http(s) URL on either side; a key the new one drops counts as moved). Empty: the stored
    credential may be used with ``new``."""
    def is_url(value) -> bool:
        return str(value or "").strip().lower().startswith(("http://", "https://"))

    stored, new = dict(stored or {}), dict(new or {})
    keys = {k for k, v in stored.items() if is_url(v)} | {k for k, v in new.items() if is_url(v)}
    out = []
    for key in sorted(keys):
        old, now = str(stored.get(key) or ""), str(new.get(key) or "")
        if old != now and not same_destination(old, now):
            out.append(key)
    return out


class NamedCredentialRefused(ValueError):
    """A request named a host env variable as the credential for a URL it also chose, and the
    variable may not go there. The message names the variable and the host, never the value."""


def named_env_problem(name: str, url: str, *, connector: str) -> Optional[str]:
    """A REQUEST THAT NAMES BOTH AN ENV CREDENTIAL AND ITS URL (a telemetry source's
    `bearer_env` + `base_url`, a Kubernetes walk's `bearer_env` + `base_url`): why the value of
    env variable ``name`` may not be sent to ``url`` for ``connector``, or None when it may.

    The person who writes the request chooses both, so neither may decide alone:
      * BOSS's own secrets (NEVER, NEVER_SHAPED: the database URL, the master key, BOSS's
        bearer keys) are never sent anywhere;
      * a provider credential (`binding_for`: a model key, a GitHub token, DD_API_KEY,
        PAGERDUTY_TOKEN, …) goes only to its provider's official hosts, or a host the operator
        set for that provider (`destination_allowed`);
      * any other variable goes only to a host the OPERATOR listed in BOSS_CREDENTIAL_HOSTS,
        under the connector's name (``grafana=grafana.example.com``) or the variable's own
        (``GRAFANA_TOKEN=grafana.example.com``)."""
    name = (name or "").strip()
    host = (urlsplit(url or "").hostname or "").lower().rstrip(".") or "that address"
    if not _NAME.fullmatch(name) or name in (ALLOW_VAR, HOSTS_VAR) or name in NEVER \
            or NEVER_SHAPED.search(name):
        return (f"{connector}: {name!r} is not a credential BOSS sends to a server you name "
                f"(BOSS's own secrets and settings never leave it).")
    binding = binding_for(name)
    if binding is not None and binding.provider != name.lower():
        if destination_allowed(binding, url):
            return None
        where = ", ".join(_official_and_operator_hosts(binding)) or "nowhere over HTTP"
        return (f"{connector}: {name} belongs to {binding.provider} and is sent only to {where}; "
                f"refusing to send it to {host}. The operator lists another host in {HOSTS_VAR} "
                f"({binding.provider}=<host>).")
    key = connector.strip().lower()
    own_hosts = _operator_host_overrides().get(name.lower())
    # A connector's entry (`grafana=host`) covers only that connector's own variables
    # (GRAFANA_*), never another credential the process holds: a variable bound by its own
    # entry, or a known foreign credential (a cloud key, a coding-agent token, BOSS's own,
    # a GitHub App key, SMTP), goes only where its own name is listed.
    by_connector = (not own_hosts and not foreign_credential(name)
                    and name.startswith(CONNECTOR_ENV_PREFIXES.get(key, (key.upper() + "_",))))
    allowed = destination_allowed(Binding(name.lower(), ()), url) or (
        by_connector and destination_allowed(Binding(key, ()), url))
    if not allowed:
        return (f"{connector}: the host credential {name} is sent only to a host the operator "
                f"lists in {HOSTS_VAR} on the BOSS host ({name}=<host>"
                + (f", or {key}=<host> for a {key} variable" if by_connector or not own_hosts
                   and not foreign_credential(name) else "")
                + f"); {host} is not listed.")
    parts = urlsplit(url or "")
    if (parts.scheme or "").lower() != "https" and not _is_private_or_local_host(host):
        return (f"{connector}: {name} is sent over https only to a public host; {host} is "
                "reached over plain http. Use https, or a private address.")
    return None


#: Each connector's own variable names: only these follow a connector-keyed
#: BOSS_CREDENTIAL_HOSTS entry (`prometheus=prom.corp`).
CONNECTOR_ENV_PREFIXES: dict[str, tuple[str, ...]] = {
    "prometheus": ("PROMETHEUS_", "PROM_", "THANOS_", "MIMIR_", "VICTORIAMETRICS_"),
    "loki": ("LOKI_",), "grafana": ("GRAFANA_",), "splunk": ("SPLUNK_",),
    "kubernetes": ("KUBERNETES_", "K8S_", "KUBE_"),
    "datadog": ("DD_", "DATADOG_"), "pagerduty": ("PAGERDUTY_", "PD_"),
}

#: Credentials BOSS or its host hold for something else entirely. Never sent on a connector's
#: entry, only where their own name is listed.
_FOREIGN_NAMES = frozenset({
    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "CODEX_API_KEY", "TYPESAFE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_SIGNING_SECRET",
    "OPSGENIE_API_KEY", "SENTRY_AUTH_TOKEN", "NPM_TOKEN", "PYPI_TOKEN", "DOCKER_PASSWORD",
})
_FOREIGN_SHAPED = re.compile(
    r"^(BOSS_|AWS_|AZURE_|ARM_|GCP_|GOOGLE_|GCLOUD_|GITHUB_|GH_|DIGITALOCEAN_|DO_|CLOUDFLARE_|"
    r"HCLOUD_|LINODE_|VULTR_|OVH_|SUPABASE_|VAULT_|INFISICAL_|SSH_)|SMTP|MAIL_PASSWORD|"
    r"OAUTH|PRIVATE_KEY|APP_KEY_FILE|_PEM$")


def foreign_credential(name: str) -> bool:
    """Is ``name`` a credential known to belong to something else (a provider, a cloud, BOSS
    itself, a GitHub App, mail, a coding agent)?"""
    name = (name or "").strip()
    if name in NEVER or NEVER_SHAPED.search(name) or name in _FOREIGN_NAMES:
        return True
    if binding_for(name) is not None and binding_for(name).provider != name.lower():
        return True
    return bool(_FOREIGN_SHAPED.search(name))


def assert_named_env_may_go(name: str, url: str, *, connector: str) -> None:
    """`named_env_problem`, raised as NamedCredentialRefused. An empty name sends nothing."""
    if not (name or "").strip():
        return
    problem = named_env_problem(name, url, connector=connector)
    if problem:
        raise NamedCredentialRefused(problem)


def assert_may_send(name: str, url: str) -> None:
    """Refuse to send the host credential in env variable `name` to `url` (by name, before the
    request is built). Names that are not host credentials are not judged here."""
    binding = binding_for(name)
    if binding is not None and not destination_allowed(binding, url):
        raise CredentialMisdirected(f"The host credential {name}", binding,
                                    (urlsplit(url or "").hostname or ""), url)


# ---- credentials resolved from org-level material (not in the environment) -----------------------

_REGISTRY_LIMIT = 512
_registered: "OrderedDict[str, tuple[str, Binding]]" = OrderedDict()
_registry_lock = threading.Lock()


def register_host_credential(value: Optional[str], binding: Binding, label: str) -> None:
    """Record an org-level credential as it is resolved, so `check_outbound` holds it to its
    provider wherever it is attached. Values live only in this process's memory, as the resolved
    value already does."""
    value = (value or "").strip()
    if len(value) < MIN_MATCH_LENGTH:
        return
    with _registry_lock:
        _registered[value] = (label, binding)
        _registered.move_to_end(value)
        while len(_registered) > _REGISTRY_LIMIT:
            _registered.popitem(last=False)


def _host_credentials() -> list[tuple[str, str, Binding]]:
    out: list[tuple[str, str, Binding]] = []
    for name, value in os.environ.items():
        value = (value or "").strip()
        if len(value) < MIN_MATCH_LENGTH or not carries_secret(name):
            continue
        binding = binding_for(name)
        if binding is not None:
            out.append((f"The host credential {name}", value, binding))
    with _registry_lock:
        out.extend((label, value, binding) for value, (label, binding) in _registered.items())
    return out


def _texts(url: str, headers: Any, body: Any) -> list[str]:
    hay = [url or ""]
    items: Iterable[Any] = ()
    if isinstance(headers, Mapping):
        items = headers.items()
    elif headers is not None:
        try:
            items = list(headers)
        except TypeError:
            items = ()
    for item in items:
        value = item[1] if isinstance(item, tuple) and len(item) == 2 else item
        text_value = value.decode("latin-1") if isinstance(value, (bytes, bytearray)) else str(value)
        hay.append(text_value)
        hay.extend(_basic_decoded(text_value))
    if isinstance(body, (bytes, bytearray)):
        if len(body) <= 4 * 1024 * 1024:
            text_body = bytes(body).decode("utf-8", errors="ignore")
            hay.append(text_body)
            hay.extend(_basic_decoded(text_body))
    elif isinstance(body, str):
        hay.append(body)
    return hay


_BASIC = re.compile(r"Basic\s+([A-Za-z0-9+/=]{8,})", re.IGNORECASE)


def _basic_decoded(text_value: str) -> list[str]:
    out = []
    for match in _BASIC.finditer(text_value):
        try:
            out.append(base64.b64decode(match.group(1) + "==", validate=False).decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001 — not base64: nothing to decode
            continue
    return out


def check_outbound(url: str, headers: Any = None, body: Any = None) -> None:
    """THE host-binding check: refuse when a host credential appears in this request (its URL,
    headers, or body) and the destination is not one of that credential's provider's endpoints."""
    creds = _host_credentials()
    if not creds:
        return
    hay = _texts(url, headers, body)
    # One value can belong to several bindings (the same key in OPENROUTER_API_KEY and
    # OPENAI_API_KEY, the org token also in GITHUB_TOKEN): it is refused only when NONE of them
    # lets it go to this destination.
    present: dict[str, bool] = {}
    allowed: set[str] = set()
    refused: dict[str, tuple[str, Binding]] = {}
    for label, value, binding in creds:
        if value in allowed:
            continue
        if value not in present:
            present[value] = any(value in h for h in hay)
        if not present[value]:
            continue
        if destination_allowed(binding, url):
            allowed.add(value)
            refused.pop(value, None)
        else:
            refused.setdefault(value, (label, binding))
    for label, binding in refused.values():
        raise CredentialMisdirected(label, binding, (urlsplit(url or "").hostname or ""), url)


def misdirection_in(exc: Optional[BaseException]) -> Optional["CredentialMisdirected"]:
    """The CredentialMisdirected inside an exception a library wrapped it in (the OpenAI SDK turns
    every transport exception into a retried APIConnectionError("Connection error."), boto3 into
    HTTPClientError), so a caller can stop retrying and show the real reason."""
    seen = 0
    while exc is not None and seen < 16:
        if isinstance(exc, CredentialMisdirected):
            return exc
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return None


# ---- the outbound guard: every request BOSS sends over http.client and httpx ---------------------

_GUARD_MARK = "__boss_credential_guard__"


def _is_tls(conn: Any) -> bool:
    """Is this connection TLS? Judged on the socket, not the class: urllib3's (and so requests'
    and botocore's) HTTPSConnection is not an http.client.HTTPSConnection."""
    import http.client
    import ssl

    if isinstance(conn, http.client.HTTPSConnection):
        return True
    sock = getattr(conn, "sock", None)
    return isinstance(sock, ssl.SSLSocket) or (sock is not None and hasattr(sock, "getpeercert"))


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


#: The request line of a request sent to a forward proxy names its real destination (RFC 9112
#: absolute-form): `POST http://plane.internal/api HTTP/1.1`.
_ABSOLUTE_FORM = re.compile(rb"^[A-Z]+ (https?://[^/\s?#]+)\S* HTTP/\d", re.IGNORECASE)
_REQUEST_LINE = re.compile(rb"^[A-Z]+ \S+ HTTP/\d", re.IGNORECASE)
_DEST_ATTR = "_boss_guard_destination"


def _connection_destination(conn: Any, first: bytes) -> str:
    """Where the bytes of this send go. A request line starts a request: its destination is the
    absolute-form target (through a forward proxy), else the CONNECT tunnel's host, else the peer
    this connection is connected to. Body chunks sent after it go to the same place. The Host
    header is never trusted: it does not say where the bytes go."""
    absolute = _ABSOLUTE_FORM.match(first)
    if absolute:
        dest = absolute.group(1).decode("latin-1") + "/"
    elif _REQUEST_LINE.match(first) or not getattr(conn, _DEST_ATTR, None):
        tunnel = getattr(conn, "_tunnel_host", None)
        host = tunnel or getattr(conn, "host", "") or ""
        port = (getattr(conn, "_tunnel_port", None) if tunnel else getattr(conn, "port", None))
        # The CONNECT itself goes out before TLS (judged as http, and it carries no provider's
        # credential); the request inside the tunnel is sent after it, over TLS.
        scheme = "https" if _is_tls(conn) else "http"
        dest = f"{scheme}://{_url_host(host)}" + (f":{port}" if port else "") + "/"
    else:
        return getattr(conn, _DEST_ATTR)
    try:
        setattr(conn, _DEST_ATTR, dest)
    except Exception:  # noqa: BLE001 — a slotted connection: judged per send, still judged
        pass
    return dest


def _guard_http_client() -> None:
    import http.client

    conn_cls = http.client.HTTPConnection
    if getattr(conn_cls.send, _GUARD_MARK, False):
        return
    original_send = conn_cls.send

    def send(self, data):  # type: ignore[no-untyped-def]
        if isinstance(data, (bytes, bytearray, memoryview)) and len(data):
            if getattr(self, "sock", None) is None and getattr(self, "auto_open", 0):
                self.connect()     # as the original send would: TLS is then known from the socket
            raw = bytes(data)
            check_outbound(_connection_destination(self, raw[:8192]), None, raw)
        return original_send(self, data)

    setattr(send, _GUARD_MARK, True)
    conn_cls.send = send  # type: ignore[method-assign]


def _guard_httpx() -> None:
    try:
        import httpx
    except ImportError:  # pragma: no cover — httpx is a dependency
        return

    def _request_parts(request):  # type: ignore[no-untyped-def]
        try:
            body = request.content
        except Exception:  # noqa: BLE001 — a stream not yet read: headers and URL still checked
            body = None
        return str(request.url), request.headers.raw, body

    sync_cls = httpx.HTTPTransport
    if not getattr(sync_cls.handle_request, _GUARD_MARK, False):
        original = sync_cls.handle_request

        def handle_request(self, request):  # type: ignore[no-untyped-def]
            check_outbound(*_request_parts(request))
            return original(self, request)

        setattr(handle_request, _GUARD_MARK, True)
        sync_cls.handle_request = handle_request  # type: ignore[method-assign]

    async_cls = httpx.AsyncHTTPTransport
    if not getattr(async_cls.handle_async_request, _GUARD_MARK, False):
        original_async = async_cls.handle_async_request

        async def handle_async_request(self, request):  # type: ignore[no-untyped-def]
            check_outbound(*_request_parts(request))
            return await original_async(self, request)

        setattr(handle_async_request, _GUARD_MARK, True)
        async_cls.handle_async_request = handle_async_request  # type: ignore[method-assign]


def install_outbound_guard() -> None:
    """Hold every request this process sends to `check_outbound`. Idempotent."""
    _guard_http_client()
    _guard_httpx()


def outbound_guard_installed() -> bool:
    import http.client

    import httpx

    return all(getattr(f, _GUARD_MARK, False) for f in (
        http.client.HTTPConnection.send, httpx.HTTPTransport.handle_request,
        httpx.AsyncHTTPTransport.handle_async_request))


# ---- who may NAME a host credential (rc6 N-1, the creation side) ----------------------------------

class HostCredentialAuthorityRequired(ValueError):
    """Naming one of the host's credentials (an `env:` reference) or making a reference every
    project of the org or workspace can use is an org-level act: integration:manage at the org."""
    status_code = 403
    permission = "integration:manage"


def may_name_host_credentials(connection: Any, project_id: str) -> bool:
    """Inside an enforced request: does the caller hold integration:manage at the ORG the project
    belongs to? Outside a request (the host shell, seeds, migrations) the in-process caller is
    trusted, as everywhere else (github_setup.may_change_org_credentials)."""
    from sqlalchemy import text

    from ..identity import authz, lineage
    from ..identity.permissions_gen import P
    from ..identity.scope import ResolvedScope

    if not lineage.request_enforced():
        return True
    ctx = lineage.current_context()
    org_id = connection.execute(text(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar()
    if ctx is None or not org_id or ctx.principal.org_id != org_id:
        return False
    return authz.check(ctx, P.INTEGRATION_MANAGE, ResolvedScope.org_level(org_id), db=connection).allowed


def require_host_credential_authority(connection: Any, project_id: str, what: str) -> None:
    if not may_name_host_credentials(connection, project_id):
        raise HostCredentialAuthorityRequired(
            f"{what} is the host's or the whole organisation's credential, so it needs "
            f"integration:manage for the organisation (an Owner or an org Admin). A project's own "
            f"integration uses a secret stored for that project.")


# BOSSAPP-1536: re-export provider key SecretRef migration and plaintext install .env scrubbing
# helpers alongside the host-credential allowlist so callers can import them from either module.
from .worker_credentials import (  # noqa: E402, F401
    PLAINTEXT_INSTALL_CREDENTIAL_KEYS,
    PROVIDER_ENV_KEYS,
    SECRET_REF_URI_PREFIX,
    is_secret_ref_uri,
    migrate_provider_keys_to_secret_refs,
    parse_secret_ref_uri,
    resolve_provider_key,
    resolve_provider_secret_ref,
    scrub_plaintext_install_env,
)

