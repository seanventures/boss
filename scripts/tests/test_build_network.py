"""Image builds behind a company network: the extra CA, the mirrors, the proxy — and no TLS-off.

The TLS fixture and the Node cases came from an enterprise install (a TLS-inspecting gateway made
`npm install -g` fail during `docker build`). The fix there covered Node only; the same build also
downloads with apt, curl, pip and Python's urllib (the JDK and Go). So the wrapper now gives every
downloader the CA, ADDED to the system trust, and every networked RUN in Dockerfile.community goes
through it. A registry URL is a build argument, which `docker history` keeps, so the wrapper also
refuses one that carries a credential. There is no switch that turns verification off.
"""
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import threading

import pytest


ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / "scripts/install/build-network.sh"
DOCKERFILE = ROOT / "Dockerfile.community"
SECRET = "s3cr3t-never-printed"


@pytest.fixture
def tls_endpoint(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL is required for the TLS integration test")
    certificate = tmp_path / "test-ca.pem"
    private_key = tmp_path / "test-key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(private_key), "-out", str(certificate), "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
    ], check=True, capture_output=True, timeout=30)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # A length, so a client reads the body to its end and not to the connection's close:
            # the server closes without a TLS close_notify, which OpenSSL 3 curl (CI's) reports as
            # "unexpected eof while reading" (exit 56).
            self.send_response(200)
            self.send_header("Content-Length", "8")
            self.end_headers()
            self.wfile.write(b"verified")

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, private_key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield certificate, server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _env(tmp_path, ca: Path, **extra) -> dict:
    environment = dict(os.environ)
    for name in ("NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED", "NODE_OPTIONS", "SSL_CERT_FILE",
                 "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PIP_CERT", "GIT_SSL_CAINFO", "HTTPS_PROXY",
                 "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy", "BOSS_NPM_REGISTRY",
                 "BOSS_PIP_INDEX_URL", "BOSS_UPSTREAM_PROXY", "BOSS_UPSTREAM_NO_PROXY",
                 "BOSS_PLAYWRIGHT_DOWNLOAD_HOST", "npm_config_registry", "YARN_NPM_REGISTRY_SERVER",
                 "BOSS_UPSTREAM_HTTP_PROXY", "BOSS_TOOLCHAIN_MIRROR_URL", "BOSS_JDK_DOWNLOAD_BASE_URL",
                 "BOSS_MAVEN_DOWNLOAD_BASE_URL", "BOSS_GRADLE_DOWNLOAD_BASE_URL", "BOSS_GO_DOWNLOAD_BASE_URL",
                 "BOSS_BUILD_NPMRC_SECRET", "BOSS_BUILD_PIP_CONF_SECRET",
                 "npm_config_userconfig", "PIP_CONFIG_FILE"):
        environment.pop(name, None)
    environment["BOSS_BUILD_CA_SECRET"] = str(ca)
    environment["BOSS_BUILD_NETWORK_DIR"] = str(tmp_path / "net")
    # Never the machine's own /etc/apt: with an https proxy and no plain-http one the wrapper
    # moves Debian apt sources to https, and a test sourcing it as root must redirect that.
    environment["BOSS_BUILD_APT_SOURCES_DIR"] = str(tmp_path / "apt")
    environment.update(extra)
    return environment


@pytest.mark.parametrize("trust,hostname,expected", [
    ("missing", "localhost", 1),
    ("empty", "localhost", 1),
    ("approved", "localhost", 0),
    ("approved", "127.0.0.1", 1),
])
def test_build_ca_keeps_certificate_and_hostname_verification(
    tls_endpoint, tmp_path, trust, hostname, expected,
):
    if not shutil.which("node"):
        pytest.skip("Node is required for the Node TLS case")
    certificate, port = tls_endpoint
    chosen = certificate if trust == "approved" else tmp_path / trust
    if trust == "empty":
        chosen.touch()
    script = """
require('https').get(process.argv[1], {family: 4}, response => {
    response.resume();
    response.on('end', () => process.exit(response.statusCode === 200 ? 0 : 2));
}).on('error', error => { console.error(error.code); process.exit(1); });
"""
    result = subprocess.run([
        "sh", str(WRAPPER), "node", "-e", script, f"https://{hostname}:{port}",
    ], env=_env(tmp_path, chosen), text=True, capture_output=True, timeout=15)
    assert result.returncode == expected, result.stdout + result.stderr
    if hostname == "127.0.0.1":
        assert "ERR_TLS_CERT_ALTNAME_INVALID" in result.stderr
    elif expected:
        assert "SELF_SIGNED_CERT" in result.stderr


