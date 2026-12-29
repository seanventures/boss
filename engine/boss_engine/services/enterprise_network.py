"""The enterprise network block: one place that says what each setting is and what it may hold.

An install inside a company network meets four things a home network does not: package
registries that must come from an internal mirror (npm, PyPI, the Go module proxy, Maven), an
outbound proxy, a TLS-intercepting gateway whose certificate only the company's own CA vouches
for, and a sandbox fence (boss-egress) that must be told about the internal hosts. Every one of
these is configured HERE, in .env, under one heading (docs/community/ENTERPRISE_NETWORK.md), and
every consumer reads this module instead of re-parsing the values:

* install.sh runs this file BY PATH (`python3 .../enterprise_network.py check FILE`) before it
  replaces .env, so a bad value never reaches a build or a run. It needs nothing but the
  standard library for that reason;
* the image build wrapper (scripts/install/build-network.sh) applies the same URL rule at
  BUILD time, so a credential in a registry URL never reaches `docker history`;
* agent_env gives sandboxed runs the package settings (`package_environment`);
* boss-egress allows the configured registry hosts and ports (`registry_endpoints`);
* toolchains writes the Maven mirror and the Go proxy (`go_environment`, `maven_mirror`).

THE RULES. A URL setting is https (a proxy may be http: that is how proxies are addressed), with
a host, and with NO user name, password, query or fragment: a token in a URL lands in image
history, process listings and logs. Registry credentials are not supported through these
settings at all. Errors name the setting, never the value. Empty means "today's behaviour".
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import ssl
import sys
from typing import Iterable, Mapping, NamedTuple, Optional
from urllib.parse import urlsplit

#: setting -> what it is (used in messages; never the value).
URL_SETTINGS: dict[str, str] = {
    "BOSS_NPM_REGISTRY": "the npm registry (npm, pnpm, yarn v1, yarn berry)",
    "BOSS_PIP_INDEX_URL": "the Python package index",
    "BOSS_GOPROXY": "the Go module proxy",
    "BOSS_MAVEN_MIRROR": "the Maven repository mirror",
    "BOSS_PLAYWRIGHT_DOWNLOAD_HOST": "the Playwright browser download host",
    "BOSS_TOOLCHAIN_MIRROR_URL": "the toolchain archive mirror (JDK, Maven, Gradle, Go)",
}
GIT_URL_SETTINGS: dict[str, str] = {
    "BOSS_GITHUB_WEB_URL": "the GitHub Enterprise Server web base URL",
    "BOSS_GITHUB_API_URL": "the GitHub Enterprise Server API base URL",
    "BOSS_GITHUB_GIT_URL": "the GitHub Enterprise Server git base URL",
    "BOSS_GITLAB_BASE_URL": "the self-hosted GitLab base URL",
}
CREDENTIAL_REF_SETTINGS: dict[str, str] = {
    "BOSS_NPM_CREDENTIAL_REF": "the secret reference for the npm registry credential",
    "BOSS_PIP_CREDENTIAL_REF": "the secret reference for the Python package index credential",
    "BOSS_MAVEN_CREDENTIAL_REF": "the secret reference for the Maven mirror credential",
}
BUILD_FILE_SETTINGS: dict[str, str] = {
    "BOSS_BUILD_NPMRC_FILE": "an .npmrc file passed as a BuildKit secret during image builds",
    "BOSS_BUILD_PIP_CONF_FILE": "a pip.conf file passed as a BuildKit secret during image builds",
}
PROXY_SETTINGS: dict[str, str] = {
    "BOSS_UPSTREAM_PROXY": "the outbound proxy for HTTPS that BOSS's containers and boss-egress use",
    # Plain-http traffic goes to a proxy only when the operator names one: previews, app
    # sidecars and a LAN model server speak plain http to hosts no NO_PROXY list can predict.
    "BOSS_UPSTREAM_HTTP_PROXY": "the outbound proxy for plain http (apt mirrors, for example)",
}
#: Comma-separated lists.
LIST_SETTINGS: dict[str, str] = {
    "BOSS_UPSTREAM_NO_PROXY": "hosts reached without the upstream proxy",
    "BOSS_EGRESS_CONNECT_ALLOW": "extra hosts the sandbox fence allows (host, *.suffix, host:port)",
    "BOSS_EGRESS_PRIVATE_ALLOW": "internal hosts the fence may reach on a private address",
    "BOSS_GONOSUMDB": "Go module path patterns not checked against the checksum database",
    "BOSS_GITLAB_REPOS": "self-hosted GitLab repositories the install allows (group/repo)",
}
OTHER_SETTINGS: dict[str, str] = {
    "BOSS_EXTRA_CA_FILE": "a PEM file of extra CA certificates (the company's root)",
    "BOSS_GOSUMDB": "the Go checksum database",
    "BOSS_EGRESS_CONNECT_DEFAULTS": "on (default) or off: keep the fence's built-in host list",
}
#: Every setting of the block, in the order .env.example and the installer write them.
SETTINGS: tuple[str, ...] = (
    "BOSS_EXTRA_CA_FILE",
    "BOSS_NPM_REGISTRY", "BOSS_NPM_CREDENTIAL_REF", "BOSS_BUILD_NPMRC_FILE",
    "BOSS_PIP_INDEX_URL", "BOSS_PIP_CREDENTIAL_REF", "BOSS_BUILD_PIP_CONF_FILE",
    "BOSS_GOPROXY", "BOSS_GOSUMDB", "BOSS_GONOSUMDB",
    "BOSS_MAVEN_MIRROR", "BOSS_MAVEN_CREDENTIAL_REF",
    "BOSS_PLAYWRIGHT_DOWNLOAD_HOST", "BOSS_TOOLCHAIN_MIRROR_URL",
    "BOSS_GITHUB_WEB_URL", "BOSS_GITHUB_API_URL", "BOSS_GITHUB_GIT_URL",
    "BOSS_GITLAB_BASE_URL", "BOSS_GITLAB_REPOS",
    "BOSS_UPSTREAM_PROXY", "BOSS_UPSTREAM_HTTP_PROXY", "BOSS_UPSTREAM_NO_PROXY",
    "BOSS_EGRESS_CONNECT_ALLOW", "BOSS_EGRESS_CONNECT_DEFAULTS", "BOSS_EGRESS_PRIVATE_ALLOW",
)
#: Where every BOSS container (and so every sandboxed run) always reaches without a proxy.
BOSS_NO_PROXY: tuple[str, ...] = (
    "localhost", "127.0.0.1", "::1", "api", "egress", "worker", "runner", "db", "model-gateway",
    "kg-mcp", "mcp-tools", "infisical", "build-services", "build-runner", "web", "registry",
    "prometheus", "grafana", "mailpit", "host.docker.internal",
)
#: The largest CA bundle BOSS takes: BuildKit's limit for one build secret (500 KiB). At run time
#: the file is mounted read-only (CA_CONTAINER_PATH), never passed in the environment, where one
#: string is capped at 128 KiB and a bigger value stops a process from starting at all.
CA_MAX_BYTES = 500 * 1024
#: Where every BOSS container sees the CA (compose mounts <install>/.boss/extra-ca.pem there).
CA_CONTAINER_PATH = "/etc/boss/extra-ca.pem"
#: The install's copy the containers mount, relative to the directory that holds .env.
CA_INSTALL_COPY = os.path.join(".boss", "extra-ca.pem")
#: A URL's host as registries are really named: labels of letters, digits, `-` and `_` (an
#: internal `nexus_int.corp`), an optional trailing dot (`mirror.corp.`). Never `%`, `;`, `@`.
_URL_HOST_RE = re.compile(r"^(?=.{1,254}$)[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
                          r"(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*\.?$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_GO_PATTERN_RE = re.compile(r"^[A-Za-z0-9._~*/-]+$")
_GITLAB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_PEM_CERT = re.compile(rb"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")


class SettingError(ValueError):
    """A setting holds a value BOSS refuses. The message names the setting, never the value."""


def _clean(value: Optional[str]) -> str:
    return (value or "").strip()


def check_url(name: str, value: str, *, allow_http: bool = False) -> None:
    """Raise SettingError unless `value` is a URL BOSS may write into a build or a run."""
    what = URL_SETTINGS.get(name) or PROXY_SETTINGS.get(name) or GIT_URL_SETTINGS.get(name) or name
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise SettingError(f"{name} ({what}) must be one URL with no spaces or line breaks")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise SettingError(f"{name} ({what}) is not a valid URL") from exc
    schemes = ("https", "http") if allow_http else ("https",)
    if parts.scheme not in schemes:
        raise SettingError(f"{name} ({what}) must start with {' or '.join(s + '://' for s in schemes)}")
    if not parts.hostname:
        raise SettingError(f"{name} ({what}) has no host name")
    # THE HOST IS A HOST NAME OR AN ADDRESS, nothing else: `mirror%40TOKEN` or `mirror;TOKEN`
    # is a token riding in the host part (review of #387).
    host = parts.hostname.strip("[]")
    if not (_URL_HOST_RE.match(host) or _is_ip(host)):
        raise SettingError(f"{name} ({what}) has an invalid host name")
    if _is_loopback(parts.hostname):
        raise SettingError(
            f"{name} ({what}) points at this machine's loopback address, which no BOSS container can "
            "reach (inside a container it is the container itself). Use host.docker.internal or "
            "the machine's network address")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise SettingError(
            f"{name} ({what}) must not contain a user name or password: a credential in a URL "
            "ends up in image history and process listings. See docs/community/ENTERPRISE_NETWORK.md "
            "(registry credentials; a local authenticating proxy for a proxy that needs a login)")
    if parts.query or parts.fragment:
        raise SettingError(f"{name} ({what}) must not have a query string or fragment (a token often hides there)")
    if port is not None and not 0 < port < 65536:
        raise SettingError(f"{name} ({what}) has an invalid port")


def _split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


#: GOPROXY's own words besides a URL (go help goproxy).
GO_PROXY_LITERALS = ("direct", "off")


def go_proxy_entries(value: str) -> list[str]:
    """GOPROXY's list: entries separated by `,` (next on 404/410) or `|` (next on any error).
    Every reader splits on BOTH, so a `|` can never carry an unchecked URL past validation."""
    return [item.strip() for item in re.split(r"[,|]", value) if item.strip()]


def check_go_proxy(value: str) -> None:
    """Raise SettingError unless every GOPROXY entry is `direct`, `off` or a URL check_url takes."""
    entries = go_proxy_entries(value)
    if not entries:
        raise SettingError("BOSS_GOPROXY (the Go module proxy) has no entries")
    for entry in entries:
        if entry.lower() in GO_PROXY_LITERALS:
            continue
        check_url("BOSS_GOPROXY", entry)


def parse_host_port(entry: str, *, default_port: int = 443) -> tuple[str, int]:
    """`host` or `host:port` (lower-cased). Raises ValueError."""
    host, sep, port = entry.strip().lower().rpartition(":")
    if not sep:
        host, port = entry.strip().lower(), ""
    if port:
        if not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("bad port")
        return host, int(port)
    return host, default_port


def _is_loopback(host: str) -> bool:
    """True for a host no container can use to reach this machine: localhost names, loopback and
    unspecified addresses in every spelling the C resolver accepts (127.1, 2130706433,
    0x7f000001, 0177.0.0.1 — inet_aton semantics), and :: / 0.0.0.0."""
    host = host.lower().rstrip(".").strip("[]")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    ip = None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if re.fullmatch(r"[0-9a-fx.]+", host):
            try:
                ip = ipaddress.IPv4Address(socket.inet_aton(host))
            except (OSError, ValueError):
                ip = None
    return ip is not None and (ip.is_loopback or ip.is_unspecified)


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _check_allow_entry(name: str, entry: str, *, private: bool) -> None:
    try:
        host, _port = parse_host_port(entry)
    except ValueError as exc:
        raise SettingError(f"{name}: an entry has an invalid port") from exc
    bare = host[2:] if host.startswith("*.") and not private else host
    if not private and (host == "*" or _is_ip(host)):
        return            # an earlier release took these; warnings() says what they do now
    if private and ("*" in host or "." not in host):
        raise SettingError(
            f"{name}: each entry must be one exact host name with a dot (no wildcards, no BOSS "
            "service names), optionally :port")
    if _is_ip(bare):
        raise SettingError(f"{name}: use the host's DNS name, not an IP address")
    if not _HOST_RE.match(bare):
        raise SettingError(f"{name}: an entry is not a host name (host, *.suffix or host:port)")


def warnings(env: Mapping[str, str]) -> list[str]:
    """Values BOSS keeps but would not accept new: they never stop an install or an upgrade."""
    out: list[str] = []
    for entry in _split(_clean(env.get("BOSS_EGRESS_CONNECT_ALLOW"))):
        host = entry.strip().lower()
        if host == "*":
            out.append("BOSS_EGRESS_CONNECT_ALLOW holds '*', which has never matched any host; it is "
                       "kept but does nothing. Name the hosts (or *.suffix) instead")
        elif _is_ip(parse_host_port(host)[0] if host.count(":") <= 1 else host):
            out.append(f"BOSS_EGRESS_CONNECT_ALLOW holds the address {host}; it is kept and still works "
                       "for a public address. A DNS name is clearer, and a private address needs "
                       "BOSS_EGRESS_PRIVATE_ALLOW with a name")
    return out


def check_ca_file(path: str) -> None:
    """The file BOSS_EXTRA_CA_FILE names holds one or more PEM certificates and nothing secret."""
    if not os.path.isabs(path):
        raise SettingError("BOSS_EXTRA_CA_FILE must be an absolute path")
    try:
        with open(path, "rb") as fh:
            data = fh.read(CA_MAX_BYTES + 1)
    except OSError as exc:
        raise SettingError(f"BOSS_EXTRA_CA_FILE cannot be read ({exc.strerror or 'unreadable'})") from exc
    _check_ca_bytes(data, "BOSS_EXTRA_CA_FILE")


def _check_ca_bytes(data: bytes, name: str) -> None:
    if len(data) > CA_MAX_BYTES:
        raise SettingError(f"{name} is larger than {CA_MAX_BYTES // 1024} KB (the most an image build "
                           "can take as a secret); give only the company's root CA, not a whole keychain")
    if b"PRIVATE KEY" in data:
        raise SettingError(
            f"{name} contains a PRIVATE KEY. Give only the CA's public certificate(s); never a key")
    if not _PEM_CERT.search(data):
        raise SettingError(f"{name} holds no PEM certificate (-----BEGIN CERTIFICATE-----)")
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=data.decode("ascii", "replace"))
    except (ssl.SSLError, ValueError) as exc:
        raise SettingError(f"{name} holds a certificate that does not parse") from exc


def _check_credential_ref(name: str, value: str) -> None:
    what = CREDENTIAL_REF_SETTINGS.get(name) or name
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise SettingError(f"{name} ({what}) must be secret_ref:<id>, store:<key>, or env (no spaces)")
    lower = value.lower()
    if lower in ("env", "1", "true", "yes"):
        return
    if value.startswith("secret_ref:") and len(value) > len("secret_ref:"):
        return
    if value.startswith("store:") and len(value) > len("store:"):
        return
    raise SettingError(
        f"{name} ({what}) must be secret_ref:<id>, store:<key>, or env (never a raw token or URL)"
    )


def _check_build_secret_file(name: str, path: str) -> None:
    what = BUILD_FILE_SETTINGS.get(name) or name
    if any(ch in path for ch in ("\n", "\r", "\x00")):
        raise SettingError(f"{name} ({what}) must be a single file path")
    if not os.path.isabs(path):
        raise SettingError(f"{name} ({what}) must be an absolute path")
    if os.path.basename(path) == ".env":
        raise SettingError(f"{name} ({what}) must point to a dedicated config file, not .env")
    if not os.path.isfile(path):
        raise SettingError(f"{name} ({what}) does not exist or is not a regular file")
    try:
        with open(path, "rb") as fh:
            data = fh.read(CA_MAX_BYTES + 1)
    except OSError as exc:
        raise SettingError(f"{name} ({what}) cannot be read ({exc.strerror or 'unreadable'})") from exc
    if len(data) > CA_MAX_BYTES:
        raise SettingError(f"{name} ({what}) is larger than {CA_MAX_BYTES // 1024} KB (BuildKit secret limit)")


def problems(env: Mapping[str, str]) -> list[str]:
    """Every refused value in `env`, as messages that name the setting and never the value."""
    out: list[str] = []
    for name in URL_SETTINGS:
        value = _clean(env.get(name))
        if value:
            try:
                check_go_proxy(value) if name == "BOSS_GOPROXY" else check_url(name, value)
            except SettingError as exc:
                out.append(str(exc))
    for name in GIT_URL_SETTINGS:
        value = _clean(env.get(name))
        if value:
            try:
                check_url(name, value)
            except SettingError as exc:
                out.append(str(exc))
    for name in CREDENTIAL_REF_SETTINGS:
        value = _clean(env.get(name))
        if value:
            try:
                _check_credential_ref(name, value)
            except SettingError as exc:
                out.append(str(exc))
    for name in BUILD_FILE_SETTINGS:
        value = _clean(env.get(name))
        if value:
            try:
                _check_build_secret_file(name, value)
            except SettingError as exc:
                out.append(str(exc))
    for name in PROXY_SETTINGS:
        value = _clean(env.get(name))
        if value:
            try:
                check_url(name, value, allow_http=True)
            except SettingError as exc:
                out.append(str(exc))
    for name, private in (("BOSS_EGRESS_CONNECT_ALLOW", False), ("BOSS_EGRESS_PRIVATE_ALLOW", True)):
        for entry in _split(_clean(env.get(name))):
            try:
                _check_allow_entry(name, entry, private=private)
            except SettingError as exc:
                out.append(str(exc))
                break
    no_proxy = _clean(env.get("BOSS_UPSTREAM_NO_PROXY"))
    if no_proxy and any(ch.isspace() or ch in "@/?#" for ch in no_proxy.replace(", ", ",")):
        out.append("BOSS_UPSTREAM_NO_PROXY must be a comma-separated list of hosts, .domains or addresses")
    for pattern in _split(_clean(env.get("BOSS_GONOSUMDB"))):
        if not _GO_PATTERN_RE.match(pattern):
            out.append("BOSS_GONOSUMDB must be a comma-separated list of module path patterns")
            break
    for repo in _split(_clean(env.get("BOSS_GITLAB_REPOS"))):
        if not _GITLAB_REPO_RE.match(repo) or ".." in repo.split("/"):
            out.append("BOSS_GITLAB_REPOS must be a comma-separated list of group/repo paths")
            break
    gosumdb = _clean(env.get("BOSS_GOSUMDB"))
    if gosumdb:
        words = gosumdb.split()
        if (words[0].lower() == "off" or len(words) > 2
                or not re.match(r"^[A-Za-z0-9.+/-]+$", words[0])
                or not _URL_HOST_RE.match(words[0].split("+")[0].lower())):
            out.append("BOSS_GOSUMDB must name a checksum database (`sum.golang.org`, optionally "
                       "followed by its https mirror URL); it cannot turn checking off")
        elif len(words) == 2:
            try:
                check_url("BOSS_GOSUMDB", words[1])
            except SettingError as exc:
                out.append(str(exc))
    defaults = _clean(env.get("BOSS_EGRESS_CONNECT_DEFAULTS")).lower()
    if defaults not in ("", "on", "off", "1", "0", "true", "false", "yes", "no"):
        out.append("BOSS_EGRESS_CONNECT_DEFAULTS must be on or off")
    ca_path = _clean(env.get("BOSS_EXTRA_CA_FILE"))
    if ca_path:
        try:
            check_ca_file(ca_path)
        except SettingError as exc:
            out.append(str(exc))
    return out


def require_valid(env: Mapping[str, str], names: Iterable[str] = ()) -> None:
    """Raise SettingError for the first refused value (all of them when `names` is empty)."""
    found = problems({k: v for k, v in env.items() if not names or k in set(names)})
    if found:
        raise SettingError(found[0])


# ---- what the settings turn into -------------------------------------------------------------

def _registry_auth_configured(env: Mapping[str, str], kind: str) -> bool:
    upper = kind.upper()
    if _clean(env.get(f"BOSS_{upper}_CREDENTIAL_REF")):
        return True
    if _clean(env.get(f"BOSS_{upper}_TOKEN")) or _clean(env.get(f"BOSS_{upper}_PASSWORD")):
        return True
    return False


def package_environment(env: Mapping[str, str]) -> dict[str, str]:
    """The package-manager settings a sandboxed run (or a code agent) gets. Fails closed: an
    invalid value raises, because silently using the public registry would breach the policy the
    operator set. The installer and `boss doctor` catch it long before a run does."""
    require_valid(
        env,
        ("BOSS_NPM_REGISTRY", "BOSS_NPM_CREDENTIAL_REF",
         "BOSS_PIP_INDEX_URL", "BOSS_PIP_CREDENTIAL_REF",
         "BOSS_PLAYWRIGHT_DOWNLOAD_HOST"),
    )
    out: dict[str, str] = {}
    egress_url = _clean(env.get("BOSS_EGRESS_URL")).rstrip("/")
    npm = _clean(env.get("BOSS_NPM_REGISTRY"))
    if npm:
        eff_npm = f"{egress_url}/npm/" if (egress_url and _registry_auth_configured(env, "NPM")) else npm
        out.update({
            "npm_config_registry": eff_npm,
            "npm_config_strict_ssl": "true",
            "YARN_NPM_REGISTRY_SERVER": eff_npm,
        })
    pip = _clean(env.get("BOSS_PIP_INDEX_URL"))
    if pip:
        out["PIP_INDEX_URL"] = (
            f"{egress_url}/pypi/" if (egress_url and _registry_auth_configured(env, "PIP")) else pip
        )
    playwright = _clean(env.get("BOSS_PLAYWRIGHT_DOWNLOAD_HOST"))
    if playwright:
        out["PLAYWRIGHT_DOWNLOAD_HOST"] = playwright.rstrip("/")
    return out


#: Every name `package_environment` can set.
PACKAGE_ENV_KEYS: tuple[str, ...] = (
    "npm_config_registry", "npm_config_strict_ssl", "YARN_NPM_REGISTRY_SERVER",
    "PIP_INDEX_URL", "PLAYWRIGHT_DOWNLOAD_HOST")
#: The trust variables the runtime CA wrapper (scripts/install/with-extra-ca.sh) exports, so
#: every TLS client in a BOSS container trusts the extra CA: OpenSSL, Python ssl/httpx, Go and
#: Rust (SSL_CERT_FILE), requests, curl, pip, git, and Node (NODE_EXTRA_CA_CERTS).
CA_ENV_KEYS: tuple[str, ...] = (
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PIP_CERT", "GIT_SSL_CAINFO",
    "NODE_EXTRA_CA_CERTS")
#: The outbound proxy, as with-extra-ca exports it in BOSS's containers (HTTP_PROXY only when
#: BOSS_UPSTREAM_HTTP_PROXY is set). Never a credential (check_url refuses one), so an
#: unsandboxed run may see it; a sandboxed run's proxy is egress.
PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy")
#: Names a package environment must replace, whatever spelling the inherited env used.
PACKAGE_OVERRIDES: dict[str, tuple[str, ...]] = {
    "npm_config_registry": ("NPM_CONFIG_REGISTRY",),
    "npm_config_strict_ssl": ("NPM_CONFIG_STRICT_SSL",),
    "YARN_NPM_REGISTRY_SERVER": ("yarn_npm_registry_server",),
    "PIP_INDEX_URL": ("pip_index_url", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST"),
}


def go_environment(env: Mapping[str, str], *, default_proxy: str, default_sumdb: str) -> dict[str, str]:
    """GOPROXY / GOSUMDB / GONOSUMDB for a sandboxed run: the operator's mirror or the defaults."""
    require_valid(env, ("BOSS_GOPROXY", "BOSS_GOSUMDB", "BOSS_GONOSUMDB"))
    out = {"GOPROXY": _clean(env.get("BOSS_GOPROXY")) or default_proxy,
           "GOSUMDB": _clean(env.get("BOSS_GOSUMDB")) or default_sumdb}
    nosum = _clean(env.get("BOSS_GONOSUMDB"))
    if nosum:
        out["GONOSUMDB"] = ",".join(_split(nosum))
    return out


