"""The central pack viewport check finds every pack's web app by itself (scripts/pack_viewport.py).

A pack that merges with a web app comes under the 375/768/1280 px check without writing a test
or registering anywhere; these pin the discovery that makes that true, and that the CI job which
runs it still exists and cannot be skipped by a pack.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("pack_viewport", ROOT / "scripts" / "pack_viewport.py")
pv = importlib.util.module_from_spec(SPEC)
sys.modules["pack_viewport"] = pv  # dataclasses resolve their module by name
SPEC.loader.exec_module(pv)

FIXTURES = ROOT / "scripts" / "tests" / "fixtures" / "pack_viewport"
WORKFLOW = ROOT / ".github" / "workflows" / "pack-viewport.yml"


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _next_pack(root: Path) -> None:
    """A fixture pack with a Next web app, as the real packs ship it."""
    pack = root / "packs" / "fixture-next"
    _write(pack / "boss-pack.yaml", yaml.safe_dump({
        "pack": {"id": "fixture-next", "name": "Fixture", "version": "0.1.0", "description": "x"},
        "app": {
            "starter": {"path": "app/", "runtime_contract": "app-runtime/1"},
            "web": [{"path": "app/web", "env": {"NEXT_PUBLIC_FIXTURE_API_MODE": "mock"},
                     "params": {"caseId": "C-1"}, "routes": ["/signin"]}],
        },
    }))
    web = pack / "app" / "web"
    _write(web / "package.json", json.dumps({"scripts": {"dev": "next dev", "test": "vitest"}}))
    _write(web / "boss.preview.health", "/health\n")
    for page in ("page.tsx", "(shell)/dashboard/page.tsx", "cases/[caseId]/page.tsx",
                 "cases/[caseId]/sar/page.tsx", "files/[...path]/page.tsx", "_private/page.tsx",
                 "@modal/x/page.tsx", "signin/page.tsx", "docs/[[...slug]]/page.tsx",
                 "orders/[orderId]/page.tsx"):
        _write(web / "app" / page, "export default function P() { return null }\n")
    _write(web / "app" / "health" / "route.ts", "export function GET() {}\n")
    # Vendored copies and build output are never apps.
    _write(web / "node_modules" / "x" / "web" / "package.json", "{}")
    _write(web / ".next" / "web" / "package.json", "{}")


def _apps(root: Path) -> dict:
    return {a.id: a for a in pv.discover(root)}


def test_discovery_finds_a_fixture_pack_with_no_registration(tmp_path):
    _next_pack(tmp_path)
    apps = _apps(tmp_path)
    assert list(apps) == ["fixture-next-app-web"]
    app = apps["fixture-next-app-web"]
    assert app.kind == "node" and app.error == ""
    assert app.start_command == "npm run dev" and app.start_dir == "packs/fixture-next/app/web"
    assert app.ready_path == "/health"
    assert app.env == {"BOSS_PACK_MOCK": "1", "NEXT_PUBLIC_FIXTURE_API_MODE": "mock"}
    # Declared routes first, then the app-router tree: groups folded, private folders and slots
    # dropped, dynamic segments filled from params, route handlers not pages.
    assert app.routes[0] == "/signin"
    assert sorted(app.routes[1:]) == ["/", "/cases/C-1", "/cases/C-1/sar", "/dashboard", "/docs"]
    assert app.unresolved == ["/files/[...path]", "/orders/[orderId]"]


def test_a_web_folder_is_found_without_any_manifest_entry(tmp_path):
    web = tmp_path / "packs" / "bank" / "nested" / "thing" / "web"
    _write(web / "package.json", json.dumps({"scripts": {"start": "x", "dev:mock": "y"}}))
    _write(tmp_path / "packs" / "bank" / "nested" / "README.md", "")
    apps = _apps(tmp_path)
    assert list(apps) == ["bank-nested-thing-web"]
    assert apps["bank-nested-thing-web"].start_command == "npm run dev:mock"
    assert apps["bank-nested-thing-web"].routes == ["/"]


def test_a_static_web_folder_is_served_by_the_pack_starter():
    apps = _apps(FIXTURES)
    assert set(apps) == {"fixture-pack-app-web", "fixture-bad-pack-app-web"}
    good = apps["fixture-pack-app-web"]
    assert good.kind == "static" and good.start_dir == "packs/fixture-pack/app"
    assert good.start_command == "sh boss.preview.command"
    assert good.routes == ["/", "/about.html"] and good.env["FIXTURE_MODE"] == "mock"


def test_a_web_app_that_cannot_start_is_a_failure_not_a_skip(tmp_path):
    _write(tmp_path / "packs" / "p" / "web" / "package.json", json.dumps({"scripts": {"test": "x"}}))
    (app,) = pv.discover(tmp_path)
    assert "no way to start" in app.error
    result = pv.check_app(app, tmp_path / "out", tmp_path)
    assert result["failures"] and "no way to start" in result["failures"][0]


def test_a_declared_path_that_is_missing_fails(tmp_path):
    _write(tmp_path / "packs" / "p" / "boss-pack.yaml", yaml.safe_dump(
        {"app": {"starter": {"path": "app/", "runtime_contract": "r"}, "web": [{"path": "ui"}]}}))
    (app,) = pv.discover(tmp_path)
    assert "not a folder" in app.error


def test_a_pack_app_that_imports_the_engine_gets_the_engine_requirements(tmp_path):
    app_dir = tmp_path / "packs" / "p" / "app"
    _write(tmp_path / "engine" / "requirements.txt", "PyYAML\n")
    _write(tmp_path / "packs" / "p" / "boss-pack.yaml", yaml.safe_dump(
        {"app": {"starter": {"path": "app/", "runtime_contract": "r", "start_command": "python3 -m x"}}}))
    _write(app_dir / "requirements.txt", "fastapi\n")
    _write(app_dir / "web" / "index.html", "<main></main>")
    _write(app_dir / "x" / "config.py", "def f():\n    from boss_engine.packs import load_manifest_yaml\n")
    (app,) = pv.discover(tmp_path)
    assert app.python_requirements == ["engine/requirements.txt", "packs/p/app/requirements.txt"]
    (app_dir / "x" / "config.py").write_text("import yaml\n", encoding="utf-8")
    (app,) = pv.discover(tmp_path)
    assert app.python_requirements == ["packs/p/app/requirements.txt"]


def test_no_packs_folder_means_no_apps(tmp_path):
    assert pv.discover(tmp_path) == []


def test_the_manifest_schema_accepts_an_app_web_entry():
    from boss_engine.packs import load_manifest_yaml, validate_manifest
    from boss_engine.packs.schema import MANIFEST_SCHEMA

    hello = ROOT / "examples" / "packs" / "hello-pack" / "boss-pack.yaml"
    manifest = load_manifest_yaml(hello.read_text(encoding="utf-8"))
    manifest["app"]["web"] = [{"path": "app/web", "env": {"X_MODE": "mock"}, "routes": ["/"],
                               "params": {"id": "1"}, "start_command": "npm run dev",
                               "ready_path": "/health"}]
    assert validate_manifest(manifest) == []
    manifest["app"]["web"] = [{"path": "app/web", "surprise": True}]
    assert validate_manifest(manifest)
    assert "web" in MANIFEST_SCHEMA["properties"]["app"]["properties"]


def test_the_ci_job_checks_every_discovered_app_at_the_three_widths():
    assert pv.WIDTHS == (375, 768, 1280) and pv.MIN_TAP == 44
    text = WORKFLOW.read_text(encoding="utf-8")
    flow = yaml.safe_load(text)
    assert "scripts/pack_viewport.py discover --matrix" in text
    assert "scripts/pack_viewport.py run" in text
    jobs = flow["jobs"]
    # Every PR and every push to main; no paths filter a pack could fall outside of.
    triggers = flow.get("on") or flow.get(True)
    assert "pull_request" in triggers and not (triggers.get("pull_request") or {}).get("paths")
    assert jobs["apps"]["timeout-minutes"] <= 15
    assert jobs["apps"]["strategy"]["fail-fast"] is False
    assert "fixtures/pack_viewport" in json.dumps(jobs["self-check"])
