// The disputes desk: queue, dispute workspace, representment, approvals, intake.
// No build step and no dependencies. Every value is placed with textContent (never innerHTML).
"use strict";

const API = "/api/v1";
const state = { user: null, me: null, config: null, clock: null };

// ---- helpers -----------------------------------------------------------------------------------
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $ = (id) => document.getElementById(id);
const words = (s) => String(s || "").replace(/_/g, " ");
const chip = (s) => h("span", { class: `chip ${s}` }, words(s));
function money(minor, cur) {
  try { return new Intl.NumberFormat(undefined, { style: "currency", currency: cur }).format(minor / 100); }
  catch { return `${(minor / 100).toFixed(2)} ${cur}`; }
}
const when = (iso) => (iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }) + " UTC" : "—");
const day = (iso) => (iso ? new Date(iso).toLocaleDateString(undefined, { dateStyle: "medium", timeZone: "UTC" }) : "—");
function toast(msg) {
  const t = $("toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast.timer); toast.timer = setTimeout(() => t.classList.remove("show"), 3800);
}

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (state.user) headers["X-Disputes-User"] = state.user;
  const res = await fetch(API + path, { ...opts, headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.message || `request failed (${res.status})`);
    err.data = data; throw err;
  }
  return data;
}
async function act(path, body, done) {
  try { const out = await api(path, { method: "POST", body: body || {} }); if (done) await done(out); return out; }
  catch (e) { toast(e.message + (e.data && e.data.allowed ? ` (allowed: ${e.data.allowed.join(", ") || "none"})` : "")); }
}
const isCustomer = () => state.me && state.me.roles.includes("customer");
const can = (role) => state.me && state.me.roles.includes(role);

// ---- shell -------------------------------------------------------------------------------------
async function boot() {
  let users = [];
  try { users = await api("/users"); } catch { /* not the sandbox: SSO sets the user */ }
  const sel = $("user");
  const saved = (() => { try { return localStorage.getItem("disputes.user"); } catch { return null; } })();
  const staff = users.filter((u) => !u.roles.includes("customer"));
  const customers = users.filter((u) => u.roles.includes("customer"));
  sel.append(h("optgroup", { label: "Staff and agents" },
    staff.map((u) => h("option", { value: u.id }, `${u.name} · ${u.roles.join(", ")}${u.kind === "agent" ? " (AI agent)" : ""}`))));
  sel.append(h("optgroup", { label: "Cardholders (synthetic)" },
    customers.map((u) => h("option", { value: u.id }, u.name))));
  state.user = users.some((u) => u.id === saved) ? saved : (staff.find((u) => u.roles.includes("analyst")) || users[0] || {}).id;
  sel.value = state.user || "";
  sel.addEventListener("change", async () => {
    state.user = sel.value;
    try { localStorage.setItem("disputes.user", state.user); } catch { /* private window */ }
    await refreshMe(); location.hash = isCustomer() ? "#/mine" : "#/queue"; route();
  });
  if (!users.length) sel.hidden = true;
  await refreshMe();
  window.addEventListener("hashchange", route);
  route();
}

async function refreshMe() {
  state.me = await api("/me");
  state.config = await api("/config");
  state.clock = await api("/sandbox/clock");
  const brand = state.config.branding || {};
  $("product").textContent = `${brand.product_name || "Card Disputes"} · ${brand.bank_name || ""}`;
  document.title = brand.product_name || "Card Disputes";
  if (brand.accent_color) document.documentElement.style.setProperty("--accent", brand.accent_color);
  const clock = $("clock"); clock.replaceChildren(`Business date ${when(state.clock.now)}`);
  if (state.clock.sandbox && can("admin")) {
    clock.append(" ", h("button", { onclick: advanceClock, title: "Move the sandbox clock forward" }, "+1 day"));
  }
  await nav();
}
async function advanceClock() {
  const next = new Date(new Date(state.clock.now).getTime() + 86400000).toISOString().replace(/\.\d+Z$/, "Z");
  await act("/sandbox/clock", { now: next }, async () => { await refreshMe(); route(); });
}
async function nav() {
  const here = location.hash || "#/queue";
  const links = isCustomer()
    ? [["#/mine", "My disputes"], ["#/new", state.config.forms.customer_intake_title]]
    : [["#/queue", "Queue"], ["#/approvals", "Approvals"], ["#/new", "New dispute"], ["#/audit", "Audit"]];
  let pending = 0;
  if (!isCustomer()) { try { pending = (await api("/approvals")).filter((a) => a.can_approve).length; } catch { /* read-only roles */ } }
  $("nav").replaceChildren(...links.map(([href, label]) => h("a", { href, class: here.startsWith(href) ? "on" : null },
    label, href === "#/approvals" && pending ? h("span", { class: "count", title: "Waiting for you" }, pending) : null)));
}

