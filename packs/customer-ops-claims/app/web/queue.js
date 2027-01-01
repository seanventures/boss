// The claims queue: filter by queue, mine only, or closed; ordered by decision due time.
import { api, chip, clear, day, h, money, QUEUE_LABELS, slaChip, words } from "./lib.js";

const BAND_TONE = { low: "plain", medium: "warn", high: "bad" };

export async function renderQueue(ctx, filters = {}) {
  const state = { queue: filters.queue || "", mine: !!filters.mine, closed: !!filters.closed };
  const root = h("section", { class: "stack" });
  const list = h("div", { class: "queue-list scroll-x", "aria-live": "polite" });

  const load = async () => {
    const params = new URLSearchParams();
    if (state.queue) params.set("queue", state.queue);
    if (state.mine) params.set("assignee", "me");
    if (state.closed) params.set("closed", "true");
    const rows = await api(`/api/claims?${params}`);
    clear(list);
    if (!rows.length) {
      list.append(h("p", { class: "empty" }, state.mine
        ? "Nothing is assigned to you here." : "No claims in this view."));
      return;
    }
    list.append(h("table", { class: "table" },
      h("thead", {}, h("tr", {},
        ["Claim", "Policyholder", "Loss", "Amount", "Queue", "Fraud", "SLA", "Assignee"]
          .map((t) => h("th", { scope: "col" }, t)))),
      h("tbody", {}, rows.map((r) => h("tr", {
        tabindex: "0", "data-claim": r.id,
        onclick: () => ctx.navigate(`#/claims/${r.id}`),
        onkeydown: (e) => { if (e.key === "Enter") ctx.navigate(`#/claims/${r.id}`); },
      },
        h("td", { "data-label": "Claim" }, h("a", { href: `#/claims/${r.id}` }, r.number),
          h("small", { class: "muted" }, words(r.state))),
        h("td", { "data-label": "Policyholder" }, r.holder_name,
          h("small", { class: "muted" }, words(r.product))),
        h("td", { "data-label": "Loss" }, words(r.cause), h("small", { class: "muted" }, day(r.loss_date))),
        h("td", { "data-label": "Amount", class: "num" }, money(r.amount_claimed_minor, r.currency)),
        h("td", { "data-label": "Queue" }, chip(QUEUE_LABELS[r.queue] || r.queue, "plain"),
          r.severity === "high" ? chip("High severity", "bad") : null),
        h("td", { "data-label": "Fraud" }, r.fraud.raised
          ? chip(`${r.fraud.score} · ${r.fraud.open} open`, BAND_TONE[r.fraud.band],
            `${r.fraud.raised} flag(s) raised by the rules`)
          : h("span", { class: "muted" }, "None")),
        h("td", { "data-label": "SLA" }, slaChip(r.sla)),
        h("td", { "data-label": "Assignee" }, r.assignee_name || h("span", { class: "muted" }, "Unassigned")),
      )))));
  };

  const tabs = h("div", { class: "tabs scroll-x", role: "tablist", "aria-label": "Queues" },
    [["", "All open"], ...Object.entries(QUEUE_LABELS)].map(([key, label]) => h("button", {
      type: "button", role: "tab", class: "tab", "aria-selected": String(state.queue === key),
      "data-queue": key,
      onclick: (e) => {
        state.queue = key;
        for (const t of tabs.children) t.setAttribute("aria-selected", String(t === e.currentTarget));
        load();
      },
    }, label)));
  const toggles = h("div", { class: "toggles" },
    h("label", {}, h("input", { type: "checkbox", "data-filter": "mine",
      onchange: (e) => { state.mine = e.target.checked; load(); } }), " Assigned to me"),
    h("label", {}, h("input", { type: "checkbox", "data-filter": "closed",
      onchange: (e) => { state.closed = e.target.checked; load(); } }), " Include closed"));

  root.append(h("div", { class: "page-head" }, h("h1", {}, "Claims queue"),
    ctx.me.allowed["fnol.submit"] ? h("a", { class: "btn btn-primary", href: "#/fnol" },
      ctx.config.forms.fnol_title) : null), tabs, toggles, list);
  await load();
  return root;
}
