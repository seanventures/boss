"""The reference deployments (Phase 6): single VM, Kubernetes, air-gapped.

What is checked here, offline (no Docker, no cluster, no network):

  * SIZING HAS ONE SOURCE. The single-VM sizing table, the Helm chart's values-size-{8,16,32}gb.yaml
    and the chart's default component memory are generated from host_sizing.py (#644) by
    deploy/gen_reference.py; a profile change not carried into them fails here. The caps of each
    profile fit the machine they are for.
  * THE CHART COVERS EVERY COMPOSE SERVICE, with the same image and the same command, so a service
    added to (or changed in) scripts/install/community-compose.yml without the chart fails here.
  * CREDENTIALS ARE SECRET REFERENCES ONLY: the chart renders no Secret, and every credential-named
    variable comes from a secretKeyRef.
  * THE AIR-GAP SCRIPTS make no outbound call: export never pulls BOSS's own images, import never
    pulls at all and refuses a public registry, a damaged bundle is refused before anything loads,
    the local registry runs with --pull never, and install.sh's preloaded mode checks the images
    and skips the build and its network probes.
  * The rendered chart (when helm is on PATH; CI's deploy job has it): every pod is covered by a
    default-deny NetworkPolicy, and the air-gapped values pull every image from the local registry
    and open no rule to the internet.
"""
from __future__ import annotations

import json
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/boss"
COMPOSE = ROOT / "scripts/install/community-compose.yml"
AIRGAP = ROOT / "deploy/airgap"
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
HELM = shutil.which("helm")

sys.path.insert(0, str(ROOT / "deploy"))
import gen_reference  # noqa: E402


def _values() -> dict:
    return yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _resolve(value):
    if isinstance(value, list):
        return [_resolve(v) for v in value]
    return gen_reference._resolve(str(value))


def _mb(text: str) -> int:
    assert text.endswith("Mi"), text
    return int(text[:-2])


# --------------------------------------------------------------------------------------------- #
# Sizing
# --------------------------------------------------------------------------------------------- #