function route() {
  const parts = (location.hash || (isCustomer() ? "#/mine" : "#/queue")).slice(2).split("/");
  nav();
  const main = $("main");
  // A fixed switch, never a lookup keyed by the URL: a hash like "#/constructor" cannot pick
  // a prototype member, and a query string never hides the view.
  let view = viewQueue;
  switch (parts[0].split("?")[0]) {
    case "approvals": view = viewApprovals; break;
    case "new": view = viewIntake; break;
    case "d": view = viewDispute; break;
    case "audit": view = viewAudit; break;
    default: view = viewQueue;
  }
  main.replaceChildren(h("p", { class: "muted" }, "Loading…"));
  view(main, parts.slice(1)).catch((e) => main.replaceChildren(h("div", { class: "panel" }, e.message)));
}

// ---- queue -------------------------------------------------------------------------------------
async function viewQueue(main) {
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const q = new URLSearchParams();
  if (params.get("state")) q.set("state", params.get("state"));
  if (params.get("sla")) q.set("sla", params.get("sla"));
  if (params.get("mine")) q.set("mine", "true");
  const rows = await api(`/disputes?${q}`);
  const out = [h("h1", {}, isCustomer() ? "My disputes" : "Disputes queue")];
  if (!isCustomer()) {
    const s = await api("/summary");
    out.push(h("div", { class: "tiles" },
      tile("Open", s.open), tile("At risk", s.by_sla.at_risk || 0), tile("Breached", s.by_sla.breached || 0),
      tile("Waiting for approval", s.pending_approvals)));
    const setParam = (k, v) => { if (v) params.set(k, v); else params.delete(k); location.hash = `#/queue?${params}`; };
    out.push(h("div", { class: "filters" },
      h("label", {}, "State ", select(["", "open", "submitted", "in_review", "chargeback_filed", "represented", "closed_won", "closed_lost", "rejected", "withdrawn"], params.get("state") || "", (v) => setParam("state", v))),
      h("label", {}, "SLA ", select(["", "on_track", "at_risk", "breached", "met"], params.get("sla") || "", (v) => setParam("sla", v))),
      h("label", {}, h("input", { type: "checkbox", checked: params.get("mine") ? true : null, onchange: (e) => setParam("mine", e.target.checked ? "1" : "") }), " Mine")));
  }
  if (!rows.length) out.push(h("div", { class: "panel muted" }, "No disputes here."));
  else out.push(h("div", { class: "panel" }, h("table", { class: "cards" },
    h("thead", {}, h("tr", {}, ["Reference", "Cardholder", "Merchant", "Amount", "Reason", "State", "SLA", "Next due"].map((c) => h("th", {}, c)))),
    h("tbody", {}, rows.map((d) => {
      const next = d.sla_status.clocks.filter((c) => c.due && ["on_track", "at_risk", "breached"].includes(c.status)).sort((a, b) => a.due.localeCompare(b.due))[0];
      return h("tr", { class: "row", tabindex: 0, onclick: () => (location.hash = `#/d/${d.id}`), onkeydown: (e) => e.key === "Enter" && (location.hash = `#/d/${d.id}`) },
        td("Reference", h("b", {}, d.id)), td("Cardholder", d.customer_name), td("Merchant", d.transaction.counterparty),
        td("Amount", money(d.transaction.amount_minor, d.transaction.currency)), td("Reason", `${d.reason_code} ${d.reason.label}`),
        td("State", chip(d.state)), td("SLA", chip(d.sla_status.status)), td("Next due", next ? `${next.label}: ${day(next.due)}` : "—"));
    })))));
  main.replaceChildren(...out);
}
const tile = (label, n) => h("div", { class: "tile" }, h("b", {}, n), h("span", { class: "muted" }, label));
const td = (label, ...kids) => h("td", { "data-label": label }, ...kids);
function select(options, value, onchange) {
  const s = h("select", { onchange: (e) => onchange(e.target.value) }, options.map((o) => h("option", { value: o }, o ? words(o) : "any")));
  s.value = value; return s;
}

