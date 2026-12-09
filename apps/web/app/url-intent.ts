/**
 * What the URL is ASKING the console to do, as a pure function of the query string.
 *
 * The console navigates by mutating `window.location` and dispatching `popstate`, and every
 * panel reads the URL back. That works for parameters that name a PLACE — `?area=`, `?run=`,
 * `?agent=` all describe what you are looking at, survive a reload, and are meant to be re-read
 * on every navigation.
 *
 * `?new=1` is not a place. It is a one-shot COMMAND: "open the new-project form". Writing it and
 * leaving it in the URL meant every later navigation re-delivered it, because navigation copies
 * the existing query string. Clicking a project in the top strip set `?run=<id>` on a URL that
 * still said `new=1`, fired popstate, and the form reader ran again — opening the form and
 * clearing the selection, so the project you clicked vanished and you landed on an empty form
 * instead. A command that is never consumed is delivered forever.
 *
 * Extracted here so this is testable without a browser: the bug was a sequence of URLs, and a
 * sequence of URLs is a string problem. See url-intent.test.ts.
 */

/** Parameters that are a one-shot instruction rather than a description of where you are. */
export const ONE_SHOT_PARAMS = ["new"] as const;

export type NewProjectIntent = {
  /** Open the new-project form. */
  open: boolean;
  /** The query string to replace the current one with, having consumed the command. Identical
   *  to the input when there was nothing to consume, so a caller can skip the history write. */
  nextSearch: string;
};

/**
 * Read — and consume — the request to open the new-project form.
 *
 * Consuming is the whole point: the caller must write `nextSearch` back with replaceState so a
 * later navigation cannot re-deliver it.
 */
export function readNewProjectIntent(search: string): NewProjectIntent {
  const params = new URLSearchParams(search);
  const open = params.get("new") === "1";
  if (!open) return { open: false, nextSearch: search };
  for (const key of ONE_SHOT_PARAMS) params.delete(key);
  const rest = params.toString();
  return { open: true, nextSearch: rest ? `?${rest}` : "" };
}

/** `?compose=new|add|template[&app=<key>][&preview=<id>]`: open the New project composer in that mode,
 *  with the app (and a running preview of it) chosen. The Factory's "Add a feature" and the
 *  Command Center's app cards send it. One-shot, like `new=1`: consumed on read, with its app
 *  and preview, so a later navigation cannot re-open the composer. */
export type ComposeIntent = { open: boolean; mode: "new" | "add" | null; app: string | null;
                              preview: string | null; nextSearch: string };

export function readComposeIntent(search: string): ComposeIntent {
  const params = new URLSearchParams(search);
  const raw = params.get("compose");
  const legacy = params.get("new") === "1";
  const command = raw === "add" || raw === "new" || raw === "template";
  // `compose=1` is Project › New work (addFeaturePatch). It is not this composer, so it is
  // not consumed and its `app` stays. Only the command values and the legacy `new=1` open here.
  if (!command && !legacy) return { open: false, mode: null, app: null, preview: null, nextSearch: search };
  // `compose=template` (an old link to the retired tab) opens New app, where the ideas are.
  const mode = raw === "add" ? "add" : raw === "new" || raw === "template" ? "new" : null;
  const app = mode === "add" ? (params.get("app")?.trim() || null) : null;
  const preview = mode === "add" ? (params.get("preview")?.trim() || null) : null;
  for (const key of [...ONE_SHOT_PARAMS, ...COMPOSE_PARAMS]) params.delete(key);
  const rest = params.toString();
  return { open: true, mode, app, preview, nextSearch: rest ? `?${rest}` : "" };
}

/** What a compose link carries besides the command, consumed with it. */
export const COMPOSE_PARAMS = ["compose", "app", "preview"] as const;