@pytest.mark.parametrize("hostname,expected", [("localhost", 0), ("127.0.0.1", 1)])
def test_python_urllib_and_pip_trust_the_ca_with_host_names_still_checked(tls_endpoint, tmp_path, hostname, expected):
    """The JDK/Go downloads (urllib) and pip (PIP_CERT/REQUESTS_CA_BUNDLE) see the same bundle."""
    certificate, port = tls_endpoint
    script = ("import os, sys, urllib.request\n"
              "assert os.environ['PIP_CERT'] == os.environ['SSL_CERT_FILE'] == os.environ['REQUESTS_CA_BUNDLE']\n"
              "urllib.request.urlopen(sys.argv[1], timeout=10).read()\n")
    result = subprocess.run(["sh", str(WRAPPER), "python3", "-c", script, f"https://{hostname}:{port}/"],
                            env=_env(tmp_path, certificate), text=True, capture_output=True, timeout=20)
    assert result.returncode == expected, result.stderr
    no_ca = subprocess.run(["sh", str(WRAPPER), "python3", "-c",
                            "import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=10)",
                            f"https://localhost:{port}/"], env=_env(tmp_path, tmp_path / "none"),
                           text=True, capture_output=True, timeout=20)
    assert no_ca.returncode != 0 and "CERTIFICATE_VERIFY_FAILED" in no_ca.stderr