// ---- dispute workspace ---------------------------------------------------------------------------
async function viewDispute(main, [id, tab]) {
  const d = await api(`/disputes/${id}`);
  const reload = () => route();
  const allowed = new Set(d.allowed_actions);
  const tabs = h("div", { class: "tabs" }, [["", "Workspace"], ["representment", "Representment"], ["audit", "Audit trail"]]
    .filter(([k]) => !(isCustomer() && k))
    .map(([k, label]) => h("a", { href: `#/d/${id}${k ? "/" + k : ""}`, class: (tab || "") === k ? "on" : null }, label)));
  const head = h("div", { class: "panel" },
    h("h1", {}, `${d.id} `, chip(d.state), " ", chip(d.sla_status.status)),
    h("dl", { class: "kv" },
      h("dt", {}, "Cardholder"), h("dd", {}, d.customer_name),
      h("dt", {}, "Payment"), h("dd", {}, `${money(d.transaction.amount_minor, d.transaction.currency)} to ${d.transaction.counterparty} on ${day(d.transaction.posted_at)}`),
      h("dt", {}, "Reason"), h("dd", {}, `${d.reason_code} · ${d.reason.label} (${words(d.reason.category)})`),
      h("dt", {}, "Channel"), h("dd", {}, d.channel === "customer" ? "Raised by the cardholder" : "Raised by a service rep"),
      h("dt", {}, "Assignee"), h("dd", {}, d.assignee_id || "unassigned")));
  let body;
  if (tab === "representment") body = representment(d, allowed, reload);
  else if (tab === "audit") body = await auditList(`/disputes/${id}/audit`);
  else body = workspace(d, allowed, reload);
  main.replaceChildren(head, tabs, body);
}

function workspace(d, allowed, reload) {
  const left = h("div", {});
  left.append(h("div", { class: "panel" }, h("h2", {}, "What the cardholder says"), h("p", {}, d.description),
    Object.keys(d.fields || {}).length ? h("dl", { class: "kv" }, Object.entries(d.fields).flatMap(([k, v]) => [h("dt", {}, words(k)), h("dd", {}, v)])) : null));
  left.append(evidencePanel(d, allowed, reload));
  if (!isCustomer()) left.append(notesPanel(d, allowed, reload));
  const right = h("div", {});
  right.append(actionsPanel(d, allowed, reload));
  right.append(slaPanel(d));
  right.append(moneyPanel(d, allowed, reload));
  return h("div", { class: "grid2" }, left, right);
}

function evidencePanel(d, allowed, reload) {
  const items = d.evidence.length ? h("ul", { class: "list" }, d.evidence.map((e) => h("li", {},
    h("b", {}, e.title), " ", chip(e.kind), h("div", { class: "muted" }, `${e.source} · ${when(e.at)}`),
    e.description ? h("div", {}, e.description) : null,
    e.sha256 ? h("div", { class: "hash" }, `sha256 ${e.sha256}`) : null))) : h("p", { class: "muted" }, "No evidence yet.");
  const panel = h("div", { class: "panel" }, h("h2", {}, "Evidence"), items);
  if (allowed.has("add_evidence")) {
    const kind = select(["receipt", "statement", "correspondence", "cardholder_letter", "proof_of_return", "other"], "receipt", () => {});
    const title = h("input", { placeholder: "Title", required: true });
    const desc = h("textarea", { placeholder: "What it shows" });
    const file = h("input", { type: "file" });
    panel.append(h("form", { class: "form", onsubmit: async (e) => {
      e.preventDefault();
      const body = { kind: kind.value, title: title.value, description: desc.value };
      if (file.files[0]) {
        const buf = new Uint8Array(await file.files[0].arrayBuffer());
        let bin = ""; buf.forEach((b) => (bin += String.fromCharCode(b)));
        body.content_base64 = btoa(bin); body.filename = file.files[0].name;
      }
      await act(`/disputes/${d.id}/evidence`, body, () => { toast("Evidence added"); reload(); });
    } }, h("label", {}, "Kind", kind), h("label", {}, "Title", title), h("label", {}, "Description", desc),
      h("label", {}, "File (optional, up to 5 MB)", file), h("div", {}, h("button", { class: "primary" }, "Add evidence"))));
  }
  return panel;
}