/**
 * ONE PARAMETER, ONE READER (rc10.5 walk M1). A brief handed back from a discussion to the Ask
 * BOSS hero used `?compose=<brief>` — the same name as the composer's command
 * `compose=new|add|template`. The hero read ANY compose= as a brief and deleted it, so the
 * Command Center's "+ Add a feature" (compose=add, pushState + popstate) put "add" in the hero
 * box and landed on Runs. The hero's brief has its own name now, and the composer's command
 * values are never a brief.
 */
export const HERO_BRIEF_PARAM = "hero_brief";
export const COMPOSE_COMMANDS: readonly string[] = ["new", "add", "template"];

/** The brief handed to the Ask BOSS hero, and the query string with it consumed; null when the
 *  URL carries none. Only ever `hero_brief=`: a composer command is not a brief. */
export function readHeroBrief(search: string): { brief: string; nextSearch: string } | null {
  const params = new URLSearchParams(search);
  const brief = params.get(HERO_BRIEF_PARAM)?.trim();
  if (!brief || COMPOSE_COMMANDS.includes(brief)) return null;
  params.delete(HERO_BRIEF_PARAM);
  const rest = params.toString();
  return { brief, nextSearch: rest ? `?${rest}` : "" };
}

/** The project being looked at, or null. A place, not a command — never consumed. */
export function readRunParam(search: string): string | null {
  const run = new URLSearchParams(search).get("run");
  return run && run.trim() ? run.trim() : null;
}

/**
 * The query string for navigating to a project: names the place, and drops any pending one-shot
 * command. Asking to SEE something is not asking to start something new, and a stale command
 * carried along by the copy would win over the click that was just made.
 */
export function searchForProject(search: string, runId: string | null): string {
  const params = new URLSearchParams(search);
  params.set("area", "code_tasks");
  if (runId) params.set("run", runId);
  else params.delete("run");
  // A stale `build=` from an earlier visit would win over the `run=` just asked for (the
  // Factory reads build= first): the place named here is the only one.
  params.delete("build");
  for (const key of ONE_SHOT_PARAMS) params.delete(key);
  const rest = params.toString();
  return rest ? `?${rest}` : "";
}

/**
 * The query string for starting a new project: carries the command, and drops whatever you were
 * looking at. `?run=` and `?agent=` name a specific project, and the readers for those only ever
 * SET so as not to fight the back button — so a stale one would survive and re-open that
 * project's detail on top of the form.
 */
export function searchForNewProject(search: string): string {
  const params = new URLSearchParams(search);
  // STARTING WORK BELONGS WHERE THE WORK IS WATCHED. This opened the Factory form, because
  // Factory was where projects were listed. The press now starts a workflow RUN — panel, spec,
  // approval, build, preview, deploy — so it lands on the page that shows those steps.
  params.set("area", "delivery_workflows");
  params.set("new", "1");
  params.delete("run");
  params.delete("agent");
  return `?${params.toString()}`;
}


/** Parameters that identify WHO you are looking at this console as. Losing one drops the
 *  operator on the organisation picker mid-session, which reads as being logged out. */
export const IDENTITY_PARAMS = ["org", "org_id"] as const;

/**
 * WHICH PROJECT YOU ARE IN rides along too (2026-11-19: "Build ↗" from Park bench map's activity
 * opened `?org=org_boss&area=code_tasks&build=crun_…` — no project — and the build page loaded
 * under the home project, "BOSS dogfood bootstrap", and said "Can't reach BOSS"). A link from a
 * project's screen to another area is a link inside that project; one meant for another project
 * names its own `project_id`, which wins. Kept apart from IDENTITY_PARAMS: the shell restores
 * those onto EVERY link, and a link without `project_id` (the project menu's home) means home.
 */
export const PLACE_PARAMS = ["project_id"] as const;

