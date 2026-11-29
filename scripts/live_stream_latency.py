"""Event written -> visible in the console, and polling requests per page (BOSSAPP-1510).

Run by scripts/live-stream-latency.sh against a private dev stack (its own API, console and
test database); never against an install or a browser profile with someone's session.

    python scripts/live_stream_latency.py <console-url> <label> [--samples 20] [--idle 60]
    SEED_ONLY=1 python scripts/live_stream_latency.py x <label>    (before the API starts)

Seeds (in the test DB named by DATABASE_URL) a live build with an open stage act, a running
workflow run with a step, and a meeting in session, all in boss-dogfood; then, in a headless
browser of its own (no operator cookies):
  * build view:   inserts a tool_call turn, times until the cockpit's Now line shows it
  * runs view:    flips a step's status, times until the step shows it
  * meeting room: moves the meeting's phase, times until the room shows it
and counts the API requests each page makes while idle. Writes results JSON next to itself.
"""
import json, os, statistics, sys, time, uuid
from datetime import datetime, timezone

from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from apps.api.tests import _factory_support as fs, log_seed  # noqa: E402

C = sys.argv[1].rstrip("/")
LABEL = sys.argv[2]
SAMPLES = int(sys.argv[sys.argv.index("--samples") + 1]) if "--samples" in sys.argv else 20
IDLE = int(sys.argv[sys.argv.index("--idle") + 1]) if "--idle" in sys.argv else 60
P = fs.PROJECT
from boss_engine.db import ensure_schema, get_engine  # noqa: E402
from apps.api.app.bootstrap import seed as bootstrap  # noqa: E402

ensure_schema(get_engine())
bootstrap()
eng = create_engine(os.environ["DATABASE_URL"])
HERE = os.environ.get("LIVE_PROOF_DIR") or os.getcwd()

SEED = os.path.join(HERE, f"seed-{LABEL}.json")
if os.environ.get("SEED_ONLY"):
    # Seeded BEFORE the API starts: its startup files operator-made workflows away, and a run
    # seeded after that would not be in the runs list the page shows.
    with eng.begin() as c:
      if LABEL == "after":   # the first seed of a proof run: earlier proofs' rows stop showing as live
        c.execute(text("UPDATE meeting_runs SET status = 'cancelled' WHERE title = 'Live proof panel'"))
        c.execute(text("UPDATE workflow_runs SET status = 'cancelled' WHERE workflow_definition_id IN "
                       "(SELECT id FROM workflow_definitions WHERE name LIKE 'Live proof%')"))
        c.execute(text("UPDATE code_task_runs SET status = 'cancelled' WHERE title LIKE 'Live proof%'"))
    run = fs.new_run(eng, status="running", phase="implement", title=f"Live proof {LABEL}")
    act = fs.stage(eng, run, "implement")
    fs.turn(eng, run, act["act_id"], tool="Bash", content={"command": "echo warm"})
    with eng.begin() as c:
        wf = log_seed.workflow(c, project=P, name=f"Live proof {LABEL}",
                               steps=[{"id": "plan", "label": "Plan it"}, {"id": "build", "label": "Build it"}])
        step = log_seed.step(c, workflow_run_id=wf, step_id="plan", status="running", attempt=1,
                             created_at=datetime.now(timezone.utc), started_at=datetime.now(timezone.utc))
        mtg = f"mrun_{uuid.uuid4().hex[:10]}"
        c.execute(text("INSERT INTO meeting_runs (id, project_id, directive, status, phase, title) "
                       "VALUES (:i, :p, 'Live proof panel', 'running', 'research', 'Live proof panel')"),
                  {"i": mtg, "p": P})
    json.dump({"run": run, "act": act["act_id"], "wf": wf, "step": step, "mtg": mtg}, open(SEED, "w"))
    raise SystemExit(0)
seeded = json.load(open(SEED))
run, wf, step, mtg = seeded["run"], seeded["wf"], seeded["step"], seeded["mtg"]
act = {"act_id": seeded["act"]}


def p95(xs):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]


def count_requests(page, seconds):
    seen = []
    on = lambda r: seen.append(r.url) if ("/v1/" in r.url or "/api/" in r.url) and "/api/events/stream" not in r.url else None
    page.on("request", on)
    page.wait_for_timeout(seconds * 1000)
    page.remove_listener("request", on)
    return seen