def maven_mirror(env: Mapping[str, str]) -> str:
    require_valid(env, ("BOSS_MAVEN_MIRROR", "BOSS_MAVEN_CREDENTIAL_REF"))
    mirror = _clean(env.get("BOSS_MAVEN_MIRROR"))
    if not mirror:
        return ""
    egress_url = _clean(env.get("BOSS_EGRESS_URL")).rstrip("/")
    if egress_url and _registry_auth_configured(env, "MAVEN"):
        return f"{egress_url}/maven/"
    return mirror


def self_hosted_git_hosts(env: Mapping[str, str]) -> dict[str, str]:
    """{hostname: provider} for configured self-hosted GHES and GitLab hosts (blocked from raw
    CONNECT so they must go through boss-egress's Git proxy)."""
    from ..identity import github_urls

    out: dict[str, str] = {}
    for var, provider in (
        ("BOSS_GITHUB_WEB_URL", "github"),
        ("BOSS_GITHUB_GIT_URL", "github"),
        ("BOSS_GITHUB_API_URL", "github-api"),
    ):
        value = _clean(env.get(var))
        if not value:
            continue
        try:
            check_url(var, value)
            host = (urlsplit(value).hostname or "").lower()
            if host and host not in (github_urls.PUBLIC_WEB_HOST, github_urls.PUBLIC_API_HOST):
                out[host] = provider
        except SettingError:
            continue
    gl = _clean(env.get("BOSS_GITLAB_BASE_URL"))
    if gl:
        try:
            check_url("BOSS_GITLAB_BASE_URL", gl)
            host = (urlsplit(gl).hostname or "").lower()
            has_gl_cfg = bool(
                _clean(env.get("BOSS_GITLAB_TOKEN"))
                or _clean(env.get("BOSS_GITLAB_PASSWORD"))
                or _clean(env.get("BOSS_GITLAB_REPOS"))
            )
            if host and (host != "gitlab.com" or has_gl_cfg):
                out[host] = "gitlab"
        except SettingError:
            pass
    return out


