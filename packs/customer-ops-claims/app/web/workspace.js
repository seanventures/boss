// The claim workspace: the file on the left (loss, coverage, fraud flags, the AI assessment,
// documents, notes, audit), the work on the right (assign, contact, reserve, payout, decide).
// A button shows only when the server says this person may press it (`allowed`); the server
// refuses anything else regardless.
import { api, chip, clear, day, h, money, QUEUE_LABELS, apiUrl, session, slaChip, toMinor, when, words } from "./lib.js";

const ASSIGNABLE = ["adjuster", "senior_adjuster", "claims_manager", "claims_director", "siu_investigator"];

function panel(title, ...children) {
  return h("section", { class: "card panel" }, h("h2", {}, title), ...children);
}

function facts(rows) {
  return h("dl", { class: "facts" }, rows.filter(Boolean).map(([k, v]) =>
    [h("dt", {}, k), h("dd", {}, v ?? "")]));
}

// One small inline form: fields, a submit button, an error line. `run` gets the values.
function miniForm({ label, fields, submit, run, tone = "btn" }) {
  const error = h("p", { class: "bad", role: "alert", hidden: true });
  const controls = fields.map((f) => {
    const input = f.options
      ? h("select", { name: f.name, "aria-label": f.label },
        f.options.map(([v, t]) => h("option", { value: v }, t)))
      : f.type === "checkbox"
        ? h("input", { type: "checkbox", name: f.name, "aria-label": f.label })
        : h(f.multiline ? "textarea" : "input", { name: f.name, "aria-label": f.label,
          placeholder: f.placeholder || f.label, rows: f.multiline ? "2" : undefined,
          inputmode: f.money ? "decimal" : undefined, value: f.value });
    if (f.value && f.multiline) input.value = f.value;
    return { f, input };
  });
  const button = h("button", { class: `${tone}`, type: "submit" }, submit);
  return h("form", { class: "mini", "aria-label": label, onsubmit: async (e) => {
    e.preventDefault();
    error.hidden = true;
    const values = {};
    for (const { f, input } of controls) {
      if (f.type === "checkbox") values[f.name] = input.checked;
      else if (f.money) {
        values[f.name] = toMinor(input.value);
        if (values[f.name] === null) {
          error.textContent = `${f.label}: enter an amount like 1250.00`;
          error.hidden = false;
          return;
        }
      } else values[f.name] = input.value;
    }
    button.disabled = true;
    try { await run(values); } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    } finally { button.disabled = false; }
  } },
  h("div", { class: "mini-fields" }, controls.map(({ f, input }) => f.type === "checkbox"
    ? h("label", { class: "check" }, input, ` ${f.label}`) : input)), button, error);
}

export async function renderWorkspace(ctx, claimId) {
  const root = h("div", { class: "workspace" });
  const redraw = async () => {
    const ws = await api(`/api/claims/${encodeURIComponent(claimId)}`);
    if (ws.allowed["claim.assign"] && !ctx.staffOptions) {
      const people = await api("/api/staff");
      ctx.staffOptions = people.filter((p) => p.kind === "user" && ASSIGNABLE.includes(p.role))
        .map((p) => [p.id, `${p.name} · ${words(p.role)}`]);
    }
    if (ws.suggested_assignee && ctx.staffOptions) {
      const id = ws.suggested_assignee.id;
      ctx.staffOptions.sort((a, b) => (b[0] === id) - (a[0] === id));
    }
    clear(root).append(...build(ctx, ws, redraw));
    ctx.refreshBadge?.();
  };
  await redraw();
  let flash = "";
  try { flash = sessionStorage.getItem("claims.flash") || ""; sessionStorage.removeItem("claims.flash"); } catch { /* ignore */ }
  if (flash) root.prepend(h("div", { class: "alert alert-warn", role: "status" },
    `Some documents were not accepted: ${flash}`));
  return root;
}

