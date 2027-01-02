/**
 * POLLING SITES ONLY GO DOWN (BOSSAPP-1510).
 *
 * The console's live data comes from its one live connection (lib/live-stream.ts,
 * app/use-live.ts): a view reads again when the stream says what it shows changed, and polls
 * only while the stream is down. This counts every timer-driven read left in the console, so a
 * new one cannot slip in unnoticed and a removed one is banked:
 *
 *   setInterval(…)                          any interval
 *   usePolled(…) / usePolledRead(…) /       the polling hooks' call sites
 *   useLiveRefresh(…)
 *   setTimeout(…) re-arming a tick or poll  the self-rescheduling loops (`tick`, `POLL`)
 *
 * Over the ceiling: use the live stream instead (useLive / useLiveRefetch, or usePolled's `live`).
 * Under it: lower CEILING to the new count, in the same change.
 *
 * And the three views this ticket moved stay moved: the build cockpit reads live, the runs list
 * has no 8/15/2 s interval, the meeting room no 4 s one, a run's chain no 4 s loop.
 */
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, expect, it } from "vitest";

const WEB = join(__dirname, "..");
// 127: + the sample setup's rows (app/start-project/sample-gallery.tsx, BOSSAPP-1592), read every
// second ONLY while a setup runs on the server — its job has no live-stream event to wait on.
// 129: + Vigil's run log (app/vigil/run-log.tsx, one loop, BOSSAPP-1675) follows a running run by
// its server cursor every 2 s — a Vigil run has no live-stream source (the stream carries event,
// turn, step, meeting and output); its other two timers were folded into one loop and the shared
// mounted clock (useNow). + the console shell's soft-move watchdog (app/ConsoleShell.tsx,
// f9e1aac44): an interval only while a navigation is pending, and it reads no data.
// 130: + admission control's resources reading (app/system-resources-ui.tsx, one interval shared
// by the System Doctor zone and the Command Center chip, Phase 0b-C): a machine reading
// (memory, swap, PSI) has no live-stream event; it reads only while on screen.
// 131: + the guided publish (app/projects/publish-guide.tsx): while the person adds the repo to
// the GitHub App's access on github.com, it asks every 5 s (and on return to the tab) — a change
// made on GitHub has no live-stream event; it stops the moment BOSS can see the repo.
const CEILING = 131;

const SITE = /setInterval\(|(?<!function )\busePolled\(|(?<!function )\busePolledRead\(|(?<!function )\buseLiveRefresh\(|setTimeout\([^\n]*(?:\btick\b|POLL)/g;

function sources(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (name === "node_modules" || name === "tests" || name.startsWith(".")) continue;
    if (statSync(path).isDirectory()) sources(path, out);
    else if (/\.(ts|tsx)$/.test(name) && !/\.test\./.test(name)) out.push(path);
  }
  return out;
}

function count(): { total: number; by: Record<string, number> } {
  const by: Record<string, number> = {};
  let total = 0;
  for (const root of ["app", "lib", "components"]) {
    for (const file of sources(join(WEB, root))) {
      const n = (readFileSync(file, "utf8").match(SITE) ?? []).length;
      if (n) { by[relative(WEB, file)] = n; total += n; }
    }
  }
  return { total, by };
}

const read = (rel: string) => readFileSync(join(WEB, rel), "utf8");

describe("polling sites", () => {
  it("never grow past the ceiling, and a removed one lowers it", () => {
    const { total, by } = count();
    const top = Object.entries(by).sort((a, b) => b[1] - a[1]).slice(0, 10);
    expect(total, `polling sites: ${total} (ceiling ${CEILING}); most: ${JSON.stringify(top)}`)
      .toBeLessThanOrEqual(CEILING);
    expect(total, `polling sites fell to ${total}: lower CEILING in this test to ${total}`)
      .toBe(CEILING);
  });

  it("the build view, the workflow runs and the meeting room read live, not on a timer", () => {
    expect(read("lib/cockpit.ts")).toMatch(/usePolled\([\s\S]*cockpitLive\(runId\)/);
    const runs = read("app/delivery-workflows-ui.tsx");
    expect(runs).not.toMatch(/anyLive \? 8000 : 15000/);
    expect(runs).not.toMatch(/setInterval\(\(\) => \{ void load\(\); \}, 2000\)/);
    expect(runs).toMatch(/useLiveRefetch\(loadRuns,/);
    const meeting = read("app/meeting-room-ui.tsx");
    expect(meeting.match(SITE) ?? []).toEqual([]);
    expect(meeting).toMatch(/useLiveRefetch\(load,/);
    expect(read("app/agents/run-acts.ts").match(SITE) ?? []).toEqual([]);
  });
});