def registry_endpoints(env: Mapping[str, str]) -> list[tuple[str, int]]:
    """(host, port) of every configured registry or mirror: the fence allows these without the
    operator listing them again. Invalid values contribute nothing (the fence fails closed)."""
    out: list[tuple[str, int]] = []
    candidates = [_clean(env.get(n)) for n in URL_SETTINGS if n != "BOSS_GOPROXY"]
    candidates += [e for e in go_proxy_entries(_clean(env.get("BOSS_GOPROXY")))
                   if e.lower() not in GO_PROXY_LITERALS]
    sumdb = _clean(env.get("BOSS_GOSUMDB")).split()
    if len(sumdb) == 2:
        candidates.append(sumdb[1])
    elif len(sumdb) == 1 and "." in sumdb[0] and sumdb[0] != "sum.golang.org":
        candidates.append("https://" + sumdb[0].split("+")[0])
    for value in candidates:
        if not value:
            continue
        try:
            check_url("registry", value)
            parts = urlsplit(value)
            out.append((parts.hostname.lower(), parts.port or 443))  # type: ignore[union-attr]
        except SettingError:
            continue
    return sorted(set(out))


def allow_entries(env: Mapping[str, str], name: str) -> list[tuple[str, Optional[int]]]:
    """The valid entries of an allow list as (host or *.suffix, port or None for 443)."""
    out: list[tuple[str, Optional[int]]] = []
    for entry in _split(_clean(env.get(name))):
        try:
            _check_allow_entry(name, entry, private=name == "BOSS_EGRESS_PRIVATE_ALLOW")
        except SettingError:
            continue
        if entry.strip() == "*":
            continue
        host, port = parse_host_port(entry, default_port=0)
        out.append((host, port or None))
    return out