function build(ctx, ws, redraw) {
  const { claim, allowed } = ws;
  const cur = claim.currency;
  const post = (path, body) => api(`/api/claims/${claim.id}/${path}`, { method: "POST", body })
    .then(redraw);

  // ---- header ----------------------------------------------------------------------------
  const head = h("header", { class: "ws-head" },
    h("div", {},
      h("a", { href: "#/queue", class: "muted" }, "← Queue"),
      h("h1", {}, claim.number, " ", h("span", { class: "muted" }, claim.holder_name))),
    h("div", { class: "row wrap" },
      chip(words(claim.state), claim.state === "settled" ? "ok" : "plain"),
      chip(QUEUE_LABELS[claim.queue] || claim.queue, "plain"),
      chip(`${words(claim.triage.severity)} severity`, claim.triage.severity === "high" ? "bad" : "plain"),
      slaChip(ws.sla)));

  // ---- the file --------------------------------------------------------------------------
  const cov = claim.coverage;
  const loss = panel("Loss",
    facts([["Date", day(claim.loss.date)], ["Cause", words(claim.loss.cause)],
      ["Amount claimed", money(claim.loss.amount_claimed_minor, cur)],
      ["Where", claim.loss.location], ["Injury", claim.loss.injury ? "Yes" : "No"],
      claim.loss.police_reference ? ["Police reference", claim.loss.police_reference] : null,
      ["Reported", `${when(claim.reported_at)} by ${claim.reporter.name} (${words(claim.reporter.relationship)}) via ${claim.channel}`],
      ["Contact", [claim.reporter.email, claim.reporter.phone].filter(Boolean).join(" · ")]]),
    h("p", { class: "quote" }, claim.loss.description),
    h("p", { class: "muted" }, "Triage: ", claim.triage.reasons.join("; ")));

  const coverage = panel("Policy and coverage",
    facts([["Policy", `${claim.policy_id} · ${words(cov.product)} · ${words(cov.policy_status)}`],
      ["Period", `${day(cov.period_start)} to ${day(cov.period_end)}`],
      ["Sum insured", money(cov.sum_insured_minor, cur)], ["Excess", money(cov.excess_minor, cur)],
      ["In force on the loss date", cov.in_force ? "Yes" : "No"],
      ["Cause covered", cov.cause_covered ? "Yes" : "No"]]),
    cov.notes.length ? h("ul", { class: "notes-bad" }, cov.notes.map((n) => h("li", {}, n))) : null,
    cov.confirmed_by ? h("p", { class: "ok" }, `Coverage confirmed by ${cov.confirmed_by}: ${cov.confirmed_note}`) : null,
    !cov.clean && !cov.confirmed_by && allowed["coverage.confirm"]
      ? miniForm({ label: "Confirm coverage", submit: "Confirm coverage",
        fields: [{ name: "note", label: "Why it is covered", multiline: true }],
        run: (v) => post("coverage/confirm", v) }) : null);

  const flags = claim.fraud.flags;
  const fraud = panel(`Fraud flags · score ${ws.fraud_score.score} (${ws.fraud_score.band})`,
    flags.length ? null : h("p", { class: "muted" }, "No rule raised a flag."),
    h("ul", { class: "flags" }, flags.map((f) => h("li", { class: `flag flag-${f.disposition || "open"}`, "data-flag": f.id },
      h("div", { class: "row" }, h("strong", {}, f.label), chip(f.code, "plain"),
        chip(f.disposition ? words(f.disposition) : "Needs a decision",
          f.disposition === "cleared" ? "ok" : f.disposition === "confirmed" ? "bad" : "warn")),
      h("p", {}, f.explanation),
      h("ul", { class: "evidence" }, f.evidence.map((e) =>
        h("li", {}, h("code", {}, e.ref), ` ${e.label}: ${/_minor$/.test(e.ref) ? money(e.value, cur) : e.value}`))),
      f.disposition ? h("p", { class: "muted" }, `${words(f.disposition)} by ${f.disposed_by}: ${f.disposition_note}`)
        : allowed["flag.disposition"] ? miniForm({ label: `Decide ${f.code}`, submit: "Record",
          fields: [{ name: "disposition", label: "Decision",
            options: [["cleared", "Clear: explained"], ["confirmed", "Confirm: a real concern"]] },
          { name: "note", label: "Why", multiline: true }],
          run: (v) => post(`flags/${f.id}/disposition`, v) }) : null))),
    h("p", { class: "muted small" }, "Flags come from named rules over the claim's own facts. A flag is never a decision: a person clears or confirms each one."));

  const latest = ws.ai_assessments[ws.ai_assessments.length - 1];
  const ai = ctx.config.ai_assessment_enabled || latest ? panel("AI assessment",
    latest ? aiView(latest.assessment) : h("p", { class: "muted" }, "Not run yet."),
    ctx.config.ai_assessment_enabled && allowed["ai.assess"]
      ? h("button", { class: "btn", type: "button", onclick: () => post("ai-assessment") },
        latest ? "Run again" : "Run the AI assessment") : null) : null;

  const docs = panel(`Documents (${ws.documents.length})`,
    claim.documents_requested.length ? h("p", { class: "warn" },
      "Requested from the customer: ", claim.documents_requested.map(words).join(", ")) : null,
    h("ul", { class: "files" }, ws.documents.map((d) => h("li", { class: "file" },
      allowed["document.read"] ? h("a", { href: "#", onclick: (e) => { e.preventDefault(); openDocument(d); } }, d.filename) : d.filename,
      h("small", { class: "muted" }, `${words(d.kind)} · ${(d.size / 1024).toFixed(0)} KB · ${when(d.created_at)}`)))),
    allowed["document.add"] && ws.claim.state !== "settled" ? uploadForm(ctx, claim, redraw) : null);

  const notes = panel("Notes and contact",
    h("ul", { class: "timeline" }, ws.notes.map((n) => h("li", {},
      h("small", { class: "muted" }, `${when(n.created_at)} · ${words(n.kind)} · ${n.author_id}`),
      h("p", {}, n.text)))),
    allowed["claim.note"] ? miniForm({ label: "Add a note", submit: "Add note",
      fields: [{ name: "text", label: "Note", multiline: true }],
      run: (v) => post("notes", v) }) : null);

  const audit = ws.audit ? panel("Audit trail",
    h("ol", { class: "audit" }, ws.audit.map((e) => h("li", {},
      h("code", {}, e.action), ` ${when(e.at)} · ${e.actor_id} (${e.actor_role})`,
      e.reason ? h("small", { class: "muted" }, ` — ${e.reason}`) : null)))) : null;

  // ---- the work --------------------------------------------------------------------------
  const fin = ws.financials;
  const open = ["triaged", "assigned", "in_progress", "referred_siu", "payment_pending"].includes(claim.state);
  const work = [];

  if (allowed["claim.assign"] && open) {
    const s = ws.suggested_assignee;
    work.push(panel("Assignment",
      h("p", {}, claim.assignee_name ? `Assigned to ${claim.assignee_name}.` : "Not assigned yet."),
      s ? h("p", { class: "muted" }, `Suggested: ${s.name} — ${s.why}.`) : null,
      miniForm({ label: "Assign", submit: "Assign",
        fields: [{ name: "assignee_id", label: "Adjuster",
          options: (ctx.staffOptions || []).length ? ctx.staffOptions
            : [[s?.id || "", s?.name || "Choose"]] }],
        run: (v) => post("assign", { assignee_id: v.assignee_id }) })));
  } else if (claim.assignee_name) {
    work.push(panel("Assignment", h("p", {}, `Assigned to ${claim.assignee_name}.`)));
  }

  if (allowed["claim.contact"] && open) {
    work.push(panel("Customer contact",
      h("p", { class: "muted" }, claim.sla.first_contact_at
        ? `First contact ${when(claim.sla.first_contact_at)}.`
        : `First contact due ${when(claim.sla.first_contact_due_at)}.`),
      miniForm({ label: "Record contact", submit: "Record contact",
        fields: [{ name: "summary", label: "What was discussed", multiline: true }],
        run: (v) => post("contact", v) }),
      allowed["claim.request_documents"] ? miniForm({ label: "Request documents", submit: "Ask the customer",
        fields: [{ name: "kind", label: "Document", options: ctx.config.document_kinds.map((k) => [k, words(k)]) },
          { name: "message", label: "Message to the customer" }],
        run: (v) => post("request-documents", { kinds: [v.kind], message: v.message }) }) : null));
  }

  work.push(panel("Money",
    facts([["Reserve", money(fin.reserve_minor, cur)], ["Paid", money(fin.paid_minor, cur)],
      ["Committed (paid, approved or waiting)", money(fin.committed_minor, cur)],
      ["Available to pay", money(fin.available_minor, cur)]]),
    allowed["reserve.set"] && open ? miniForm({ label: "Set the reserve", submit: "Set reserve",
      fields: [{ name: "amount_minor", label: "New reserve", money: true },
        { name: "reason", label: "Why", multiline: true }],
      run: (v) => post("reserve", v) }) : null,
    ws.reserves.length ? h("ul", { class: "ledger" }, ws.reserves.map((r) => h("li", {},
      `${money(r.previous_minor, cur)} → ${money(r.amount_minor, cur)} `, chip(words(r.status),
        r.status === "applied" ? "ok" : r.status === "rejected" ? "bad" : "warn"),
      h("small", { class: "muted" }, ` ${r.reason}`)))) : null));

  if (allowed["payout.request"] && open) {
    const blockers = ws.payout_blockers;
    work.push(panel("Request a payout",
      blockers.length ? h("ul", { class: "notes-bad", "data-blockers": "" },
        blockers.map((b) => h("li", {}, b))) : null,
      blockers.length ? null : miniForm({ label: "Request a payout", submit: "Request payout",
        tone: "btn btn-primary",
        fields: [{ name: "amount_minor", label: "Amount", money: true },
          { name: "payee_name", label: "Payee name", value: claim.payee?.name || claim.holder_name },
          { name: "payee_account", label: "Payee account", value: claim.payee?.account || "" },
          { name: "final", label: "Final payment (closes the claim when it settles)", type: "checkbox" },
          { name: "reason", label: "What it pays for", multiline: true }],
        run: (v) => post("payouts", v) }),
      h("p", { class: "muted small" }, "Every payout needs a second person whose payout authority covers it. It then goes out through the payments connector.")));
  }

  if (ws.payouts.length) {
    work.push(panel("Payouts", h("ul", { class: "ledger" }, ws.payouts.map((p) => h("li", { "data-payout": p.id },
      `${money(p.amount_minor, p.currency)} to ${p.payee_name} (${p.payee_account_masked}) `,
      chip(words(p.status), p.status === "settled" ? "ok" : ["declined", "rejected", "returned"].includes(p.status) ? "bad" : "warn"),
      p.final ? chip("Final", "plain") : null,
      p.decline_reason ? h("small", { class: "bad" }, ` ${words(p.decline_reason)}`) : null,
      p.status === "submitted" && ctx.config.sandbox && ctx.me.kind === "user"
        ? h("button", { class: "btn btn-quiet", type: "button",
          onclick: () => api(`/api/sandbox/payouts/${p.id}/settle`, { method: "POST" }).then(redraw) },
        "Simulate rail settlement") : null)))));
  }

  const pending = ws.approvals.filter((a) => a.status === "pending");
  if (pending.length) {
    work.push(panel("Waiting for approval", h("ul", { class: "ledger" }, pending.map((a) => h("li", {},
      `${words(a.kind)} ${money(a.amount_minor, a.currency)} · needs ${words(a.required_role)} `,
      a.can_decide ? h("a", { href: "#/approvals", class: "btn btn-quiet" }, "Decide")
        : h("small", { class: "muted" }, a.why_not))))));
  }

  const decide = [];
  if (allowed["claim.refer_siu"] && ["assigned", "in_progress"].includes(claim.state)) {
    decide.push(miniForm({ label: "Refer to SIU", submit: "Refer to SIU",
      fields: [{ name: "reason", label: "Why it needs investigating", multiline: true }],
      run: (v) => post("refer-siu", v) }));
  }
  if (allowed["siu.clear"] && claim.state === "referred_siu") {
    decide.push(miniForm({ label: "Clear the SIU referral", submit: "Clear referral",
      fields: [{ name: "finding", label: "The investigation's finding", multiline: true }],
      run: (v) => post("clear-siu", v) }));
  }
  if (allowed["claim.decline"] && ["triaged", "assigned", "in_progress", "referred_siu"].includes(claim.state)) {
    decide.push(miniForm({ label: "Decline the claim", submit: "Decline", tone: "btn btn-danger",
      fields: [{ name: "reason_code", label: "Reason", options: ctx.config.decline_reasons.map((r) => [r, words(r)]) },
        { name: "note", label: "The explanation sent to the customer", multiline: true }],
      run: (v) => post("decline", v) }));
  }
  if (claim.siu) work.push(panel("Special investigations", facts([["Referred", `${when(claim.siu.referred_at)} by ${claim.siu.referred_by}`],
    ["Why", claim.siu.reason], claim.siu.outcome ? ["Outcome", `${words(claim.siu.outcome)}: ${claim.siu.finding}`] : null])));
  if (decide.length) work.push(panel("Decisions", ...decide));
  if (claim.decision) work.push(panel("Decision", facts([["Outcome", words(claim.decision.outcome)],
    claim.decision.reason_code ? ["Reason", words(claim.decision.reason_code)] : null,
    ["By", claim.decision.by], ["When", when(claim.decision.at)], claim.decision.note ? ["Note", claim.decision.note] : null])));

  const cv = ws.customer_view;
  work.push(panel("What the customer sees", h("p", {}, h("strong", {}, cv.stage_label)),
    h("p", { class: "muted" }, cv.next_step)));

  return [head, h("div", { class: "ws-grid" },
    h("div", { class: "ws-file" }, loss, coverage, fraud, ai, docs, notes, audit),
    h("aside", { class: "ws-work", "aria-label": "Work on this claim" }, work))];
}

