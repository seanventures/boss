// Reserve and payout approvals: what waits, whose authority it needs, and whether you may
// decide it (never your own request; never above your limit). The server enforces both.
import { api, chip, clear, h, money, when, words } from "./lib.js";

export async function renderApprovals(ctx) {
  const root = h("section", { class: "stack" });
  const list = h("div", { class: "approval-list", "aria-live": "polite" });
  const limits = ctx.config.limits[ctx.me.role];

  const load = async () => {
    const rows = await api("/api/approvals");
    clear(list);
    if (!rows.length) {
      list.append(h("p", { class: "empty" }, "Nothing is waiting for approval."));
      return;
    }
    const mine = rows.filter((r) => r.can_decide);
    const others = rows.filter((r) => !r.can_decide);
    if (mine.length) list.append(h("h2", {}, `For you (${mine.length})`), ...mine.map(card));
    if (others.length) list.append(h("h2", {}, `Waiting for someone else (${others.length})`), ...others.map(card));
  };

  const card = (a) => {
    const note = h("textarea", { name: "note", rows: "2", "aria-label": "Note",
      placeholder: "Note (required to reject)" });
    const error = h("p", { class: "bad", role: "alert", hidden: true });
    const decide = async (decision) => {
      error.hidden = true;
      try {
        await api(`/api/approvals/${a.id}/decision`, { method: "POST",
          body: { decision, note: note.value } });
        await load();
        ctx.refreshBadge?.();
      } catch (err) { error.textContent = err.message; error.hidden = false; }
    };
    return h("article", { class: "card approval", "data-approval": a.id },
      h("div", { class: "row wrap" },
        h("strong", {}, `${words(a.kind)} · ${money(a.amount_minor, a.currency)}`),
        chip(`Needs ${words(a.required_role)} or above`, "plain"),
        h("a", { href: `#/claims/${a.claim_id}` }, `${a.claim_number} · ${a.holder_name}`)),
      h("p", {}, a.reason),
      h("p", { class: "muted small" }, `Requested by ${a.requested_by} · ${when(a.requested_at)}`),
      a.can_decide ? h("div", { class: "decide" }, note,
        h("div", { class: "actions" },
          h("button", { class: "btn btn-primary", type: "button", onclick: () => decide("approve") }, "Approve"),
          h("button", { class: "btn btn-danger", type: "button", onclick: () => decide("reject") }, "Reject")),
        error)
        : h("p", { class: "muted" }, a.why_not));
  };

  root.append(h("div", { class: "page-head" }, h("h1", {}, "Approvals")),
    limits ? h("p", { class: "muted" }, `Your authority: reserves up to ${money(limits.reserve_minor, ctx.config.currency)}, `
      + `payouts up to ${money(limits.payout_minor, ctx.config.currency)}. You never approve your own request.`)
      : h("p", { class: "muted" }, "Your role holds no approval authority; you can see what waits."),
    list);
  await load();
  return root;
}