out = {"label": LABEL, "run": run, "workflow_run": wf, "meeting_run": mtg}
with sync_playwright() as pw:
    b = pw.chromium.launch()
    ctx = b.new_context(viewport={"width": 1440, "height": 1000})
    page = ctx.new_page()

    # ── build view ──
    page.goto(f"{C}/?project_id={P}&area=code_tasks&build={run}", wait_until="domcontentloaded")
    page.locator('[data-testid="fx-cockpit"]').wait_for(timeout=240_000)
    page.locator('[data-testid="fx-now"]').wait_for(timeout=60_000)
    page.wait_for_timeout(3000)
    reqs = count_requests(page, IDLE)
    out["build_idle_requests"] = len(reqs)
    out["build_idle_sample"] = sorted({u.split("?")[0].split("3")[-1] for u in reqs})[:12]
    lat = []
    for i in range(SAMPLES):
        mark = f"mark{i}_{uuid.uuid4().hex[:6]}"
        t0 = time.monotonic()
        fs.turn(eng, run, act["act_id"], tool="Bash", content={"command": f"echo {mark}"})
        page.wait_for_function(f"() => (document.querySelector('[data-testid=fx-now]')?.textContent || '').includes('{mark}')",
                               timeout=30_000, polling="raf")
        lat.append(time.monotonic() - t0)
        page.wait_for_timeout(300)
    out["build_raw"] = [round(x * 1000) for x in lat]
    out["build_ms"] = {"p50": round(statistics.median(lat) * 1000), "p95": round(p95(lat) * 1000),
                       "max": round(max(lat) * 1000), "n": len(lat)}
    json.dump(out, open(os.path.join(HERE, f"result-{LABEL}.partial.json"), "w"), indent=1)

    # ── workflow runs view ──
    page.goto(f"{C}/?project_id={P}&area=delivery_workflows&wfr={wf}", wait_until="domcontentloaded")
    try:
        page.locator("[data-testid=wf-node][data-step-id=plan]").first.wait_for(timeout=180_000)
    except Exception:
        page.screenshot(path=os.path.join(HERE, f"fail-runs-{LABEL}.png"))
        open(os.path.join(HERE, f"fail-runs-{LABEL}.txt"), "w").write(page.inner_text("body")[:5000])
        raise
    page.wait_for_timeout(3000)
    reqs = count_requests(page, IDLE)
    out["runs_idle_requests"] = len(reqs)
    out["runs_idle_sample"] = sorted({u.split("?")[0] for u in reqs})[:12]
    lat = []
    statuses = ["succeeded", "running"]
    node = "[data-testid=wf-node][data-step-id=plan]"
    page.locator(node).first.wait_for(timeout=60_000)
    for i in range(SAMPLES):
        st = statuses[i % 2]
        before = page.locator(node).first.get_attribute("data-phase")
        t0 = time.monotonic()
        with eng.begin() as c:
            c.execute(text("UPDATE workflow_step_runs SET status = :s, attempt = attempt + 1 WHERE id = :i"),
                      {"s": st, "i": step})
        page.wait_for_function(
            f"() => document.querySelector({json.dumps(node)})?.getAttribute('data-phase') !== {json.dumps(before)}",
            timeout=30_000, polling="raf")
        lat.append(time.monotonic() - t0)
        page.wait_for_timeout(300)
    out["runs_raw"] = [round(x * 1000) for x in lat]
    out["runs_ms"] = {"p50": round(statistics.median(lat) * 1000), "p95": round(p95(lat) * 1000),
                      "max": round(max(lat) * 1000), "n": len(lat)}
    json.dump(out, open(os.path.join(HERE, f"result-{LABEL}.partial.json"), "w"), indent=1)

    # ── meeting room ──
    page.goto(f"{C}/?project_id={P}&area=meetings&meeting={mtg}", wait_until="domcontentloaded")
    try:
        page.get_by_text("Live proof panel").first.wait_for(timeout=180_000)
    except Exception:
        page.screenshot(path=os.path.join(HERE, f"fail-meeting-{LABEL}.png"))
        raise
    page.wait_for_timeout(3000)
    reqs = count_requests(page, IDLE)
    out["meeting_idle_requests"] = len(reqs)
    out["meeting_idle_sample"] = sorted({u.split("?")[0] for u in reqs})[:12]
    lat = []
    phases = [("round2", "The seats are debating"), ("synthesis", "The facilitator is reconciling"),
              ("draft", "Drafting the PRD"), ("round1", "Each seat is framing it")]
    for i in range(SAMPLES):
        ph, word = phases[i % len(phases)]
        t0 = time.monotonic()
        with eng.begin() as c:
            c.execute(text("UPDATE meeting_runs SET phase = :ph, updated_at = now() WHERE id = :i"), {"ph": ph, "i": mtg})
        try:
            page.wait_for_function(f"() => document.body.innerText.includes({json.dumps(word)})", timeout=30_000, polling="raf")
        except Exception:
            page.screenshot(path=os.path.join(HERE, f"fail-meeting-{LABEL}.png"), full_page=True)
            open(os.path.join(HERE, f"fail-meeting-{LABEL}.txt"), "w").write(page.inner_text("body")[:6000])
            raise
        lat.append(time.monotonic() - t0)
        page.wait_for_timeout(500)
    out["meeting_raw"] = [round(x * 1000) for x in lat]
    out["meeting_ms"] = {"p50": round(statistics.median(lat) * 1000), "p95": round(p95(lat) * 1000),
                         "max": round(max(lat) * 1000), "n": len(lat)}
    b.close()

print(json.dumps(out, indent=1))
json.dump(out, open(os.path.join(HERE, f"result-{LABEL}.json"), "w"), indent=1)