def test_curl_trusts_the_ca_and_the_public_roots_are_kept(tls_endpoint, tmp_path):
    if not shutil.which("curl"):
        pytest.skip("curl is required")
    certificate, port = tls_endpoint
    result = subprocess.run(["sh", str(WRAPPER), "sh", "-c",
                             'curl -sS -o /dev/null "$1" && cat "$CURL_CA_BUNDLE"', "-", f"https://localhost:{port}/"],
                            env=_env(tmp_path, certificate), text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    bundle = result.stdout
    assert certificate.read_text().strip() in bundle
    # ADDED, not replacing: the system's public roots are in the same bundle.
    assert bundle.count("BEGIN CERTIFICATE") > 1


@pytest.mark.parametrize("name", ["BOSS_NPM_REGISTRY", "BOSS_PIP_INDEX_URL", "BOSS_PLAYWRIGHT_DOWNLOAD_HOST",
                                  "BOSS_TOOLCHAIN_MIRROR_URL", "BOSS_JDK_DOWNLOAD_BASE_URL",
                                  "BOSS_MAVEN_DOWNLOAD_BASE_URL", "BOSS_GRADLE_DOWNLOAD_BASE_URL",
                                  "BOSS_GO_DOWNLOAD_BASE_URL",
                                  "BOSS_UPSTREAM_PROXY", "BOSS_UPSTREAM_HTTP_PROXY"])
@pytest.mark.parametrize("value", [f"https://user:{SECRET}@mirror.example.com/x/",
                                   f"https://mirror.example.com/x/?token={SECRET}",
                                   f"ftp://mirror.example.com/{SECRET}/"])
def test_a_credential_in_a_build_url_stops_the_build_before_history_keeps_it(tmp_path, name, value):
    result = subprocess.run(["sh", str(WRAPPER), "true"], env=_env(tmp_path, tmp_path / "none", **{name: value}),
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 64
    assert name in result.stderr and SECRET not in result.stderr + result.stdout


def test_a_private_key_is_never_used_as_the_ca(tmp_path):
    key = tmp_path / "bundle.pem"
    key.write_text("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
                   "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")
    result = subprocess.run(["sh", str(WRAPPER), "true"], env=_env(tmp_path, key), text=True,
                            capture_output=True, timeout=10)
    assert result.returncode == 64 and "private key" in result.stderr


def test_sourced_it_sets_the_mirrors_and_proxy_without_changing_the_shell(tmp_path):
    script = (f'. "{WRAPPER}" && case $- in *e*) echo errexit-leaked;; esac; '
              'echo "$npm_config_registry|$npm_config_strict_ssl|$YARN_NPM_REGISTRY_SERVER|$PIP_INDEX_URL|'
              '$PLAYWRIGHT_DOWNLOAD_HOST|$HTTPS_PROXY|${http_proxy-unset}|$NO_PROXY"; '
              'echo "${UNSET_VAR_OK:-unset-is-fine}"')
    env = _env(tmp_path, tmp_path / "none", BOSS_NPM_REGISTRY="https://npm.example.com/r/",
               BOSS_PIP_INDEX_URL="https://pypi.example.com/simple",
               BOSS_PLAYWRIGHT_DOWNLOAD_HOST="https://pw.example.com/",
               BOSS_UPSTREAM_PROXY="http://proxy.example.com:8080", BOSS_UPSTREAM_NO_PROXY=".example.com")
    result = subprocess.run(["sh", "-c", script], env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "https://npm.example.com/r/|true|https://npm.example.com/r/|https://pypi.example.com/simple|"
        "https://pw.example.com|http://proxy.example.com:8080|unset|.example.com", "unset-is-fine"]
    explicit = subprocess.run(["sh", "-c", f'. "{WRAPPER}" && echo "$HTTP_PROXY|$http_proxy"'],
                              env=_env(tmp_path, tmp_path / "none", BOSS_UPSTREAM_HTTP_PROXY="http://p.example.com:3128"),
                              text=True, capture_output=True, timeout=10)
    assert explicit.stdout.strip() == "http://p.example.com:3128|http://p.example.com:3128"
    empty = subprocess.run(["sh", "-c", f'. "{WRAPPER}" && echo "[${{HTTPS_PROXY-unset}}][${{npm_config_registry-unset}}]"'],
                           env=_env(tmp_path, tmp_path / "none"), text=True, capture_output=True, timeout=10)
    assert empty.stdout.strip() == "[unset][unset]"           # an empty setting never reaches a tool


def test_build_registry_secrets_are_exported_only_when_non_empty(tmp_path):
    npmrc = tmp_path / "npmrc"
    pipconf = tmp_path / "pip.conf"
    npmrc.write_text("//npm.example.com/:_authToken=tok\n")
    pipconf.write_text("[global]\nindex-url = https://pypi.example.com/simple\n")
    script = f'. "{WRAPPER}" && echo "${{npm_config_userconfig-unset}}|${{PIP_CONFIG_FILE-unset}}"'
    res = subprocess.run(
        ["sh", "-c", script],
        env=_env(tmp_path, tmp_path / "none",
                 BOSS_BUILD_NPMRC_SECRET=str(npmrc), BOSS_BUILD_PIP_CONF_SECRET=str(pipconf)),
        text=True, capture_output=True, timeout=10,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == f"{npmrc}|{pipconf}"

    empty_npmrc = tmp_path / "empty-npmrc"
    empty_npmrc.touch()
    res_empty = subprocess.run(
        ["sh", "-c", script],
        env=_env(tmp_path, tmp_path / "none",
                 BOSS_BUILD_NPMRC_SECRET=str(empty_npmrc),
                 BOSS_BUILD_PIP_CONF_SECRET=str(tmp_path / "missing-pip.conf")),
        text=True, capture_output=True, timeout=10,
    )
    assert res_empty.returncode == 0, res_empty.stderr
    assert res_empty.stdout.strip() == "unset|unset"


def test_toolchain_mirror_args_and_registry_buildkit_secrets_in_dockerfile():
    text = DOCKERFILE.read_text()
    stage = lambda name: text.split(f" AS {name}\n", 1)[1].split("\nFROM ", 1)[0]  # noqa: E731
    java_stage = stage("toolchains-java")
    go_stage = stage("toolchains-go")
    base_stage = stage("python-base")
    for arg in ("BOSS_TOOLCHAIN_MIRROR_URL", "BOSS_JDK_DOWNLOAD_BASE_URL",
                "BOSS_MAVEN_DOWNLOAD_BASE_URL", "BOSS_GRADLE_DOWNLOAD_BASE_URL"):
        assert f"ARG {arg}=" in java_stage
        assert arg not in base_stage
    for arg in ("BOSS_TOOLCHAIN_MIRROR_URL", "BOSS_GO_DOWNLOAD_BASE_URL"):
        assert f"ARG {arg}=" in go_stage
        assert arg not in base_stage
    assert "sha256sum -c -" in java_stage and "sha512sum -c -" in java_stage
    assert "sha256sum -c -" in go_stage
    assert not re.search(r"^(ARG|ENV) .*(NPMRC|PIP_CONF|boss_build_npmrc|boss_build_pip_conf)", text, re.M)
    for stage_name in ("pydeps", "pydeps-agent", "python-browser", "toolchains-security"):
        assert "--mount=type=secret,id=boss_build_pip_conf" in stage(stage_name), stage_name
    for stage_name in ("python-runtime", "web-builder"):
        assert "--mount=type=secret,id=boss_build_npmrc" in stage(stage_name), stage_name
    # The console image installs nothing from a registry (security audit D-07): it copies Next's
    # standalone server from web-builder, so it needs no registry credentials either.
    assert not re.search(r"\b(npm|pnpm) (ci|install)\b", stage("web")), "web"


# ---- the Dockerfile, as a class -------------------------------------------------------------------

def _runs() -> list[tuple[str, str]]:
    """(stage, RUN instruction with continuations joined) for every RUN."""
    stage, out = "", []
    for block in re.split(r"\n(?=[A-Z]+ )", DOCKERFILE.read_text()):
        if block.startswith("FROM "):
            stage = block.split(" AS ")[-1].strip() if " AS " in block else block
        if block.startswith("RUN "):
            code = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("#"))
            out.append((stage, code.replace("\\\n", " ")))
    return out


NETWORK = re.compile(r"apt-get update|apt-get install|npm (?:install|ci)|pnpm install|pip install|"
                     r"\bcurl\b|urlretrieve|playwright install")
MOUNTS = ("--mount=type=secret,id=boss_build_ca",
          "--mount=type=bind,source=scripts/install/build-network.sh,target=/usr/local/libexec/boss-build-network",
          "--mount=type=tmpfs,target=/run/boss-build-network")


def test_every_networked_build_step_goes_through_the_network_wrapper():
    networked = [(stage, run) for stage, run in _runs() if NETWORK.search(run)]
    assert len(networked) >= 10
    for stage, run in networked:
        for mount in MOUNTS:
            assert mount in run, f"{stage}: {run[:120]} lacks {mount}"
        assert ". /usr/local/libexec/boss-build-network && " in run, f"{stage}: {run[:120]}"


def test_the_wrapper_and_the_ca_never_become_part_of_an_image():
    text = DOCKERFILE.read_text()
    assert not re.search(r"^COPY .*build-network", text, re.M)
    assert not re.search(r"^(ARG|ENV) .*(CA_FILE|CA_PEM|boss_build_ca)", text, re.M)


def test_there_is_no_switch_that_turns_tls_verification_off():
    checked = [DOCKERFILE, WRAPPER, ROOT / "scripts/install/with-extra-ca.sh",
               ROOT / "scripts/install/community-compose.yml", ROOT / "install.sh",
               ROOT / "scripts/install/restore_preserved_env.sh"]
    banned = re.compile(r"NODE_TLS_REJECT_UNAUTHORIZED|strict[-_]ssl[= ]*false|INSECURE_TLS|"
                        r"--insecure\b|trusted-host|PIP_TRUSTED_HOST=|GIT_SSL_NO_VERIFY|sslVerify|"
                        r"Acquire::https::Verify|CERT_NONE", re.I)
    for path in checked:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            assert not banned.search(line), f"{path.name}:{number}: {line.strip()}"


def test_registry_arguments_are_declared_late_so_a_change_rebuilds_only_from_there():
    text = DOCKERFILE.read_text()
    stage = lambda name: text.split(f" AS {name}\n", 1)[1].split("\nFROM ", 1)[0]  # noqa: E731
    # Each mirror is declared in the stage that downloads from it, right before that step
    # (BOSSAPP-1458 split the runtime into python-base -> python-browser -> python-runtime).
    base, browser, runtime = stage("python-base"), stage("python-browser"), stage("python-runtime")
    assert "BOSS_NPM_REGISTRY" not in base and "BOSS_NPM_REGISTRY" not in browser
    assert runtime.index("ARG BOSS_NPM_REGISTRY=") > runtime.index("apt-get install")
    assert runtime.index("ARG BOSS_NPM_REGISTRY=") < runtime.index("npm ci --prefix /opt/boss-clis")
    # pip's mirror reaches only the dependency stages (copied into each image LAST) and the
    # browser stage's throwaway download venv: a change to it never rebuilds the user, the CLIs or
    # the toolchains.
    assert "BOSS_PIP_INDEX_URL" not in base and "BOSS_PIP_INDEX_URL" not in runtime
    for name in ("pydeps", "pydeps-agent"):
        deps = stage(name)
        assert deps.index("ARG BOSS_PIP_INDEX_URL=") < deps.index("pip install"), name
    assert browser.index("ARG BOSS_PLAYWRIGHT_DOWNLOAD_HOST=") < browser.index("playwright install")


def test_the_coding_clis_come_from_a_lockfile_with_integrity_for_every_package():
    text = DOCKERFILE.read_text()
    assert "npm install -g" not in text and "npm install --global" not in text
    for lock_dir, prefix in (("scripts/install/cli-lock", "/opt/boss-clis"),
                             ("scripts/install/cli-lock/pnpm", "/opt/boss-pnpm"),
                             ("scripts/install/cli-lock/npm", "/opt/boss-npm")):
        manifest = json.loads((ROOT / lock_dir / "package.json").read_text())
        lock = json.loads((ROOT / lock_dir / "package-lock.json").read_text())
        assert f"npm ci --prefix {prefix}" in text
        for name, version in manifest["dependencies"].items():
            assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"{name} must be an exact version"
            assert lock["packages"][f"node_modules/{name}"]["version"] == version, name
        for path, entry in lock["packages"].items():
            # A bundled dependency (npm ships its own inside its tarball) is covered by the
            # integrity of the package that bundles it, which must itself be checked.
            if path and entry.get("inBundle"):
                parent = path
                while lock["packages"][parent].get("inBundle"):
                    parent = parent.rsplit("/node_modules/", 1)[0]
                assert lock["packages"][parent].get("integrity", "").startswith("sha512-"), path
                continue
            if path:
                assert entry.get("integrity", "").startswith("sha512-"), path
                assert entry.get("resolved", "").startswith("https://registry.npmjs.org/"), path


# ---- apt over https when plain http has no way out ----------------------------------------------

DEB822 = """Types: deb
URIs: http://deb.debian.org/debian
Suites: bookworm bookworm-updates
Components: main

Types: deb
URIs: http://deb.debian.org/debian-security
Suites: bookworm-security
Components: main
"""

CLASSIC = """deb http://deb.debian.org/debian bookworm main
deb http://security.debian.org/debian-security bookworm-security main
deb http://third-party.example.com/apt stable main
"""


def _apt_dir(tmp_path) -> Path:
    apt = tmp_path / "apt"
    (apt / "sources.list.d").mkdir(parents=True)
    (apt / "sources.list").write_text(CLASSIC)
    (apt / "sources.list.d" / "debian.sources").write_text(DEB822)
    return apt


def test_an_https_only_proxy_moves_debian_apt_to_https_and_touches_nothing_else(tmp_path):
    """A cloud box or locked-down egress whose only way out is an https (CONNECT) proxy cannot
    fetch apt's plain-http mirror at all: the wrapper moves the DEBIAN sources to the same mirror
    over https — never a third party's repository — and doing it twice changes nothing."""
    apt = _apt_dir(tmp_path)
    env = _env(tmp_path, tmp_path / "none", BOSS_UPSTREAM_PROXY="http://proxy.example.com:8080")
    expected_classic = """deb https://deb.debian.org/debian bookworm main
deb https://security.debian.org/debian-security bookworm-security main
deb http://third-party.example.com/apt stable main
"""
    for _ in range(2):  # idempotent
        result = subprocess.run(["sh", str(WRAPPER), "true"], env=env, text=True,
                                capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr
        # Byte-for-byte: the two Debian hosts move to https, the third party is not ours to change.
        assert (apt / "sources.list").read_text() == expected_classic
        assert (apt / "sources.list.d" / "debian.sources").read_text() == \
            DEB822.replace("http://deb", "https://deb")


@pytest.mark.parametrize("extra", [
    {},                                                                  # no proxy at all
    {"BOSS_UPSTREAM_PROXY": "http://proxy.example.com:8080",             # a plain-http proxy too:
     "BOSS_UPSTREAM_HTTP_PROXY": "http://proxy.example.com:8080"},       # the operator chose it
    {"BOSS_UPSTREAM_HTTP_PROXY": "http://proxy.example.com:8080"},
])
def test_apt_sources_are_kept_when_plain_http_has_a_way_out(tmp_path, extra):
    apt = _apt_dir(tmp_path)
    result = subprocess.run(["sh", str(WRAPPER), "true"],
                            env=_env(tmp_path, tmp_path / "none", **extra),
                            text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (apt / "sources.list").read_text() == CLASSIC
    assert (apt / "sources.list.d" / "debian.sources").read_text() == DEB822


def test_the_apt_rewrite_never_reaches_the_machines_own_etc(tmp_path):
    """Sourced outside an image build (a test, a curious shell), the wrapper takes the apt
    sources directory from BOSS_BUILD_APT_SOURCES_DIR; the test harness always sets it."""
    text = WRAPPER.read_text()
    assert 'BOSS_BUILD_APT_SOURCES_DIR:-/etc/apt' in text
    assert "s|http://deb\\.debian\\.org|https://deb.debian.org|g" in text


def test_apt_gets_the_extra_ca_even_without_a_system_store(tmp_path):
    """node-slim ships no trust store at all (ca-certificates is not installed): once its apt
    sources moved to https, apt must still verify. The extra CA alone becomes apt's CAInfo —
    behind a TLS-inspecting proxy that is what every connection presents — while the other
    tools keep their own defaults exactly as before."""
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIFixtureOnly\n-----END CERTIFICATE-----\n")
    script = f'. "{WRAPPER}" && echo "${{APT_CONFIG-unset}}|${{SSL_CERT_FILE-unset}}|${{CURL_CA_BUNDLE-unset}}"'
    env = _env(tmp_path, ca, BOSS_BUILD_SYSTEM_CA_FILE=str(tmp_path / "no-such-store"))
    result = subprocess.run(["sh", "-c", script], env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    apt_config, ssl_file, curl_bundle = result.stdout.strip().split("|")
    assert apt_config != "unset"
    assert ssl_file == "unset" and curl_bundle == "unset"    # tools keep their defaults
    bundle = Path(re.search(r'"(.+)"', Path(apt_config).read_text()).group(1))
    assert bundle.read_text().strip() == ca.read_text().strip()


def test_with_a_system_store_apt_and_every_tool_get_system_plus_extra(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIFixtureOnly\n-----END CERTIFICATE-----\n")
    system = tmp_path / "system.pem"
    system.write_text("-----BEGIN CERTIFICATE-----\nMIISystemRoots\n-----END CERTIFICATE-----\n")
    script = f'. "{WRAPPER}" && echo "${{APT_CONFIG-unset}}|${{SSL_CERT_FILE-unset}}"'
    env = _env(tmp_path, ca, BOSS_BUILD_SYSTEM_CA_FILE=str(system))
    result = subprocess.run(["sh", "-c", script], env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    apt_config, ssl_file = result.stdout.strip().split("|")
    assert apt_config != "unset" and ssl_file != "unset"
    text = Path(ssl_file).read_text()
    assert "MIISystemRoots" in text and "MIIFixtureOnly" in text
