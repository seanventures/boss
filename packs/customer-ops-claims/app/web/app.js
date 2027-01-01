// The claims desk shell: sign-in, the header, and a hash router over the four screens.
import { api, ApiError, chip, clear, day, h, session } from "./lib.js";
import { renderApprovals } from "./approvals.js";
import { renderFnol } from "./fnol.js";
import { renderQueue } from "./queue.js";
import { renderWorkspace } from "./workspace.js";

const ROLE_LABELS = {
  intake_agent: "Intake agent", adjuster: "Adjuster", senior_adjuster: "Senior adjuster",
  claims_manager: "Claims manager", claims_director: "Claims director",
  siu_investigator: "SIU investigator", auditor: "Auditor",
};

export function roleLabel(role) {
  return ROLE_LABELS[role] || role;
}

export function route(hash) {
  const path = String(hash || "").replace(/^#/, "") || "/queue";
  const claim = path.match(/^\/claims\/([A-Za-z0-9_-]+)$/);
  if (claim) return { name: "workspace", id: claim[1] };
  if (path === "/fnol") return { name: "fnol" };
  if (path === "/approvals") return { name: "approvals" };
  return { name: "queue" };
}

async function renderSignIn(root, onSignedIn) {
  clear(root);
  const options = await api("/api/session/options");
  const card = h("main", { class: "signin" },
    h("h1", {}, "Claims desk"),
    h("p", { class: "muted" }, options.demo_login
      ? "Sandbox: choose who you are. Everyone here is synthetic test staff."
      : "Sign in through your organisation's single sign-on."));
  if (options.demo_login) {
    const groups = {};
    for (const person of options.staff) (groups[person.role] ||= []).push(person);
    for (const [role, people] of Object.entries(groups)) {
      card.append(h("section", { class: "signin-group" },
        h("h2", {}, roleLabel(role)),
        h("div", { class: "signin-people" }, people.map((p) => h("button", {
          class: "btn", type: "button", "data-staff": p.id,
          onclick: async () => {
            const answer = await api("/api/session", { method: "POST", body: { staff_id: p.id } });
            session.set(answer.token);
            onSignedIn();
          },
        }, p.name)))));
    }
  }
  root.append(card);
}

export async function start(root = document.getElementById("app")) {
  let me;
  let config;
  // No session yet: the API is Bearer-only, so asking it who we are can only answer 401 (and
  // the browser logs that as a console error). Go straight to sign-in.
  if (!(session.get() || session.memory)) return renderSignIn(root, () => start(root));
  try {
    me = await api("/api/me");
    config = await api("/api/config");
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      return renderSignIn(root, () => start(root));
    }
    throw error;
  }
  document.documentElement.style.setProperty("--accent", config.branding.accent_color);
  document.title = config.branding.product_name;
  const badge = h("span", { class: "badge", hidden: true });
  const refreshBadge = async () => {
    try {
      const pending = await api("/api/approvals");
      const mine = pending.filter((a) => a.can_decide).length;
      badge.textContent = String(mine);
      badge.hidden = mine === 0;
    } catch { badge.hidden = true; }
  };
  const nav = h("nav", { class: "nav", "aria-label": "Main" },
    h("a", { href: "#/queue", "data-nav": "queue" }, "Queue"),
    me.allowed["fnol.submit"] ? h("a", { href: "#/fnol", "data-nav": "fnol" },
      config.forms.fnol_title) : null,
    h("a", { href: "#/approvals", "data-nav": "approvals" }, "Approvals", badge));
  const header = h("header", { class: "top" },
    h("a", { class: "brand", href: "#/queue" }, config.branding.product_name),
    nav,
    h("div", { class: "who" },
      config.sandbox_date ? chip(`Sandbox date ${day(config.sandbox_date)}`, "plain",
        "The sandbox runs on the synthetic book's business date") : null,
      h("span", { class: "who-name" }, me.name, h("small", {}, roleLabel(me.role))),
      h("button", { class: "btn btn-quiet", type: "button",
        onclick: () => { session.clear(); start(root); } }, "Sign out")));
  const main = h("main", { class: "page", id: "page", tabindex: "-1" });
  clear(root).append(header, main);

  const ctx = {
    me, config, refreshBadge,
    navigate: (hash) => { window.location.hash = hash; },
  };

  const draw = async () => {
    const current = route(window.location.hash);
    for (const link of nav.querySelectorAll("a")) {
      link.toggleAttribute("aria-current", link.dataset.nav === current.name);
    }
    clear(main).append(h("p", { class: "muted" }, "Loading…"));
    try {
      let view;
      if (current.name === "fnol") view = await renderFnol(ctx);
      else if (current.name === "approvals") view = await renderApprovals(ctx);
      else if (current.name === "workspace") view = await renderWorkspace(ctx, current.id);
      else view = await renderQueue(ctx);
      clear(main).append(view);
    } catch (error) {
      clear(main).append(h("div", { class: "alert alert-bad", role: "alert" },
        error.message || "This page could not load."));
    }
    refreshBadge();
  };
  window.onhashchange = draw;
  await draw();
}

if (typeof window !== "undefined" && document.getElementById("app") && !window.__CLAIMS_TEST__) {
  start().catch((error) => {
    document.getElementById("app").textContent = error.message || "The desk could not start.";
  });
}