function notesPanel(d, allowed, reload) {
  const text = h("textarea", { placeholder: "A note for the team" });
  return h("div", { class: "panel" }, h("h2", {}, "Notes"),
    d.notes.length ? h("ul", { class: "list" }, d.notes.map((n) => h("li", {}, n.text,
      h("div", { class: "muted" }, `${n.author_id}${n.author_kind === "agent" ? " (AI agent, a suggestion)" : ""} · ${when(n.at)}`)))) : h("p", { class: "muted" }, "No notes."),
    allowed.has("add_note") ? h("form", { class: "form", onsubmit: (e) => { e.preventDefault(); act(`/disputes/${d.id}/notes`, { text: text.value }, reload); } },
      text, h("div", {}, h("button", {}, "Add note"))) : null);
}

function actionsPanel(d, allowed, reload) {
  const buttons = [];
  if (allowed.has("claim")) buttons.push(h("button", { class: "primary", onclick: () => act(`/disputes/${d.id}/claim`, {}, reload) }, d.assignee_id ? "Take over" : "Claim"));
  if (allowed.has("file_chargeback")) buttons.push(h("button", { class: "primary", onclick: () => act(`/disputes/${d.id}/chargeback`, {}, () => { toast("Filed with the card network"); reload(); }) }, "File chargeback"));
  if (allowed.has("reject")) buttons.push(h("button", { class: "danger", onclick: () => { const r = prompt("Why is this dispute not eligible?"); if (r) act(`/disputes/${d.id}/reject`, { reason: r }, reload); } }, "Reject"));
  if (allowed.has("withdraw")) buttons.push(h("button", { onclick: () => { const r = prompt("Why is it withdrawn?"); if (r) act(`/disputes/${d.id}/withdraw`, { reason: r }, reload); } }, "Withdraw"));
  if (!isCustomer() && ["chargeback_filed", "represented"].includes(d.state)) buttons.push(h("a", { href: `#/d/${d.id}/representment` }, "Representment →"));
  const note = can("assistant") ? h("p", { class: "muted" }, "You are signed in as the AI assistant: you can read and add notes; every decision is a person's.") : null;
  return h("div", { class: "panel" }, h("h2", {}, "Next step"), buttons.length ? h("div", { class: "actions" }, buttons) : h("p", { class: "muted" }, "Nothing for you to do here."), note);
}

function slaPanel(d) {
  return h("div", { class: "panel" }, h("h2", {}, "SLA"), h("ul", { class: "list" }, d.sla_status.clocks.map((c) =>
    h("li", {}, h("b", {}, c.label), " ", chip(c.status), h("div", { class: "muted" }, c.met_at ? `met ${when(c.met_at)}` : c.due ? `due ${when(c.due)}` : "not started")))));
}

function moneyPanel(d, allowed, reload) {
  const credit = d.provisional_credit;
  const panel = h("div", { class: "panel" }, h("h2", {}, "Money"),
    h("dl", { class: "kv" }, h("dt", {}, "Provisional credit"), h("dd", {}, chip(credit.status), credit.amount_minor ? ` ${money(credit.amount_minor, credit.currency)}` : "")),
    (d.approval_items || []).length ? h("ul", { class: "list" }, d.approval_items.map((a) => h("li", {},
      `${words(a.kind)} ${money(a.amount_minor, a.currency)} `, chip(a.status), h("div", { class: "muted" }, `needs a ${a.required_role} · maker ${a.maker_id}${a.decided_by ? ` · decided by ${a.decided_by}` : ""}`)))) : null,
    (d.flags || []).some((f) => f.flag === "payment_above_every_limit") ? h("p", { class: "muted" }, "A payment is above every approval limit: raise the limit through the onboarding agent.") : null);
  if (allowed.has("propose_payment")) {
    const kind = select(["provisional_credit", "refund", "reverse_credit"], "provisional_credit", () => {});
    const reason = h("input", { placeholder: "Reason" });
    panel.append(h("form", { class: "form", onsubmit: (e) => { e.preventDefault(); act(`/disputes/${d.id}/payments`, { kind: kind.value, reason: reason.value }, () => { toast("Sent for approval"); reload(); }); } },
      h("label", {}, "Propose a payment", kind), reason, h("div", {}, h("button", {}, "Send for approval"))));
  }
  return panel;
}

