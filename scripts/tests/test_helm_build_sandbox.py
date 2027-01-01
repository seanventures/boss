"""The Helm chart carries the build sandbox (THREAT_MODEL R2), rendered with `helm template`.

Before this the chart set no BOSS_SANDBOX_ISOLATION, so the engine's default `auto` ran every build
as the control plane's uid (the pods start non-root, so the entrypoint never fenced anything):
silently unsandboxed. Now every pod that can run a build runs under gVisor with the per-run uid
sandbox required, and any weaker setting fails the render unless an explicitly named opt-out says
so. The engine's refusal itself (`required` raises SandboxUnavailable, never runs unisolated) is
engine/tests/test_identity_f1_sandbox_boundary.py.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/helm/boss"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")

if not HELM:
    if os.environ.get("CI"):
        raise RuntimeError("helm is required in CI for the chart's sandbox test (ubuntu runners ship it)")
    pytest.skip("helm is not installed", allow_module_level=True)

BUILD_POD_COMPONENTS = {"api", "worker", "worker-version-pool"}
POOL = ["--set", "workerVersionPools[0].version=1.5.5", "--set", "workerVersionPools[0].imageTag=1.5.5"]


def _render(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([HELM, "template", "t", str(CHART), *args],
                          capture_output=True, text=True, timeout=120)


def _docs(*args: str) -> list[dict]:
    out = _render(*args)
    assert out.returncode == 0, out.stderr
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def _configmap(docs: list[dict]) -> dict:
    return next(d for d in docs if d["kind"] == "ConfigMap")["data"]


def _build_pods(docs: list[dict]) -> list[dict]:
    pods = [d for d in docs if d["kind"] == "Deployment"
            and d["metadata"]["labels"].get("app.kubernetes.io/component") in BUILD_POD_COMPONENTS]
    assert {p["metadata"]["labels"]["app.kubernetes.io/component"] for p in pods} == BUILD_POD_COMPONENTS
    return pods


def _refused(*args: str) -> str:
    out = _render(*args)
    assert out.returncode != 0, "the chart rendered a weaker sandbox without its opt-out"
    return out.stderr


def test_every_pod_that_runs_builds_is_gvisor_with_the_sandbox_required():
    docs = _docs(*POOL)
    env = _configmap(docs)
    assert env["BOSS_SANDBOX_ISOLATION"] == "required"      # never `auto`: it falls back silently
    assert env["BOSS_SANDBOX_NETWORK"] == "enforce"
    for pod in _build_pods(docs):
        spec = pod["spec"]["template"]["spec"]
        assert spec["runtimeClassName"] == "gvisor"
        (container,) = spec["containers"]
        caps = container["securityContext"]["capabilities"]
        assert "NET_ADMIN" in caps["add"] and caps["drop"] == ["ALL"]   # the entrypoint fences
        mounts = {m["mountPath"] for m in container["volumeMounts"]}
        assert {"/var/lib/boss/sandboxes", "/run/boss-shim"} <= mounts
        assert not any(e.get("name", "").startswith("BOSS_SANDBOX_") for e in container.get("env", []))


def test_the_runtime_class_is_the_operators():
    for pod in _build_pods(_docs(*POOL, "--set", "sandbox.runtimeClassName=kata-qemu")):
        assert pod["spec"]["template"]["spec"]["runtimeClassName"] == "kata-qemu"


def test_disabling_the_sandbox_without_the_opt_out_fails_the_render():
    assert "sandbox.allowUnsandboxedBuilds" in _refused("--set", "sandbox.enabled=false")


def test_no_runtime_class_without_the_shared_kernel_opt_out_fails_the_render():
    assert "sandbox.allowSharedKernel" in _refused("--set", "sandbox.runtimeClassName=")
    docs = _docs(*POOL, "--set", "sandbox.runtimeClassName=", "--set", "sandbox.allowSharedKernel=true")
    assert _configmap(docs)["BOSS_SANDBOX_ISOLATION"] == "required"
    for pod in _build_pods(docs):
        assert "runtimeClassName" not in pod["spec"]["template"]["spec"]


def test_an_unfenced_network_fails_the_render():
    assert "sandbox.network" in _refused("--set", "sandbox.network=off")


@pytest.mark.parametrize("name", ["BOSS_SANDBOX_ISOLATION", "BOSS_SANDBOX_NETWORK", "BOSS_SANDBOX_HELPER"])
@pytest.mark.parametrize("component", ["api", "worker"])
def test_a_per_pod_override_of_the_sandbox_fails_the_render(component, name):
    err = _refused("--set", f"{component}.extraEnv[0].name={name}", "--set", f"{component}.extraEnv[0].value=auto")
    assert name in err


def test_the_explicit_opt_out_is_off_never_auto_and_says_so():
    args = ("--set", "sandbox.enabled=false", "--set", "sandbox.allowUnsandboxedBuilds=true")
    docs = _docs(*args)
    assert _configmap(docs)["BOSS_SANDBOX_ISOLATION"] == "off"
    for pod in (d for d in docs if d["kind"] == "Deployment"):
        assert "runtimeClassName" not in pod["spec"]["template"]["spec"]
    notes = subprocess.run([HELM, "install", "t", str(CHART), "--dry-run", *args],
                           capture_output=True, text=True, timeout=120)
    if notes.returncode == 0:               # a dry-run install needs no cluster on helm >= 3.13
        assert "allowUnsandboxedBuilds=true" in notes.stdout and "WARNING" in notes.stdout