def test_generated_files_are_current() -> None:
    result = subprocess.run([sys.executable, str(ROOT / "deploy/gen_reference.py"), "--check"],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_default_component_memory_is_the_16gb_profile() -> None:
    values = _values()
    subchart = yaml.safe_load((CHART / "charts/postgres/values.yaml").read_text(encoding="utf-8"))
    for path, resources in gen_reference.chart_memory("16").items():
        if path in ("api", "worker"):
            continue  # the HA defaults; values-size-*.yaml set them per profile
        if path == "postgres":
            got = subchart["resources"]
        else:
            got = values["components"][path.split(".", 1)[1]]["resources"]
        assert got["limits"]["memory"] == resources["limits"]["memory"], path
        assert got["requests"]["memory"] == resources["requests"]["memory"], path


@pytest.mark.parametrize("profile", ["8", "16", "32"])
def test_each_profile_fits_the_machine_it_is_for(profile: str) -> None:
    sizing = gen_reference.load_sizing()
    memory = gen_reference.chart_memory(profile)
    values = _values()
    running = {"api", "worker", "postgres"} | {
        f"components.{key}" for key, c in values["components"].items() if c["enabled"]}
    total = sum(_mb(r["limits"]["memory"]) for path, r in memory.items() if path in running)
    total_mb = gen_reference.PROFILE_MB[profile]
    assert total + sizing.headroom_mb(total_mb) <= total_mb, (profile, total)
    # The api pod keeps the control plane's floor; the builds' room is the build runner's.
    assert _mb(memory["api"]["limits"]["memory"]) == sizing.API_RUN_MIN_MB
    plan = sizing.plan(total_mb, dev=False, monitoring=True)
    runner = _mb(memory["components.buildRunner"]["limits"]["memory"])
    assert runner + sizing.API_RUN_MIN_MB == plan.api_mb


def test_single_vm_doc_states_the_profiles() -> None:
    text = (ROOT / "docs/deploy/SINGLE_VM.md").read_text(encoding="utf-8")
    assert gen_reference.sizing_table() in text
    for size in ("8 GB", "16 GB", "32 GB"):
        assert size in text


# --------------------------------------------------------------------------------------------- #
# The chart covers compose
# --------------------------------------------------------------------------------------------- #

def test_the_chart_covers_every_compose_service() -> None:
    compose = set(_compose()["services"])
    covered = {"api", "worker", "db"}  # api/worker templates; db = charts/postgres or external
    covered |= {c["composeService"] for c in _values()["components"].values()}
    assert compose - covered == set(), f"compose services with no chart component: {compose - covered}"
    assert covered - compose == set(), f"chart components with no compose service: {covered - compose}"


def test_each_component_runs_the_compose_image_and_command() -> None:
    services = _compose()["services"]
    for key, c in _values()["components"].items():
        svc = services[c["composeService"]]
        image = _resolve(svc["image"])
        repo, _, tag = image.rpartition(":")
        assert c["image"]["repository"] == repo, key
        if tag == gen_reference.LOCAL_TAG:
            assert "tag" not in c["image"], f"{key}: BOSS's own image takes the release tag"
        else:
            assert c["image"]["tag"] == tag, key
        want = _resolve(svc.get("entrypoint") or []) + _resolve(svc.get("command") or [])
        got = list(c.get("command") or []) + list(c.get("args") or [])
        if want:
            assert got == want, f"{key}: chart runs {got}, compose runs {want}"
        for port in c.get("ports") or []:
            assert isinstance(port["port"], int)


#: Fixed compose settings the chart does not carry, and why.
_NOT_CARRIED = {
    "BOSS_SELF_FIX_SOURCE": "a bind mount of the install's own checkout (single VM only)",
    "BOSS_LOCAL_IMPORT_ROOT": "a bind mount of a host folder (single VM only)",
    "BOSS_EGRESS_SERVICE_KEY_FILE": "the chart gives BOSS_EGRESS_SERVICE_KEY from the Secret instead",
    "BOSS_WORKER_ID": "each worker pod's name (worker-deployment.yaml)",
    "BOSS_DB_OWNER_URL": "compose blanks it for the build runner; the chart never gives it one",
    "BOSS_ACCOUNT_CONNECT_URL": "empty in compose",
}


def test_every_fixed_compose_setting_reaches_the_pods() -> None:
    """A path or switch compose sets for a BOSS service (BOSS_ARTIFACTS_DIR, PYTHONPATH, ...)
    is set by the chart too: the kind install crashed on /app/artifacts when it was not."""
    configmap = (CHART / "templates/configmap.yaml").read_text(encoding="utf-8")
    values = _values()
    by_service = {c["composeService"]: c for c in values["components"].values()}
    services = _compose()["services"]
    for name in ("api", "worker", "build-runner", "egress", "model-gateway", "mcp-tools", "kg-mcp"):
        env = services[name].get("environment") or {}
        component_env = (by_service.get(name) or {}).get("env") or {}
        for key, value in env.items():
            if value is None or "${" in str(value) or key in _NOT_CARRIED:
                continue
            carried = re.search(rf"^\s*{re.escape(key)}:", configmap, re.M) or key in component_env
            assert carried, f"compose {name} sets {key}={value!r}; the chart does not"
            if key in component_env:
                assert str(component_env[key]) == str(value), (name, key)


def test_postgres_subchart_initdb_matches_the_installer() -> None:
    src = sorted((ROOT / "scripts/install/initdb").glob("*.sql"))
    dst = sorted((CHART / "charts/postgres/files/initdb").glob("*.sql"))
    assert [p.name for p in src] == [p.name for p in dst]
    for a, b in zip(src, dst):
        assert a.read_text(encoding="utf-8") == b.read_text(encoding="utf-8"), b.name
    assert _resolve(_compose()["services"]["db"]["image"]) == "boss-community-db:" + yaml.safe_load(
        (CHART / "charts/postgres/values.yaml").read_text(encoding="utf-8"))["image"]["tag"]


_CREDENTIAL = re.compile(r"(PASSWORD|TOKEN|SECRET|API_KEY|_KEY$|DB_CONNECTION_URI)")


def _credential_name(name: str) -> bool:
    return bool(_CREDENTIAL.search(name)) and not name.endswith(("_FILE", "_URL", "_REF"))


def test_no_credential_is_a_literal_value_in_the_chart_values() -> None:
    values = _values()
    for key, c in values["components"].items():
        for name in (c.get("env") or {}):
            assert not _credential_name(name), f"components.{key}.env.{name}: use secretEnv"
    for name in (values.get("bossEnv") or {}):
        assert not _credential_name(name), f"bossEnv.{name}: use a Secret reference"
    for extra in ("values-airgapped.yaml", "values-size-8gb.yaml"):
        data = yaml.safe_load((CHART / extra).read_text(encoding="utf-8"))
        for name in (data.get("bossEnv") or {}):
            assert not _credential_name(name), f"{extra}: bossEnv.{name}"


# --------------------------------------------------------------------------------------------- #
# The rendered chart (helm on PATH)
# --------------------------------------------------------------------------------------------- #

def _render(*values_files: str, sets: tuple[str, ...] = ()) -> list[dict]:
    if not HELM:
        pytest.skip("helm is not on PATH (CI's deploy job installs it)")
    cmd = [HELM, "template", "t", str(CHART)]
    for f in values_files:
        cmd += ["-f", str(CHART / f)]
    for s in sets:
        cmd += ["--set", s]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _pods(docs: list[dict]):
    for d in docs:
        if d["kind"] in ("Deployment", "StatefulSet"):
            yield d, d["spec"]["template"]


def test_rendered_chart_holds_no_secret_and_only_secret_references() -> None:
    docs = _render("ci/all-components-values.yaml")
    assert not [d for d in docs if d["kind"] == "Secret"], "the chart must never render a Secret"
    for d, tpl in _pods(docs):
        for container in tpl["spec"]["containers"]:
            for env in container.get("env") or []:
                if _credential_name(env["name"]):
                    assert "valueFrom" in env and "value" not in env, (d["metadata"]["name"], env["name"])
    for d in docs:
        if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-config"):
            for name in d["data"]:
                assert not _credential_name(name), name


def test_every_pod_is_default_deny_and_sized() -> None:
    docs = _render("ci/all-components-values.yaml", "values-size-16gb.yaml")
    policies = [d for d in docs if d["kind"] == "NetworkPolicy"]
    for d, tpl in _pods(docs):
        labels = tpl["metadata"]["labels"]
        covering = [p for p in policies
                    if all(labels.get(k) == v for k, v in p["spec"]["podSelector"]["matchLabels"].items())]
        assert covering, f"{d['metadata']['name']}: no NetworkPolicy selects it"
        assert any(set(p["spec"]["policyTypes"]) == {"Ingress", "Egress"} for p in covering)
        for container in tpl["spec"]["containers"]:
            assert container["resources"]["limits"]["memory"], d["metadata"]["name"]


def test_airgapped_values_pull_only_from_the_local_registry_and_open_no_internet() -> None:
    docs = _render("values-size-16gb.yaml", "values-airgapped.yaml", "ci/all-components-values.yaml")
    registry = yaml.safe_load((CHART / "values-airgapped.yaml").read_text(encoding="utf-8"))["global"]["imageRegistry"]
    listed = set()
    for line in (AIRGAP / "images.txt").read_text(encoding="utf-8").splitlines():
        ref = line.split("#", 1)[0].strip()
        if ref:
            listed.add(ref.replace("{tag}", VERSION))
    for d, tpl in _pods(docs):
        for container in tpl["spec"]["containers"]:
            image = container["image"]
            assert image.startswith(registry + "/"), image
            assert image[len(registry) + 1:] in listed, f"{image}: not in deploy/airgap/images.txt"
    for p in (d for d in docs if d["kind"] == "NetworkPolicy"):
        for rule in p["spec"].get("egress") or []:
            for peer in rule.get("to") or []:
                cidr = (peer.get("ipBlock") or {}).get("cidr")
                assert cidr != "0.0.0.0/0", f"{p['metadata']['name']} opens the internet"


def test_egress_proxy_only_leaves_only_the_egress_pods_a_way_out() -> None:
    docs = _render(sets=("componentNetworkPolicy.egressProxyOnly=true",))
    for p in (d for d in docs if d["kind"] == "NetworkPolicy"):
        component = p["spec"]["podSelector"]["matchLabels"].get("app.kubernetes.io/component")
        wide = [peer for rule in p["spec"].get("egress") or [] for peer in rule.get("to") or []
                if (peer.get("ipBlock") or {}).get("cidr") == "0.0.0.0/0"
                and any(port.get("port") == 443 for port in rule.get("ports") or [])]
        if component in ("egress", "model-gateway"):
            assert wide, component
        else:
            assert not wide, f"{component} can still leave directly"


# --------------------------------------------------------------------------------------------- #
# Air-gap scripts, against a fake docker that records every call
# --------------------------------------------------------------------------------------------- #

FAKE_DOCKER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
  image)
    [[ "$2" == inspect ]] || exit 0
    for m in ${FAKE_DOCKER_MISSING:-}; do [[ "$3" == "$m" ]] && exit 1; done
    exit 0 ;;
  save) shift; [[ "$1" == -o ]] && printf 'fake-tar %s\n' "$*" > "$2"; exit 0 ;;
  container) exit 1 ;;
  *) exit 0 ;;