def upstream_proxy(env: Mapping[str, str]) -> Optional[tuple[str, int]]:
    value = _clean(env.get("BOSS_UPSTREAM_PROXY"))
    if not value:
        return None
    check_url("BOSS_UPSTREAM_PROXY", value, allow_http=True)
    parts = urlsplit(value)
    return parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80)  # type: ignore[union-attr]


#: What the evidence records for a setting BOSS refuses: never the value, which may hold a token.
REFUSED_ORIGIN = "refused (invalid setting)"


def _origin(name: str, url: str, *, allow_http: bool = False) -> Optional[str]:
    """scheme://host[:port] of a URL that passes check_url, else None. Only a value check_url
    takes ever gets an origin (no user info, no query); nothing after the host is kept (a path
    can name a private repository)."""
    try:
        check_url(name, url, allow_http=allow_http)
    except SettingError:
        return None
    parts = urlsplit(url)
    host = f"[{parts.hostname}]" if ":" in str(parts.hostname) else parts.hostname
    return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")


def ca_evidence(path: str = CA_CONTAINER_PATH,
                trust_env: Optional[Mapping[str, str]] = None) -> dict:
    """Which extra CA this container trusts: the certificates' SHA-256 fingerprints (public), and
    which trust variables point at the file. Never the certificates themselves."""
    import hashlib

    try:
        with open(path, "rb") as fh:
            data = fh.read(CA_MAX_BYTES + 1)
    except OSError:
        return {"configured": False}
    prints = []
    for block in _PEM_CERT.findall(data):
        try:
            der = ssl.PEM_cert_to_DER_cert(block.decode("ascii"))
        except (ValueError, UnicodeDecodeError):
            continue
        prints.append("sha256:" + hashlib.sha256(der).hexdigest()[:16])
    env = os.environ if trust_env is None else trust_env
    return {"configured": True, "path": path, "certificates": len(prints), "sha256": prints[:8],
            "trusted_by": [k for k in CA_ENV_KEYS if env.get(k) == path]}