/**
 * A link to somewhere else in the console, keeping who you are.
 *
 * Every href built from scratch — `?area=code_tasks&run=…` — silently dropped `?org=`, and the
 * page gates on that: no org in the URL means the organisation picker. So the workflow's own
 * "open the project" and "activity log" links, and the redirect after creating a project,
 * threw the operator back to "Select your organization" and looked like a session expiring.
 *
 * Built from the CURRENT query string so identity survives, with the one-shot commands dropped
 * because a link to a place is not a request to start something.
 */
export function consoleHref(
  currentSearch: string, params: Record<string, string | null | undefined>,
): string {
  const next = new URLSearchParams();
  const now = new URLSearchParams(currentSearch);
  for (const key of [...IDENTITY_PARAMS, ...PLACE_PARAMS]) {
    const value = now.get(key);
    if (value) next.set(key, value);
  }
  for (const [key, value] of Object.entries(params)) {
    if (value) next.set(key, value);
    // An explicit null/"" for a kept key is "leave it": `project_id: null` is the home project.
    else if ((PLACE_PARAMS as readonly string[]).includes(key)) next.delete(key);
  }
  const rest = next.toString();
  return rest ? `?${rest}` : "";
}

/**
 * DEEP-LINK INSTRUCTIONS FOR ONE AREA: `focus=repository&open=add` says "on Setup, open Repos'
 * add form". Moving to ANOTHER area must not carry them (stranger test r2: they rode along to
 * Approvals and Projects), and a new project's page is a different place from the one that
 * linked to it.
 */
export const AREA_ONE_SHOT_PARAMS = ["focus", "open",
  // AN AREA'S OWN PLACE (UI walk 2026-12-07, P-14): Workflows' `tab=library` rode into Approvals
  // and Agent Studio, and the project page's Runs filters into the next area. Its tab, drawer,
  // section and list filters belong to the area that wrote them.
  "tab", "drawer", "section", "status", "flow", "rq", "run"] as const;

/**
 * WHAT CROSSES INTO ANOTHER AREA: who you are, which project, and the dock (it sits beside every
 * area). Nothing else — an area's own params are its own. A list of keys to DROP missed every key
 * nobody had listed yet: Skills & MCP opened with Infra's `view=deploys`, Compare kept an old
 * `ref` (UI re-walk 4, R4-11). So it is a list of keys to KEEP.
 */
export const CROSS_AREA_PARAMS = [...IDENTITY_PARAMS, ...PLACE_PARAMS, "area", "px_demo",
  "agent", "dock_mode", "dock_role", "dock_role_key", "dock_act"] as const;

/** Set `area` on `params`; when it is a different area, keep only what crosses areas. */
export function moveToArea(params: URLSearchParams, area: string): URLSearchParams {
  if (params.get("area") !== area) {
    for (const key of [...params.keys()]) {
      if (!(CROSS_AREA_PARAMS as readonly string[]).includes(key)) params.delete(key);
    }
  }
  params.set("area", area);
  return params;
}

/**
 * Switch the console to `area` CARRYING instructions for it (`focus=repository&open=add`). The
 * URL is written with the new area first, so the shell's switch (which drops the previous
 * area's one-shot params, `moveToArea`) sees the same area and keeps them. Writing the params
 * under the old area and then announcing the switch lost them (review of #204: Get started's
 * Connect GitHub landed on Setup without its Add form).
 */
export function switchAreaWith(area: string, set: Record<string, string | null> = {}): void {
  const url = new URL(window.location.href);
  url.searchParams.set("area", area);
  for (const [key, value] of Object.entries(set)) {
    if (value === null) url.searchParams.delete(key); else url.searchParams.set(key, value);
  }
  // A new history entry (Back returns to where you were) and the popstate panels read the URL on.
  if (url.toString() !== window.location.href) {
    window.history.pushState(null, "", `${url.pathname}${url.search}${url.hash}`);
    window.dispatchEvent(new PopStateEvent("popstate"));
  }
  window.dispatchEvent(new CustomEvent("boss:navigate", { detail: area }));
}