esac
"""


@pytest.fixture()
def fake(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "docker.log"
    log.write_text("", encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "BOSS_DOCKER": str(docker),
           "FAKE_DOCKER_LOG": str(log)}

    def run(script: str, *args: str, missing: str = "") -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(AIRGAP / script), *args], capture_output=True, text=True,
                              timeout=60, env={**env, "FAKE_DOCKER_MISSING": missing})

    run.log = log  # type: ignore[attr-defined]
    return run


def _calls(fake) -> list[str]:
    return fake.log.read_text(encoding="utf-8").splitlines()


def test_export_writes_a_checksummed_bundle_and_never_pulls_boss_images(fake, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    result = fake("export-images.sh", "--out", str(out), "--tag", "rel1")
    assert result.returncode == 0, result.stderr
    assert (out / "boss-images.tar").is_file() and (out / "SHA256SUMS").is_file()
    refs = (out / "images.txt").read_text(encoding="utf-8").split()
    assert "boss-community-api:rel1" in refs and "prom/prometheus:v3.10.0" in refs
    assert not [c for c in _calls(fake) if c.startswith("pull ")], "every image was present"


def test_export_stops_on_a_missing_boss_image_instead_of_pulling_it(fake, tmp_path: Path) -> None:
    result = fake("export-images.sh", "--out", str(tmp_path / "b"), missing="boss-community-web:boss-community")
    assert result.returncode == 1
    assert "boss-community-web:boss-community" in result.stderr
    assert not [c for c in _calls(fake) if c.startswith("pull boss-community")]
    assert not (tmp_path / "b" / "boss-images.tar").exists()


def test_import_loads_pushes_to_the_local_registry_and_never_pulls(fake, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    assert fake("export-images.sh", "--out", str(out), "--only-core").returncode == 0
    fake.log.write_text("", encoding="utf-8")
    result = fake("import-images.sh", "--bundle", str(out), "--registry", "registry.airgap.example:5000")
    assert result.returncode == 0, result.stderr
    calls = _calls(fake)
    assert any(c.startswith("load -i ") for c in calls)
    assert not [c for c in calls if c.startswith("pull")]
    pushes = [c.split()[1] for c in calls if c.startswith("push ")]
    assert f"registry.airgap.example:5000/boss-community-api:{VERSION}" in pushes
    assert "registry.airgap.example:5000/prom/prometheus:v3.10.0" in pushes
    assert all(p.startswith("registry.airgap.example:5000/") for p in pushes)
    assert not [p for p in pushes if "mailpit" in p], "--only-core leaves the optional images out"


@pytest.mark.parametrize("registry", ["docker.io", "ghcr.io/acme", "quay.io:443", "public.ecr.aws"])
def test_import_refuses_a_public_registry(fake, tmp_path: Path, registry: str) -> None:
    out = tmp_path / "bundle"
    assert fake("export-images.sh", "--out", str(out)).returncode == 0
    fake.log.write_text("", encoding="utf-8")
    result = fake("import-images.sh", "--bundle", str(out), "--registry", registry)
    assert result.returncode == 2
    assert not [c for c in _calls(fake) if c.startswith(("load", "push"))]


def test_import_refuses_a_damaged_bundle_before_loading_anything(fake, tmp_path: Path) -> None:
    out = tmp_path / "bundle"
    assert fake("export-images.sh", "--out", str(out)).returncode == 0
    with (out / "boss-images.tar").open("a", encoding="utf-8") as handle:
        handle.write("tampered\n")
    fake.log.write_text("", encoding="utf-8")
    result = fake("import-images.sh", "--bundle", str(out))
    assert result.returncode == 1
    assert "SHA256SUMS" in result.stderr
    assert not [c for c in _calls(fake) if c.startswith("load")]


def test_local_registry_never_pulls(fake) -> None:
    result = fake("local-registry.sh", "start", "--addr", "127.0.0.1:5000")
    assert result.returncode == 0, result.stderr
    runs = [c for c in _calls(fake) if c.startswith("run ")]
    assert runs and "--pull never" in runs[0] and "registry:2.8.3" in runs[0]


def test_offline_check_names_each_way_out_and_prints_no_value(fake, tmp_path: Path) -> None:
    env = tmp_path / ".env"
    secret = "value-that-must-not-print-12345"
    env.write_text(f"BOSS_TELEMETRY=on\nOPENAI_API_KEY={secret}\nBOSS_UPSTREAM_PROXY=http://proxy.example:3128\n",
                   encoding="utf-8")
    result = fake("offline-check.sh", "--env", str(env))
    assert result.returncode == 1
    for name in ("BOSS_TELEMETRY", "OPENAI_API_KEY", "BOSS_UPSTREAM_PROXY", "BOSS_EGRESS_CONNECT_DEFAULTS"):
        assert name in result.stderr
    assert secret not in result.stdout + result.stderr
    assert "proxy.example" not in result.stdout + result.stderr
    env.write_text("BOSS_TELEMETRY=off\nBOSS_EGRESS_CONNECT_DEFAULTS=off\nOLLAMA_BASE_URL=http://models.example:11434/v1\n",
                   encoding="utf-8")
    result = fake("offline-check.sh", "--env", str(env), "--images")
    assert result.returncode == 0, result.stderr


def test_the_air_gap_scripts_name_no_outside_host() -> None:
    for script in AIRGAP.glob("*.sh"):
        text = script.read_text(encoding="utf-8")
        assert "curl " not in text and "wget " not in text, script.name
        # Only the connected side's export pulls (third-party images, pinned tags).
        if script.name != "export-images.sh":
            assert '"$DOCKER" pull' not in text, f"{script.name} must never pull"


# --------------------------------------------------------------------------------------------- #
# install.sh's preloaded mode
# --------------------------------------------------------------------------------------------- #

def test_preloaded_images_lists_each_image_to_build_once() -> None:
    config = {"services": {
        "api": {"image": "boss-community-api:t", "build": {"context": ".", "dockerfile": "nope"}},
        "build-runner": {"image": "boss-community-api:t", "profiles": ["build-runner"]},
        "worker": {"image": "boss-community-worker:t", "build": {"context": ".", "dockerfile": "nope", "target": "w"}},
        "kg-mcp": {"image": "boss-community-worker:t", "build": {"context": ".", "dockerfile": "nope", "target": "w"}},
        "web": {"image": "boss-community-web:t", "profiles": ["web"], "build": {"context": ".", "dockerfile": "nope2"}},
        "prometheus": {"image": "prom/prometheus:v3.10.0", "profiles": ["web"]},
    }}
    run = lambda *a: subprocess.run(  # noqa: E731
        [sys.executable, str(ROOT / "scripts/install/preloaded_images.py"), *a],
        input=json.dumps(config), capture_output=True, text=True, timeout=30)
    assert run().stdout.split() == ["boss-community-api:t", "boss-community-worker:t"]
    assert run("--profile", "web").stdout.split() == [
        "boss-community-api:t", "boss-community-worker:t", "boss-community-web:t"]
    bad = subprocess.run([sys.executable, str(ROOT / "scripts/install/preloaded_images.py")],
                         input="not json", capture_output=True, text=True, timeout=30)
    assert bad.returncode == 2


def test_install_sh_preloaded_mode_skips_the_build_and_its_network_probes() -> None:
    text = (ROOT / "install.sh").read_text(encoding="utf-8")
    preflight = text.index('CURRENT_STEP="Checking the network for the image build"')
    guard = text.rindex('if [ "${BOSS_PRELOADED_IMAGES:-0}" = 1 ]; then', 0, preflight)
    assert preflight - guard < 600, "the network preflight is inside the preloaded guard"
    closing = text.index('ui_ok "Network: Debian\'s package mirror checked"\nfi\n')
    assert closing > preflight
    check = text.index("python3 scripts/install/preloaded_images.py")
    loop = text.index('done <<< "$BUILD_SERVICES"')
    assert check < loop and 'BUILD_SERVICES=""' in text[check:loop]
    assert "import-images.sh" in text[check:loop], "a missing image names the way to load it"


# --------------------------------------------------------------------------------------------- #
# Docs
# --------------------------------------------------------------------------------------------- #

def test_docs_say_what_is_untested_and_link_the_pieces() -> None:
    k8s = (ROOT / "docs/deploy/KUBERNETES.md").read_text(encoding="utf-8")
    airgap = (ROOT / "docs/enterprise/AIR-GAPPED-INSTALL.md").read_text(encoding="utf-8")
    index = (ROOT / "docs/deploy/README.md").read_text(encoding="utf-8")
    assert "untested" in k8s.lower() and "untested" in airgap.lower() and "untested" in index.lower()
    for name in ("export-images.sh", "import-images.sh", "local-registry.sh", "offline-check.sh",
                 "BOSS_PRELOADED_IMAGES", "values-airgapped.yaml"):
        assert name in airgap, name
    for name in ("values-size-8gb.yaml", "values-size-16gb.yaml", "values-size-32gb.yaml", "helm lint",
                 "kubeconform", "existingSecret", "NET_ADMIN"):
        assert name in k8s, name


def test_the_pack_guide_template_has_every_section() -> None:
    text = (ROOT / "docs/packs/INSTALL-TO-FIRST-CASE.template.md").read_text(encoding="utf-8")
    for heading in ("## Before you start", "## 1. Install BOSS", "## 2. Install the pack",
                    "## 3. Connect", "## 4. Configure", "## 5. Acceptance", "## 6. Your first case",
                    "## Troubleshooting", "## What was not tested"):
        assert heading in text, heading
    assert re.findall(r"\(\d+ min\)", text), "each step carries its time budget"