def package_sources(env: Mapping[str, str], *, ca_path: str = CA_CONTAINER_PATH,
                    trust_env: Optional[Mapping[str, str]] = None) -> dict:
    """THE EVIDENCE of where a build's package managers fetch from (enterprise validation
    BUILD-03): for npm, pip, Go and Maven the index origin each is pointed at and whether it is
    the operator's mirror or the public default, the outbound proxy, and the CA they trust. Hosts
    and fingerprints only: no path, no credential (check_url refuses one in these settings)."""
    def one(name: str, default: str) -> dict:
        value = _clean(env.get(name))
        if not value:
            return {"origin": default, "from": "public default"}
        return {"origin": _origin(name, value) or REFUSED_ORIGIN, "from": name}

    def go() -> dict:
        value = _clean(env.get("BOSS_GOPROXY"))
        if not value:
            return {"origin": "https://proxy.golang.org", "from": "public default"}
        try:
            check_go_proxy(value)
        except SettingError:
            return {"origin": REFUSED_ORIGIN, "from": "BOSS_GOPROXY"}
        return {"origin": ",".join(e.lower() if e.lower() in GO_PROXY_LITERALS
                                   else str(_origin("BOSS_GOPROXY", e))
                                   for e in go_proxy_entries(value)), "from": "BOSS_GOPROXY"}

    def sumdb() -> str:
        value = _clean(env.get("BOSS_GOSUMDB"))
        if not value:
            return "sum.golang.org"
        if any(p.startswith("BOSS_GOSUMDB") for p in problems({"BOSS_GOSUMDB": value})):
            return REFUSED_ORIGIN
        return value.split()[0].split("+")[0]

    def proxy() -> Optional[str]:
        value = _clean(env.get("BOSS_UPSTREAM_PROXY"))
        if not value:
            return None
        origin = _origin("BOSS_UPSTREAM_PROXY", value, allow_http=True)
        if origin is None:
            return REFUSED_ORIGIN
        parts = urlsplit(value)
        return f"{parts.hostname}:{parts.port or (443 if parts.scheme == 'https' else 80)}"

    return {
        "npm": one("BOSS_NPM_REGISTRY", "https://registry.npmjs.org"),
        "pip": one("BOSS_PIP_INDEX_URL", "https://pypi.org"),
        "go": {**go(), "sumdb": sumdb()},
        "maven": one("BOSS_MAVEN_MIRROR", "https://repo.maven.apache.org"),
        "proxy": proxy(),
        "ca": ca_evidence(ca_path, trust_env),
    }