function representment(d, allowed, reload) {
  const net = d.network;
  if (!net) return h("div", { class: "panel muted" }, "Not filed with the card network yet.");
  const panel = h("div", { class: "panel" }, h("h2", {}, "With the card network"),
    h("dl", { class: "kv" },
      h("dt", {}, "Network status"), h("dd", {}, chip(net.status)),
      h("dt", {}, "Filed"), h("dd", {}, day(net.opened_on)),
      h("dt", {}, "Merchant may respond until"), h("dd", {}, day(net.representment_due)),
      h("dt", {}, "Evidence sent"), h("dd", {}, (net.evidence_ids || []).join(", ") || "—"),
      h("dt", {}, "Merchant's representment"), h("dd", {}, net.representment ? `${day(net.representment.on)}: ${net.representment.evidence}` : "none yet"),
      h("dt", {}, "Outcome"), h("dd", {}, net.outcome ? words(net.outcome) : "pending")));
  if (allowed.has("record_representment")) {
    const text = h("textarea", { placeholder: "What the merchant sent (the network delivers it; the sandbox records it here)" });
    panel.append(h("form", { class: "form", onsubmit: (e) => { e.preventDefault(); act(`/disputes/${d.id}/representment`, { evidence: text.value }, reload); } },
      h("label", {}, "Record the merchant's representment", text), h("div", {}, h("button", {}, "Record representment"))));
  }
  if (allowed.has("network_decision")) {
    const outcome = select(["issuer_won", "merchant_won"], "issuer_won", () => {});
    panel.append(h("div", { class: "form" }, h("h2", {}, "Network decision"),
      d.state === "represented" ? h("label", {}, "The network's ruling (sandbox)", outcome) : h("p", { class: "muted" }, "With no representment the cardholder wins once the merchant's window has passed."),
      h("div", {}, h("button", { class: "primary", onclick: () => act(`/disputes/${d.id}/network-decision`, d.state === "represented" ? { outcome: outcome.value } : {}, reload) }, "Ask the network to decide"))));
  }
  return panel;
}

// ---- approvals -----------------------------------------------------------------------------------
async function viewApprovals(main) {
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  const which = params.get("status") || "pending";
  const rows = await api(`/approvals?status=${which}`);
  const reload = () => route();
  const filter = h("div", { class: "filters" }, h("label", {}, "Show ", select(["pending", "executed", "rejected", "cancelled", "all"], which, (v) => (location.hash = `#/approvals?status=${v}`))));
  const list = rows.length ? rows.map((a) => {
    const comment = h("input", { placeholder: "Comment" });
    return h("div", { class: "panel" },
      h("h2", {}, `${words(a.kind)} · ${money(a.amount_minor, a.currency)} `, chip(a.status)),
      h("dl", { class: "kv" },
        h("dt", {}, "Dispute"), h("dd", {}, h("a", { href: `#/d/${a.dispute_id}` }, a.dispute_id), ` · ${a.customer_name || ""} · ${a.counterparty || ""}`),
        h("dt", {}, "Why"), h("dd", {}, a.reason),
        h("dt", {}, "In USD"), h("dd", {}, `${a.amount_usd.toFixed(2)} · needs a ${a.required_role} or above`),
        h("dt", {}, "Maker"), h("dd", {}, a.maker_id),
        a.decided_by ? [h("dt", {}, "Decided"), h("dd", {}, `${a.decided_by} · ${when(a.decided_at)}${a.comment ? ` · ${a.comment}` : ""}`)] : null,
        a.payment ? [h("dt", {}, "Payment"), h("dd", {}, `${a.payment.id} · ${a.payment.direction} · ${a.payment.value_date}`)] : null),
      a.status === "pending" ? h("div", { class: "actions" }, comment,
        h("button", { class: "primary", disabled: a.can_approve ? null : true, title: a.why_not || "Approve and pay", onclick: () => act(`/approvals/${a.id}/approve`, { comment: comment.value }, () => { toast("Approved and paid"); reload(); }) }, "Approve"),
        h("button", { class: "danger", disabled: a.can_approve ? null : true, title: a.why_not || "Reject", onclick: () => act(`/approvals/${a.id}/reject`, { comment: comment.value || prompt("Why?") || "" }, reload) }, "Reject"),
        a.why_not ? h("span", { class: "muted" }, `You can't decide this: ${a.why_not}.`) : null) : null);
  }) : [h("div", { class: "panel muted" }, "Nothing here.")];
  main.replaceChildren(h("h1", {}, "Approvals"), filter, ...list);
}

