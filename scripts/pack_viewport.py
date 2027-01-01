#!/usr/bin/env python3
"""The central viewport check for every Solution Pack's web app (.github/workflows/pack-viewport.yml).

No pack writes its own width tests and none can skip this one: merging a pack brings its web app
under the check, because the apps are discovered, not listed.

  discover [--root R] [--matrix]   every pack web app, as JSON (--matrix: the CI matrix)
  setup --app ID                   install what the app needs to start (its node or python deps)
  run --app ID --out DIR           start it in mock/seeded mode, visit every route at 375, 768 and
                                   1280 px with Chromium, assert, save screenshots; exit 1 on a miss

What counts as a pack web app:
  * every folder named `web` under packs/ (node_modules, build output and dot folders excluded)
    that holds a package.json (a node app) or an index.html (a static app the pack's own starter
    serves);
  * every `app.web[].path` a pack manifest (boss-pack.yaml) declares.

A manifest `app.web` entry adds only what cannot be inferred: `env` (the mock mode, e.g.
NEXT_PUBLIC_CASE_API_MODE=mock), `start_command`, `ready_path`, `routes`, and `params` (values for
dynamic route segments such as [caseId]). Every app also gets BOSS_PACK_MOCK=1 and PORT.
In CI every app job also has a Postgres of its own and DATABASE_URL pointing at it, as a preview does
(docs/community/APP_RUNTIME_CONTRACT.md); an app that needs a database starts against it.

How an app starts (first that applies):
  the manifest's start_command > the folder's boss.preview.command (the app runtime contract) >
  node: a package.json script, `dev:mock`, `mock`, `dev`, `start` in that order >
  static: the pack starter's boss.preview.command or app.starter.start_command, run in the starter
  folder (the seeded in-memory sandbox; no backend, no database).

Routes: the manifest's `routes` plus the Next app-router tree (app/ or src/app/, route groups and
private folders folded away) or the pages/ tree; "/" when neither exists. A dynamic segment with no
`params` value cannot be visited; it is listed as a warning in the job summary.

Each route at each width must: not scroll the body horizontally (and render at device width: a
page without a viewport meta is a miss at 375), log no console error or page error, show a visible
main landmark (<main> or role=main), and, at 375, give every tap target at least 44x44 px
(inline links inside running text are exempt, as in WCAG 2.5.8; a checkbox or radio counts its
label).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
WIDTHS: Tuple[int, ...] = (375, 768, 1280)
HEIGHTS = {375: 812, 768: 1024, 1280: 800}
MIN_TAP = 44
NODE_SCRIPTS = ("dev:mock", "mock", "dev", "start")
SKIP_DIRS = {"node_modules", ".next", "dist", "build", "out", "coverage", "__pycache__", ".turbo"}
PAGE_FILES = {"page.tsx", "page.ts", "page.jsx", "page.js", "page.mdx"}
PAGES_EXT = (".tsx", ".ts", ".jsx", ".js", ".mdx")
DYNAMIC = re.compile(r"^\[\[?(?:\.\.\.)?([^\]]+)\]\]?$")
OPTIONAL_CATCH_ALL = re.compile(r"^\[\[\.\.\.[^\]]+\]\]$")


@dataclass
class WebApp:
    id: str
    dir: str                      # the web folder, relative to the root
    kind: str                     # node | static
    pack_root: Optional[str]      # the folder holding boss-pack.yaml, if any
    start_dir: str = ""           # where the start command runs
    start_command: str = ""
    ready_path: str = "/"
    env: Dict[str, str] = field(default_factory=dict)
    routes: List[str] = field(default_factory=list)
    unresolved: List[str] = field(default_factory=list)   # dynamic routes with no params value
    python_requirements: List[str] = field(default_factory=list)
    error: str = ""               # discovery could not work out how to run it: a failure


# ---- discovery ---------------------------------------------------------------------------------

def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _manifest(pack_root: Path) -> Tuple[Dict[str, Any], str]:
    try:
        import yaml  # PyYAML: in the engine and API requirements
        data = yaml.safe_load((pack_root / "boss-pack.yaml").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 — a broken manifest is a finding, not a crash
        return {}, f"boss-pack.yaml does not parse: {exc}"
    return (data if isinstance(data, dict) else {}), ""


def _walk(base: Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        yield Path(dirpath), dirnames, filenames


def _pack_root_of(path: Path, stop: Path) -> Optional[Path]:
    for candidate in [path, *path.parents]:
        if (candidate / "boss-pack.yaml").is_file():
            return candidate
        if candidate == stop:
            break
    return None


def _segment_route(parts: List[str], params: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """Folder segments -> (route, None) or (None, the unresolved pattern)."""
    out: List[str] = []
    pattern: List[str] = []
    missing = False
    for part in parts:
        if part.startswith("(") and part.endswith(")"):
            continue                      # a route group: not in the URL
        if part.startswith("@"):
            return None, None             # a parallel-route slot renders inside its parent
        pattern.append(part)
        if OPTIONAL_CATCH_ALL.match(part) and part[5:-2] not in params:
            continue                      # [[...x]] matches the bare parent
        m = DYNAMIC.match(part)
        if m:
            name = m.group(1).lstrip(".")
            if name in params:
                out.append(params[name])
            else:
                missing = True
            continue
        out.append(part)
    if missing:
        return None, "/" + "/".join(pattern)
    return "/" + "/".join(out), None


def next_routes(web: Path, params: Dict[str, str]) -> Tuple[List[str], List[str]]:
    """The routes of a Next app (app router, else pages router): (visitable, unresolved)."""
    routes: List[str] = []
    unresolved: List[str] = []
    app_dir = next((d for d in (web / "app", web / "src" / "app") if d.is_dir()), None)
    if app_dir is not None:
        for dirpath, _dirs, files in _walk(app_dir):
            if not PAGE_FILES.intersection(files):
                continue
            parts = list(dirpath.relative_to(app_dir).parts)
            if any(p.startswith("_") for p in parts):
                continue                  # a private folder
            route, pattern = _segment_route(parts, params)
            if route:
                routes.append(route)
            elif pattern:
                unresolved.append(pattern)
    pages_dir = next((d for d in (web / "pages", web / "src" / "pages") if d.is_dir()), None)
    if pages_dir is not None and app_dir is None:
        for dirpath, _dirs, files in _walk(pages_dir):
            rel = list(dirpath.relative_to(pages_dir).parts)
            if rel[:1] == ["api"]:
                continue
            for name in files:
                if not name.endswith(PAGES_EXT) or name.startswith("_"):
                    continue
                stem = name.rsplit(".", 1)[0]
                parts = rel + ([] if stem == "index" else [stem])
                route, pattern = _segment_route(parts, params)
                if route:
                    routes.append(route)
                elif pattern:
                    unresolved.append(pattern)
    return routes, unresolved


def _slug(rel: str) -> str:
    rel = rel[len("packs/"):] if rel.startswith("packs/") else rel
    return re.sub(r"[^a-z0-9]+", "-", rel.lower()).strip("-") or "root"


def _node_start(web: Path) -> str:
    try:
        scripts = json.loads((web / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
    except (OSError, ValueError):
        scripts = {}
    for name in NODE_SCRIPTS:
        if name in scripts:
            return f"npm run {name}"
    return ""


def _imports_the_engine(start_dir: Path) -> bool:
    for dirpath, _dirs, files in _walk(start_dir):
        if "tests" in dirpath.relative_to(start_dir).parts:
            continue
        for name in files:
            if name.endswith(".py") and re.search(r"^\s*(from|import)\s+boss_engine\b",
                                                 _read(dirpath / name), re.M):
                return True
    return False


def _build(root: Path, web: Path, entry: Dict[str, Any], pack_root: Optional[Path],
           manifest: Dict[str, Any], manifest_error: str) -> WebApp:
    rel = web.relative_to(root).as_posix()
    kind = "node" if (web / "package.json").is_file() else "static"
    app = WebApp(id=_slug(rel), dir=rel, kind=kind,
                 pack_root=pack_root.relative_to(root).as_posix() if pack_root else None)
    app.env = {"BOSS_PACK_MOCK": "1", **{str(k): str(v) for k, v in (entry.get("env") or {}).items()}}
    params = {str(k): str(v) for k, v in (entry.get("params") or {}).items()}
    if manifest_error:
        app.error = manifest_error
    if not web.is_dir():
        app.error = f"the manifest declares app.web path {rel!r}, which is not a folder"
        return app

    starter = ((manifest.get("app") or {}).get("starter") or {}) if manifest else {}
    starter_dir = (pack_root / str(starter.get("path") or "")).resolve() if pack_root and starter else None

    start_dir, command = web, str(entry.get("start_command") or "")
    if not command and (web / "boss.preview.command").is_file():
        command = "sh boss.preview.command"
    if not command and kind == "node":
        command = _node_start(web)
    if not command and kind == "static" and starter_dir is not None:
        start_dir = starter_dir
        if (starter_dir / "boss.preview.command").is_file():
            command = "sh boss.preview.command"
        elif starter.get("start_command"):
            command = str(starter["start_command"])
    if not command:
        app.error = app.error or (
            "no way to start this web app: declare app.web[].start_command in boss-pack.yaml, add "
            f"boss.preview.command, or a package.json script ({', '.join(NODE_SCRIPTS)})")
    app.start_dir = Path(os.path.relpath(start_dir.resolve(), root.resolve())).as_posix()
    app.start_command = command

    ready = str(entry.get("ready_path") or "")
    for candidate in (start_dir / "boss.preview.ready", start_dir / "boss.preview.health"):
        if not ready:
            ready = _read(candidate)
    if not ready and start_dir != web and starter.get("health_path"):
        ready = str(starter["health_path"])
    app.ready_path = ready if ready.startswith("/") else "/"

    declared = [str(r) for r in (entry.get("routes") or [])]
    found, app.unresolved = next_routes(web, params) if kind == "node" else ([], [])
    routes = declared + [r for r in found if r not in declared]
    app.routes = routes or ["/"]
    if (start_dir / "requirements.txt").is_file():
        if _imports_the_engine(start_dir) and (root / "engine" / "requirements.txt").is_file():
            # A pack app that imports BOSS's public pack interfaces (boss_engine.packs, ...) runs
            # on the engine's dependencies too, as it does inside BOSS.
            app.python_requirements.append("engine/requirements.txt")
        app.python_requirements.append(
            Path(os.path.relpath((start_dir / "requirements.txt").resolve(), root.resolve())).as_posix())
    return app


def discover(root: Path = REPO) -> List[WebApp]:
    root = root.resolve()
    packs = root / "packs"
    if not packs.is_dir():
        return []
    found: Dict[Path, Tuple[Dict[str, Any], Optional[Path]]] = {}
    for dirpath, _dirs, files in _walk(packs):
        if dirpath.name == "web" and ("package.json" in files or "index.html" in files):
            found.setdefault(dirpath.resolve(), ({}, None))
        if "boss-pack.yaml" in files:
            manifest, _err = _manifest(dirpath)
            for entry in ((manifest.get("app") or {}).get("web") or []):
                if isinstance(entry, dict) and entry.get("path"):
                    found[(dirpath / str(entry["path"])).resolve()] = (entry, dirpath)
    apps: List[WebApp] = []
    for web, (entry, declared_by) in sorted(found.items()):
        pack_root = declared_by or _pack_root_of(web, packs)
        manifest, err = _manifest(pack_root) if pack_root else ({}, "")
        if pack_root and not entry:
            for candidate in ((manifest.get("app") or {}).get("web") or []):
                if isinstance(candidate, dict) and (pack_root / str(candidate.get("path", ""))).resolve() == web:
                    entry = candidate
        apps.append(_build(root, web, entry, pack_root, manifest, err))
    return apps


# ---- setup -------------------------------------------------------------------------------------

def _sh(cmd: str, cwd: Path, env: Optional[Dict[str, str]] = None) -> None:
    print(f"$ (cd {cwd}) {cmd}", flush=True)
    subprocess.run(cmd, shell=True, cwd=cwd, env=env, check=True)


def setup(app: WebApp, root: Path = REPO) -> None:
    web = root / app.dir
    if app.kind == "node":
        if (web / "pnpm-lock.yaml").is_file():
            _sh("corepack enable && pnpm install --frozen-lockfile", web)
        elif (web / "package-lock.json").is_file():
            _sh("npm ci --no-audit --no-fund", web)
        elif (web / "yarn.lock").is_file():
            _sh("corepack enable && yarn install --frozen-lockfile", web)
        else:
            _sh("npm install --no-audit --no-fund", web)
    for req in app.python_requirements:
        _sh(f"{shlex.quote(sys.executable)} -m pip install -r {shlex.quote(req)}", root)


# ---- run ---------------------------------------------------------------------------------------

TAP_TARGETS_JS = r"""
(min) => {
  const sel = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],' +
    '[role=link],[role=checkbox],[role=radio],[role=switch],[role=tab],[role=menuitem],' +
    '[tabindex]:not([tabindex="-1"])';
  const out = [];
  const seen = new Set();
  for (const el of document.querySelectorAll(sel)) {
    if (seen.has(el)) continue; seen.add(el);
    if (el.closest('[aria-hidden="true"],[inert]') || el.disabled) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || cs.pointerEvents === 'none') continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (el.tagName === 'A' && cs.display === 'inline') {
      const p = el.parentElement;   // a link inside running text: the WCAG 2.5.8 inline exception
      if (p && (p.textContent || '').trim().length > (el.textContent || '').trim().length + 8) continue;
    }
    let w = r.width, h = r.height;
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (type === 'checkbox' || type === 'radio' || ['checkbox', 'radio', 'switch'].includes(el.getAttribute('role'))) {
      const lab = el.closest('label') || (el.id && document.querySelector('label[for="' + CSS.escape(el.id) + '"]'));
      if (lab) { const lr = lab.getBoundingClientRect(); w = Math.max(w, lr.width); h = Math.max(h, lr.height); }
    }
    if (w + 0.5 < min || h + 0.5 < min) {
      const text = (el.getAttribute('aria-label') || el.textContent || el.getAttribute('name') || '').trim().replace(/\s+/g, ' ').slice(0, 40);
      const id = el.id ? '#' + el.id : (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\s+/)[0] : '');
      out.push(`${el.tagName.toLowerCase()}${id} "${text}" ${Math.round(w)}x${Math.round(h)}`);
    }
  }
  return out;
}
"""

LAYOUT_JS = r"""
() => {
  const de = document.documentElement;
  const sw = Math.max(de.scrollWidth, document.body ? document.body.scrollWidth : 0);
  return {scrollWidth: sw, clientWidth: de.clientWidth, innerWidth: window.innerWidth};
}
"""


def _wait_ready(url: str, proc: subprocess.Popen, timeout: float) -> str:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            return f"the app exited with code {proc.returncode} before it was ready"
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 — loopback only
                if resp.status < 500:
                    return ""
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return ""
            last = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__
        time.sleep(1.5)
    return f"not ready at {url} after {int(timeout)} s ({last})"


def _route_slug(route: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", route).strip("_") or "root"


def check_app(app: WebApp, out: Path, root: Path = REPO, port: int = 4310,
              ready_timeout: float = 300) -> Dict[str, Any]:
    result: Dict[str, Any] = {"app": app.id, "dir": app.dir, "failures": [], "warnings": [],
                              "pages": []}
    fail = result["failures"]
    for pattern in app.unresolved:
        result["warnings"].append(
            f"{pattern}: a dynamic route with no sample value; add app.web[].params to boss-pack.yaml")
    if app.error:
        fail.append(app.error)
        return result
    out.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, **app.env, "PORT": str(port), "HOST": "127.0.0.1",
           "NEXT_TELEMETRY_DISABLED": "1", "BROWSER": "none", "CI": "1"}
    log = open(out / "server.log", "w", encoding="utf-8")  # noqa: SIM115
    proc = subprocess.Popen(app.start_command, shell=True, cwd=root / app.start_dir, env=env,
                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    base = f"http://127.0.0.1:{port}"
    try:
        err = _wait_ready(base + app.ready_path, proc, ready_timeout)
        if err:
            fail.append(f"start ({app.start_command}): {err}; see server.log in the artifact")
            return result
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                for width in WIDTHS:
                    mobile = width < 768
                    ctx = browser.new_context(viewport={"width": width, "height": HEIGHTS[width]},
                                              is_mobile=mobile, has_touch=mobile)
                    try:
                        for route in app.routes:
                            result["pages"].append(route)
                            fail.extend(_check_page(ctx, base, route, width, out))
                    finally:
                        ctx.close()
            finally:
                browser.close()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=15)
        except Exception:  # noqa: BLE001
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
        log.close()
    return result


def _check_page(ctx, base: str, route: str, width: int, out: Path) -> List[str]:
    where = f"{route} @ {width}px"
    misses: List[str] = []
    errors: List[str] = []
    page = ctx.new_page()
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"uncaught: {e}"))
    try:
        try:
            resp = page.goto(base + route, wait_until="load", timeout=90_000)
        except Exception as exc:  # noqa: BLE001
            return [f"{where}: did not load ({type(exc).__name__}: {str(exc)[:160]})"]
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:  # noqa: BLE001 — a long poll is not a failure; the checks still run
            pass
        page.wait_for_timeout(300)
        if resp is not None and resp.status >= 400:
            misses.append(f"{where}: HTTP {resp.status}")
        shot = out / str(width) / f"{_route_slug(route)}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(shot), full_page=True)

        layout = page.evaluate(LAYOUT_JS)
        if layout["scrollWidth"] > layout["clientWidth"] + 1:
            misses.append(f"{where}: the page scrolls horizontally "
                          f"(content {layout['scrollWidth']} px wide in {layout['clientWidth']} px)")
        if width < 768 and layout["clientWidth"] != width:
            # The layout viewport, not innerWidth: overflow zooms a mobile page out and widens
            # innerWidth even with the meta tag present; only a missing one widens clientWidth.
            misses.append(f"{where}: lays out {layout['clientWidth']} px wide, not at device width "
                          "(missing <meta name=\"viewport\" content=\"width=device-width\">)")
        main = page.locator("main, [role=main]")
        if main.count() == 0 or not main.first.is_visible():
            misses.append(f"{where}: no visible main landmark (<main> or role=\"main\")")
        if width == WIDTHS[0]:
            small = page.evaluate(TAP_TARGETS_JS, MIN_TAP)
            if small:
                shown = "; ".join(small[:8]) + (f"; and {len(small) - 8} more" if len(small) > 8 else "")
                misses.append(f"{where}: {len(small)} tap target(s) under {MIN_TAP}x{MIN_TAP} px: {shown}")
        for text in errors[:5]:
            misses.append(f"{where}: console error: {text[:300]}")
        if len(errors) > 5:
            misses.append(f"{where}: and {len(errors) - 5} more console errors")
    finally:
        page.close()
    return misses


# ---- cli ---------------------------------------------------------------------------------------

def _find(app_id: str, root: Path) -> WebApp:
    for app in discover(root):
        if app.id == app_id:
            return app
    raise SystemExit(f"no pack web app with id {app_id!r}; run: {Path(__file__).name} discover")


def _summary(result: Dict[str, Any]) -> str:
    lines = [f"### {result['dir']}", ""]
    pages = sorted(set(result["pages"]))
    lines.append(f"Routes at {', '.join(map(str, WIDTHS))} px: {', '.join(pages) or 'none'}")
    for w in result["warnings"]:
        lines.append(f"- warning: {w}")
    if result["failures"]:
        lines.append("")
        lines += [f"- FAIL {f}" for f in result["failures"]]
    else:
        lines.append("\nAll checks passed.")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover")
    d.add_argument("--root", type=Path, default=REPO)
    d.add_argument("--matrix", action="store_true")
    s = sub.add_parser("setup")
    s.add_argument("--app", required=True)
    s.add_argument("--root", type=Path, default=REPO)
    r = sub.add_parser("run")
    r.add_argument("--app", required=True)
    r.add_argument("--root", type=Path, default=REPO)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--port", type=int, default=4310)
    args = parser.parse_args(argv)

    if args.cmd == "discover":
        apps = discover(args.root)
        if args.matrix:
            print(json.dumps({"include": [{"app": a.id, "dir": a.dir} for a in apps]}))
        else:
            print(json.dumps([asdict(a) for a in apps], indent=2))
        return 0
    app = _find(args.app, args.root)
    if args.cmd == "setup":
        setup(app, args.root)
        return 0
    result = check_app(app, args.out, args.root, args.port)
    (args.out).mkdir(parents=True, exist_ok=True)
    (args.out / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    text = _summary(result)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    for w in result["warnings"]:
        print(f"::warning title=pack viewport ({app.id})::{w}")
    for f in result["failures"]:
        print(f"::error title=pack viewport ({app.id})::{f}")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