def package_sources_words(found: Mapping[str, object]) -> list[str]:
    """The evidence in lines a person reads in a build's diagnostics."""
    lines = []
    for key, label in (("npm", "npm, pnpm, yarn"), ("pip", "pip"), ("go", "Go modules"),
                       ("maven", "Maven")):
        item = found.get(key) or {}
        if isinstance(item, dict):
            extra = f", checksums {item['sumdb']}" if item.get("sumdb") else ""
            lines.append(f"{label}: {item.get('origin')} ({item.get('from')}){extra}")
    lines.append(f"outbound proxy: {found.get('proxy') or 'none'}")
    ca = found.get("ca") or {}
    if isinstance(ca, dict) and ca.get("configured"):
        lines.append(f"extra CA: {ca.get('certificates')} certificate(s) "
                     f"{' '.join(ca.get('sha256') or [])}; trusted through "
                     f"{', '.join(ca.get('trusted_by') or []) or 'no trust variable (check with-extra-ca)'}")
    else:
        lines.append("extra CA: none (the image's public roots only)")
    return lines


def bypasses_proxy(host: str, env: Mapping[str, str]) -> bool:
    """True when `host` is reached directly: BOSS's own services or BOSS_UPSTREAM_NO_PROXY."""
    host = host.lower().rstrip(".")
    for item in list(BOSS_NO_PROXY) + [i.lower() for i in _split(_clean(env.get("BOSS_UPSTREAM_NO_PROXY")))]:
        if item == "*":
            return True
        suffix = item.lstrip("*")
        if host == item or (suffix.startswith(".") and (host.endswith(suffix) or host == suffix[1:])):
            return True
        try:
            if ipaddress.ip_address(host) in ipaddress.ip_network(item, strict=False):
                return True
        except ValueError:
            pass
    return False