// ---- intake --------------------------------------------------------------------------------------
async function viewIntake(main) {
  const cfg = state.config;
  const out = h("div", { class: "panel" });
  const customerSel = h("select", {});
  let customerId = state.me.customer_id;
  if (!isCustomer()) {
    const customers = await api("/customers");
    customerSel.append(h("option", { value: "" }, "Pick a cardholder"), ...customers.map((c) => h("option", { value: c.id }, `${c.name} · ${c.id}`)));
  }
  const txnBox = h("div", {});
  const codes = await api("/reason-codes");
  const reason = h("select", {}, codes.map((c) => h("option", { value: c.code }, `${c.code} · ${c.label}`)));
  const desc = h("textarea", { placeholder: "What went wrong?", required: true });
  const credit = h("input", { type: "checkbox", checked: true });
  const extra = (cfg.fields.intake_extra_fields || []).map((f) => ({ f, input: h("input", { required: f.required ? true : null }) }));
  let chosen = null;
  async function loadTxns() {
    chosen = null;
    if (!customerId) { txnBox.replaceChildren(); return; }
    const txns = await api(`/customers/${customerId}/transactions`);
    txnBox.replaceChildren(h("table", { class: "cards" }, h("tbody", {}, txns.map((t) => h("tr", {},
      td("", h("input", { type: "radio", name: "txn", value: t.id, disabled: t.already_disputed || !t.open_reason_codes.length ? true : null, onchange: () => (chosen = t.id) })),
      td("Merchant", t.counterparty), td("Amount", money(t.amount_minor, t.currency)), td("Date", day(t.posted_at)),
      td("Status", t.already_disputed ? "already disputed" : t.open_reason_codes.length ? `${t.age_days} days ago` : "too old to dispute"))))));
  }
  customerSel.addEventListener("change", () => { customerId = customerSel.value; loadTxns(); });
  const result = h("div", {});
  out.append(h("h1", {}, isCustomer() ? cfg.forms.customer_intake_title : "New dispute"),
    h("form", { class: "form", onsubmit: async (e) => {
      e.preventDefault();
      if (!chosen) { toast("Pick the payment to dispute"); return; }
      const fields = Object.fromEntries(extra.map(({ f, input }) => [f.key, input.value]).filter(([, v]) => v));
      await act("/disputes", { customer_id: customerId, transaction_id: chosen, reason_code: reason.value, description: desc.value, provisional_credit: credit.checked, fields }, (r) => {
        result.replaceChildren(h("div", { class: "panel" }, h("h2", {}, "Dispute raised"),
          h("p", {}, "Reference ", h("b", {}, r.dispute.id)),
          h("p", {}, "Status access code (give it to the cardholder; it is shown once): ", h("span", { class: "code" }, r.access_code)),
          h("a", { href: `#/d/${r.dispute.id}` }, "Open the dispute →")));
      });
    } },
      isCustomer() ? null : h("label", {}, "Cardholder", customerSel),
      h("div", {}, h("b", {}, "Payment"), txnBox),
      h("label", {}, "Reason", reason), h("label", {}, "Description", desc),
      extra.map(({ f, input }) => h("label", {}, f.label || words(f.key), input)),
      cfg.rules.offer_provisional_credit ? h("label", {}, h("span", {}, credit, " Ask for a provisional credit while we investigate")) : null,
      h("div", {}, h("button", { class: "primary" }, "Raise dispute"))));
  main.replaceChildren(out, result);
  if (customerId) loadTxns();
}

// ---- audit ---------------------------------------------------------------------------------------
async function viewAudit(main) {
  const verify = await api("/audit/verify");
  main.replaceChildren(h("h1", {}, "Audit trail"),
    h("div", { class: "panel" }, verify.ok ? `Chain verified: ${verify.count} events, none edited, removed or reordered.` : `Chain BROKEN at event ${verify.broken_at}: ${verify.reason}`),
    await auditList("/audit"));
}
async function auditList(path) {
  const events = await api(path);
  return h("div", { class: "panel" }, h("table", { class: "cards" },
    h("thead", {}, h("tr", {}, ["#", "When", "Who", "What", "State", "Detail"].map((c) => h("th", {}, c)))),
    h("tbody", {}, events.slice().reverse().map((e) => h("tr", {},
      td("#", e.seq), td("When", when(e.at)), td("Who", `${e.actor_id}${e.actor_kind === "agent" ? " (AI agent)" : ""}`),
      td("What", words(e.action)), td("State", e.from_state && e.from_state !== e.to_state ? `${words(e.from_state)} → ${words(e.to_state)}` : words(e.to_state || "")),
      td("Detail", h("span", { class: "hash" }, JSON.stringify(e.detail))))))));
}

boot().catch((e) => $("main").replaceChildren(h("div", { class: "panel" }, e.message)));
