// First notice of loss: find the policy, say what happened, who to reach, who to pay, and
// attach documents. The browser pre-checks type and size for a quick answer; the server
// checks the file's own bytes and is the authority.
import { api, chip, clear, day, h, toMinor, words } from "./lib.js";

const EXTENSIONS = { "application/pdf": [".pdf"], "image/jpeg": [".jpg", ".jpeg"],
  "image/png": [".png"], "image/webp": [".webp"] };

export function precheckFile(file, config) {
  const maxBytes = Number(config.max_document_mb) * 1024 * 1024;
  if (!file.size) return "The file is empty.";
  if (file.size > maxBytes) return `The file is larger than ${config.max_document_mb} MB.`;
  const name = String(file.name || "").toLowerCase();
  const ok = config.allowed_document_types.some((t) => t === file.type
    || (EXTENSIONS[t] || []).some((ext) => name.endsWith(ext)));
  if (!ok) {
    const accepted = config.allowed_document_types.map((t) => t.split("/")[1].toUpperCase());
    return `This type is not accepted (accepted: ${accepted.join(", ")}).`;
  }
  return null;
}

function field(label, input, hint) {
  const id = input.id || `f-${Math.random().toString(36).slice(2, 9)}`;
  input.id = id;
  return h("div", { class: "field" }, h("label", { for: id }, label), input,
    hint ? h("small", { class: "muted" }, hint) : null);
}