# ---- the installer's and doctor's entry point --------------------------------------------------

def read_env_file(path: str) -> dict[str, str]:
    """KEY=VALUE lines, literally (never sourced; a value may hold shell metacharacters)."""
    out: dict[str, str] = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            out.setdefault(key, value)
    return out


def set_env_line(path: str, key: str, value: str) -> None:
    """Replace every `key=` line of an env file (or append one), keeping every other line."""
    lines: list[str] = []
    found = False
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        for line in fh:
            if line.split("=", 1)[0].strip() == key and "=" in line:
                if not found:
                    lines.append(f"{key}={value}\n")
                found = True
                continue
            lines.append(line if line.endswith("\n") else line + "\n")
    if not found:
        lines.append(f"{key}={value}\n")
    tmp = f"{path}.enterprise.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as fh:
        fh.writelines(lines)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def remove_env_line(path: str, key: str) -> None:
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        lines = [line for line in fh if not (line.split("=", 1)[0].strip() == key and "=" in line)]
    tmp = f"{path}.enterprise.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as fh:
        fh.writelines(lines)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class Finalized(NamedTuple):
    problems: list
    recreate_ca_mount: bool     # the mount source was a directory: recreate the services using it


#: The services that mount the CA file (community-compose.yml); recreated when it was replaced.
CA_MOUNT_SERVICES = ("api", "worker", "runner", "egress", "model-gateway", "mcp-tools", "kg-mcp")


def _fix_boss_dir(directory: str) -> str:
    return (f"{directory} is not writable by this user (Docker, run as root, may have created it). "
            f'Run: sudo chown -R "$(id -u):$(id -g)" {directory}   then run this again')