function aiView(a) {
  if (!a.available) return h("p", { class: "warn" }, `The AI assessment is unavailable (${a.error}). The rules and your review still apply.`);
  return h("div", { class: "ai" },
    h("p", {}, chip(a.label, "plain"), " ", chip(words(a.recommendation), "warn"),
      h("small", { class: "muted" }, ` ${a.supported} of ${a.total} sentences cited · ${a.model}`)),
    h("ul", {}, a.sentences.map((s) => h("li", { class: s.supported ? "" : "unsupported" },
      s.text, " ", s.citations.map((c) => h("code", { class: "cite" }, c)),
      s.supported ? null : h("small", { class: "bad" }, " Unsupported: no citation to this claim's evidence")))));
}

function uploadForm(ctx, claim, redraw) {
  const error = h("p", { class: "bad", role: "alert", hidden: true });
  const kind = h("select", { name: "kind", "aria-label": "Document type" },
    ctx.config.document_kinds.map((k) => h("option", { value: k }, words(k))));
  const file = h("input", { type: "file", name: "file", "aria-label": "File",
    accept: ctx.config.allowed_document_types.join(",") });
  return h("form", { class: "mini", "aria-label": "Add a document", onsubmit: async (e) => {
    e.preventDefault();
    error.hidden = true;
    if (!file.files.length) { error.textContent = "Choose a file."; error.hidden = false; return; }
    const data = new FormData();
    data.append("kind", kind.value);
    data.append("file", file.files[0], file.files[0].name);
    try {
      await api(`/api/claims/${claim.id}/documents`, { method: "POST", form: data });
      await redraw();
    } catch (err) { error.textContent = err.message; error.hidden = false; }
  } }, h("div", { class: "mini-fields" }, kind, file), h("button", { class: "btn", type: "submit" }, "Upload"), error);
}

async function openDocument(doc) {
  const response = await fetch(apiUrl(`/api/documents/${encodeURIComponent(doc.id)}/content`), {
    headers: { Authorization: `Bearer ${session.get() || session.memory}` } });
  const blob = await response.blob();
  window.open(URL.createObjectURL(blob), "_blank", "noopener");
}