export async function renderFnol(ctx) {
  const { config } = ctx;
  let policy = null;
  const files = [];
  const root = h("section", { class: "stack narrow" });
  const errors = h("div", { class: "alert alert-bad", role: "alert", hidden: true });

  // ---- policy ------------------------------------------------------------------------------
  const search = h("input", { type: "search", name: "policy_query", autocomplete: "off",
    placeholder: "Policyholder surname or policy number" });
  const results = h("div", { class: "results", "aria-live": "polite" });
  const chosen = h("div", { class: "policy-card", hidden: true });
  const causeSelect = h("select", { name: "cause", required: true });

  const choose = async (id) => {
    const found = await api(`/api/policies/${encodeURIComponent(id)}`);
    policy = found.policy;
    clear(results);
    clear(chosen).append(
      h("div", { class: "row" }, h("strong", {}, policy.holder_name),
        chip(words(policy.status), policy.status === "active" ? "ok" : "bad")),
      h("div", { class: "muted" }, `${policy.id} · ${words(policy.product)} · `
        + `${day(policy.start_at)} to ${day(policy.end_at)}`),
      h("button", { class: "btn btn-quiet", type: "button",
        onclick: () => { policy = null; chosen.hidden = true; search.focus(); } }, "Change"));
    chosen.hidden = false;
    clear(causeSelect).append(h("option", { value: "" }, "Choose a cause"));
    const covered = new Set(found.covered_causes);
    for (const cause of config.causes) {
      causeSelect.append(h("option", { value: cause },
        words(cause) + (covered.has(cause) ? "" : " (not usually covered)")));
    }
  };

  let timer;
  search.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const q = search.value.trim();
      clear(results);
      if (q.length < 2) return;
      const rows = await api(`/api/policies?q=${encodeURIComponent(q)}`);
      if (!rows.length) results.append(h("p", { class: "muted" }, "No policy matches."));
      for (const p of rows) {
        results.append(h("button", { type: "button", class: "result", "data-policy": p.id,
          onclick: () => choose(p.id) },
          h("strong", {}, p.holder_name), ` ${p.id} · ${words(p.product)} · ${words(p.status)}`));
      }
    }, 200);
  });

  // ---- the loss, the reporter, the payee -----------------------------------------------------
  const inputs = {
    date: h("input", { type: "date", name: "loss_date", required: true }),
    description: h("textarea", { name: "description", rows: "4", required: true,
      minlength: "10", maxlength: "4000" }),
    location: h("input", { name: "location", maxlength: "300" }),
    amount: h("input", { name: "amount", inputmode: "decimal", required: true,
      placeholder: "0.00" }),
    injury: h("input", { type: "checkbox", name: "injury" }),
    police: h("input", { name: "police_reference", maxlength: "60" }),
    reporterName: h("input", { name: "reporter_name", required: true, maxlength: "120" }),
    email: h("input", { type: "email", name: "reporter_email", maxlength: "200" }),
    phone: h("input", { type: "tel", name: "reporter_phone", maxlength: "40" }),
    relationship: h("select", { name: "relationship" },
      ["policyholder", "family_member", "broker", "third_party"].map((r) =>
        h("option", { value: r }, words(r)))),
    payeeName: h("input", { name: "payee_name", maxlength: "120" }),
    payeeAccount: h("input", { name: "payee_account", maxlength: "34", autocomplete: "off" }),
  };
  const extras = (config.fields.fnol_extra_fields || []).map((f) => ({
    spec: f, input: h("input", { name: `extra_${f.key}`, required: !!f.required }),
  }));

  // ---- documents -----------------------------------------------------------------------------
  const fileList = h("ul", { class: "files" });
  const fileInput = h("input", { type: "file", multiple: true, name: "documents",
    accept: config.allowed_document_types.join(",") });
  const drawFiles = () => {
    clear(fileList);
    files.forEach((entry, i) => {
      const kind = h("select", { "aria-label": `Type of ${entry.file.name}`,
        onchange: (e) => { entry.kind = e.target.value; } },
        config.document_kinds.map((k) => h("option", { value: k, selected: k === entry.kind },
          words(k))));
      fileList.append(h("li", { class: entry.problem ? "file file-bad" : "file" },
        h("span", {}, entry.file.name), entry.problem
          ? h("small", { class: "bad" }, entry.problem) : kind,
        h("button", { type: "button", class: "btn btn-quiet", "aria-label": `Remove ${entry.file.name}`,
          onclick: () => { files.splice(i, 1); drawFiles(); } }, "Remove")));
    });
  };
  fileInput.addEventListener("change", () => {
    for (const file of fileInput.files) {
      files.push({ file, kind: file.type.startsWith("image/") ? "photo" : "other",
        problem: precheckFile(file, config) });
    }
    fileInput.value = "";
    drawFiles();
  });

  // ---- submit --------------------------------------------------------------------------------
  const submit = h("button", { class: "btn btn-primary", type: "submit" }, "Submit the claim");
  const form = h("form", { class: "card form", novalidate: true, onsubmit: async (e) => {
    e.preventDefault();
    errors.hidden = true;
    const problems = [];
    if (!policy) problems.push("Find and choose the policy first.");
    const amount = toMinor(inputs.amount.value);
    if (amount === null || amount <= 0) problems.push("Enter the amount claimed, like 1250.00.");
    if (files.some((f) => f.problem)) problems.push("Remove the files that cannot be accepted.");
    if (problems.length) {
      errors.textContent = problems.join(" ");
      errors.hidden = false;
      return;
    }
    const payload = {
      policy_id: policy.id, channel: "agent",
      loss: { date: inputs.date.value, cause: causeSelect.value,
        description: inputs.description.value, location: inputs.location.value,
        amount_claimed_minor: amount, injury: inputs.injury.checked,
        police_reference: inputs.police.value },
      reporter: { name: inputs.reporterName.value, email: inputs.email.value,
        phone: inputs.phone.value, relationship: inputs.relationship.value },
      extra_fields: Object.fromEntries(extras.map((x) => [x.spec.key, x.input.value])),
    };
    if (inputs.payeeAccount.value.trim()) {
      payload.payee = { name: inputs.payeeName.value || inputs.reporterName.value,
        account: inputs.payeeAccount.value };
    }
    submit.disabled = true;
    submit.textContent = "Submitting…";
    try {
      const claim = await api("/api/claims", { method: "POST", body: payload });
      const failed = [];
      for (const entry of files) {
        const data = new FormData();
        data.append("kind", entry.kind);
        data.append("file", entry.file, entry.file.name);
        try {
          await api(`/api/claims/${claim.id}/documents`, { method: "POST", form: data });
        } catch (error) { failed.push(`${entry.file.name}: ${error.message}`); }
      }
      if (failed.length) {
        try { sessionStorage.setItem("claims.flash", failed.join(" ")); } catch { /* ignore */ }
      }
      ctx.navigate(`#/claims/${claim.id}`);
    } catch (error) {
      errors.textContent = error.message;
      errors.hidden = false;
      submit.disabled = false;
      submit.textContent = "Submit the claim";
    }
  } },
  h("fieldset", {}, h("legend", {}, "Policy"),
    field("Find the policy", search), results, chosen),
  h("fieldset", {}, h("legend", {}, "What happened"),
    h("div", { class: "grid-2" },
      field("Date of loss", inputs.date),
      field("Cause", causeSelect, "Choose the policy to see what it covers.")),
    field("Description", inputs.description, "In the customer's words: what, where, how."),
    h("div", { class: "grid-2" },
      field("Where it happened", inputs.location),
      field(`Amount claimed (${config.currency})`, inputs.amount)),
    h("div", { class: "grid-2" },
      h("label", { class: "check" }, inputs.injury, " Someone was injured"),
      field("Police reference (if any)", inputs.police))),
  h("fieldset", {}, h("legend", {}, "Who reported it"),
    h("div", { class: "grid-2" }, field("Name", inputs.reporterName),
      field("Relationship", inputs.relationship)),
    h("div", { class: "grid-2" }, field("Email", inputs.email), field("Phone", inputs.phone))),
  h("fieldset", {}, h("legend", {}, "Who we pay (optional now)"),
    h("div", { class: "grid-2" }, field("Payee name", inputs.payeeName),
      field("Payee account", inputs.payeeAccount, "Screens and the customer portal show only its last four digits."))),
  extras.length ? h("fieldset", {}, h("legend", {}, "More details"),
    extras.map((x) => field(x.spec.label + (x.spec.required ? "" : " (optional)"), x.input))) : null,
  h("fieldset", {}, h("legend", {}, "Documents"),
    field("Photos, reports, estimates", fileInput,
      `PDF, JPEG or PNG, up to ${config.max_document_mb} MB each. You can add more later.`),
    fileList),
  errors,
  h("div", { class: "actions" }, submit));

  root.append(h("div", { class: "page-head" }, h("h1", {}, config.forms.fnol_title)),
    h("p", { class: "muted" }, config.forms.fnol_intro), form);
  return root;
}