def finalize_install(path: str, previous: Optional[str] = None) -> Finalized:
    """THE ONE STEP every lifecycle path runs on a new .env before it builds or replaces the live
    one (install.sh, remote.sh update):

    * take over the earlier name BOSS_BUILD_CA_FILE;
    * keep a narrowed fence narrow: when the PREVIOUS .env set BOSS_EGRESS_CONNECT_ALLOW (which
      used to replace the built-in hosts) and never chose BOSS_EGRESS_CONNECT_DEFAULTS, write
      BOSS_EGRESS_CONNECT_DEFAULTS=off — an upgrade never silently widens a security policy;
    * refuse any invalid value;
    * write the containers' copy of the CA (<install>/.boss/extra-ca.pem, mounted read-only at
      CA_CONTAINER_PATH with create_host_path: false) from BOSS_EXTRA_CA_FILE, or empty it when
      none is set. A DIRECTORY there (left by an older compose run) is replaced by the file and
      reported, because a container created over the directory fails its next restart: the
      caller force-recreates CA_MOUNT_SERVICES."""
    env = read_env_file(path)
    if not _clean(env.get("BOSS_EXTRA_CA_FILE")) and _clean(env.get("BOSS_BUILD_CA_FILE")):
        set_env_line(path, "BOSS_EXTRA_CA_FILE", _clean(env["BOSS_BUILD_CA_FILE"]))
    if previous and os.path.isfile(previous):
        old = read_env_file(previous)
        if (_clean(old.get("BOSS_EGRESS_CONNECT_ALLOW")) and not _clean(old.get("BOSS_EGRESS_CONNECT_DEFAULTS"))
                and not _clean(read_env_file(path).get("BOSS_EGRESS_CONNECT_DEFAULTS"))):
            set_env_line(path, "BOSS_EGRESS_CONNECT_DEFAULTS", "off")
    env = read_env_file(path)
    found = problems(env)
    if found:
        return Finalized(found, False)
    # An earlier build of this change passed the CA in the environment; never again.
    remove_env_line(path, "BOSS_EXTRA_CA_PEM_B64")
    ca_path = _clean(env.get("BOSS_EXTRA_CA_FILE"))
    data = b""
    if ca_path:
        with open(ca_path, "rb") as fh:
            data = fh.read()
    boss_dir = os.path.join(os.path.dirname(os.path.abspath(path)), os.path.dirname(CA_INSTALL_COPY))
    copy = os.path.join(os.path.dirname(os.path.abspath(path)), CA_INSTALL_COPY)
    recreate = False
    try:
        os.makedirs(boss_dir, exist_ok=True)
        if os.path.isdir(copy) and not os.path.islink(copy):
            if os.listdir(copy):
                return Finalized([f"{copy} is a directory with files in it, where BOSS keeps the CA copy. "
                                  f"Move it aside (sudo mv {copy} {copy}.old) and run this again"], False)
            os.rmdir(copy)
            recreate = True
        tmp = f"{copy}.{os.getpid()}"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)    # a CA certificate is public; every container role reads it
        os.replace(tmp, copy)
    except PermissionError:
        target = boss_dir if not os.access(boss_dir, os.W_OK) else copy
        if target == copy:
            return Finalized([f"{copy} cannot be replaced by this user. Run: sudo rm -r {copy}   "
                              "then run this again"], False)
        return Finalized([_fix_boss_dir(boss_dir)], False)
    return Finalized([], recreate)


def finalize(path: str, previous: Optional[str] = None) -> list[str]:
    return finalize_install(path, previous).problems


def _main(argv: list[str]) -> int:
    usage = ("usage: enterprise_network.py check ENV_FILE | finalize ENV_FILE [--previous OLD_ENV] | "
             "check-ca PEM_FILE | summary ENV_FILE")
    previous = None
    if len(argv) == 4 and argv[0] == "finalize" and argv[2] == "--previous":
        previous, argv = argv[3], argv[:2]
    if len(argv) != 2 or argv[0] not in ("check", "finalize", "check-ca", "summary"):
        print(usage, file=sys.stderr)
        return 2
    command, path = argv
    if command == "check-ca":
        try:
            check_ca_file(path)
        except SettingError as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0
    if command == "finalize":
        try:
            result = finalize_install(path, previous)
        except OSError as exc:
            print(f"cannot update {path}: {exc.strerror}", file=sys.stderr)
            return 2
        for message in result.problems:
            print(message, file=sys.stderr)
        if not result.problems:
            for message in warnings(read_env_file(path)):
                print(f"warning: {message}", file=sys.stderr)
            if result.recreate_ca_mount:
                # stdout, one word: install.sh and remote.sh force-recreate CA_MOUNT_SERVICES.
                print("recreate-ca-mount")
        return 1 if result.problems else 0
    try:
        env = read_env_file(path)
    except OSError as exc:
        print(f"cannot read {path}: {exc.strerror}", file=sys.stderr)
        return 2
    found = problems(env)
    if command == "check":
        for message in found:
            print(message, file=sys.stderr)
        return 1 if found else 0
    # summary: one line per configured setting, names and hosts only (never a path's contents).
    if found:
        for message in found:
            print("bad " + message)
    configured = [n for n in SETTINGS if _clean(env.get(n))
                  and not (n == "BOSS_EGRESS_CONNECT_DEFAULTS"
                           and _clean(env.get(n)).lower() in ("on", "1", "true", "yes"))]
    if not configured:
        print("ok enterprise network: not configured (public registries, no proxy, no extra CA)")
        return 1 if found else 0
    hosts = ", ".join(f"{h}:{p}" for h, p in registry_endpoints(env)) or "none"
    print(f"ok enterprise network: {', '.join(configured)} set; registry hosts the fence allows: {hosts}")
    copy = os.path.join(os.path.dirname(os.path.abspath(path)), CA_INSTALL_COPY)
    if _clean(env.get("BOSS_EXTRA_CA_FILE")) and not (os.path.isfile(copy) and os.path.getsize(copy)):
        print(f"bad BOSS_EXTRA_CA_FILE is set but the containers have no copy of it ({CA_INSTALL_COPY}): "
              "run `boss upgrade`")
    for message in warnings(env):
        print("warn " + message)
    return 1 if found else 0


if __name__ == "__main__":  # pragma: no cover - exercised through install.sh and its tests
    sys.exit(_main(sys.argv[1:]))
