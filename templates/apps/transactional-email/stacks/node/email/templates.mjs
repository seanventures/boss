// The connector's message templates: the full retail set (welcome, verify email, password reset,
// invite, order confirmation, payment failed, shipped, delivered, refund issued, abandoned cart)
// plus a general notification. Each template declares a `class` ("transactional" | "marketing"),
// a `vars` contract (the variable names it needs) and a `render(vars, theme)` function returning
// {subject, text, html}. Every variable is escaped in the HTML part, and CR/LF never reach a
// subject (no header injection). Restyle them in the app's own voice and brand by passing
// `templates` to createEmail, and its own colors/logo/font by passing `theme`; keep the escaping.

export function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function oneLine(value) {
  return String(value ?? "").replace(/[\r\n\t]+/g, " ").trim().slice(0, 200);
}

export const DEFAULT_THEME = {
  primaryColor: "#1f6feb",
  textColor: "#1f2328",
  mutedColor: "#6e7781",
  logoUrl: "",
  font: "system-ui,sans-serif",
};

function safeLogoUrl(theme) {
  const url = String(theme.logoUrl || "");
  return /^https?:\/\/[^\s"<>]+$/i.test(url) ? url : "";
}

function layout(theme, appName, bodyHtml) {
  const t = { ...DEFAULT_THEME, ...theme };
  const logo = safeLogoUrl(t);
  const logoHtml = logo ? `<p><img src="${escapeHtml(logo)}" alt="${escapeHtml(appName)}" style="max-height:32px"></p>` : "";
  return `<!doctype html><html><body style="font-family:${escapeHtml(t.font)};line-height:1.5;color:${escapeHtml(t.textColor)}">` +
    `${logoHtml}${bodyHtml}<p style="color:${escapeHtml(t.mutedColor)};font-size:12px">${escapeHtml(appName)}</p></body></html>`;
}

function button(theme, url, label) {
  const t = { ...DEFAULT_THEME, ...theme };
  return `<p><a href="${escapeHtml(url)}" style="display:inline-block;padding:10px 16px;border-radius:6px;` +
    `background:${escapeHtml(t.primaryColor)};color:#fff;text-decoration:none">${escapeHtml(label)}</a></p>`;
}

function money(value) {
  return escapeHtml(value);
}

function orderLines(lines) {
  return (lines || [])
    .map((l) => `<tr><td>${escapeHtml(l.name)}</td><td>${escapeHtml(l.qty)}</td><td>${escapeHtml(l.price)}</td></tr>`)
    .join("");
}

function orderLinesText(lines) {
  return (lines || []).map((l) => `  ${l.qty} x ${l.name} - ${l.price}`).join("\n");
}

export const DEFAULT_TEMPLATES = {
  password_reset: {
    class: "transactional",
    vars: ["url", "minutes"],
    render: ({ appName, url, minutes }, theme) => ({
      subject: `Reset your ${appName} password`,
      text: `Someone asked to reset the password for this address on ${appName}.\n\n` +
        `Open this link within ${minutes} minutes to choose a new one:\n${url}\n\n` +
        "If it was not you, ignore this email: your password stays the same.",
      html: layout(theme, appName, `<p>Someone asked to reset the password for this address on ${escapeHtml(appName)}.</p>` +
        button(theme, url, "Choose a new password") +
        `<p>The link works once, within ${escapeHtml(minutes)} minutes. If it was not you, ignore this email: ` +
        "your password stays the same.</p>"),
    }),
  },
  invite: {
    class: "transactional",
    vars: ["url", "inviter", "role", "hours"],
    render: ({ appName, url, inviter, role, hours }, theme) => ({
      subject: `${inviter ? `${inviter} invited you` : "You are invited"} to ${appName}`,
      text: `${inviter || "Someone"} invited you to ${appName} as ${role}.\n\n` +
        `Accept within ${Math.round(hours / 24)} days:\n${url}`,
      html: layout(theme, appName, `<p>${escapeHtml(inviter || "Someone")} invited you to ${escapeHtml(appName)} as ` +
        `<b>${escapeHtml(role)}</b>.</p>` + button(theme, url, "Accept the invite") +
        `<p>The invite works once, within ${escapeHtml(Math.round(hours / 24))} days.</p>`),
    }),
  },
  notification: {
    class: "transactional",
    vars: ["title", "body"],
    render: ({ appName, title, body, url, action }, theme) => ({
      subject: title,
      text: `${body}${url ? `\n\n${url}` : ""}`,
      html: layout(theme, appName, `<p><b>${escapeHtml(title)}</b></p><p>${escapeHtml(body).replace(/\n/g, "<br>")}</p>` +
        (url ? button(theme, url, action || "Open") : "")),
    }),
  },
  welcome: {
    class: "transactional",
    vars: ["url"],
    render: ({ appName, url }, theme) => ({
      subject: `Welcome to ${appName}`,
      text: `Thanks for joining ${appName}. Get started here:\n${url}`,
      html: layout(theme, appName, `<p>Thanks for joining ${escapeHtml(appName)}.</p>` + button(theme, url, "Get started")),
    }),
  },
  verify_email: {
    class: "transactional",
    vars: ["url"],
    render: ({ appName, url }, theme) => ({
      subject: `Verify your email for ${appName}`,
      text: `Confirm this address is yours on ${appName}:\n${url}\n\nIf you did not request this, ignore this email.`,
      html: layout(theme, appName, `<p>Confirm this address is yours on ${escapeHtml(appName)}.</p>` +
        button(theme, url, "Verify email") + "<p>If you did not request this, ignore this email.</p>"),
    }),
  },
  order_confirmation: {
    class: "transactional",
    vars: ["lines", "total", "address", "orderUrl"],
    render: ({ appName, lines, total, address, orderUrl }, theme) => ({
      subject: `Your ${appName} order is confirmed`,
      text: `Thanks for your order from ${appName}.\n\n${orderLinesText(lines)}\n\nTotal: ${total}\nShipping to: ${address}\n\n` +
        `Track your order:\n${orderUrl}`,
      html: layout(theme, appName, `<p>Thanks for your order from ${escapeHtml(appName)}.</p>` +
        `<table>${orderLines(lines)}</table><p>Total: ${money(total)}</p><p>Shipping to: ${escapeHtml(address)}</p>` +
        button(theme, orderUrl, "View order")),
    }),
  },
  payment_failed: {
    class: "transactional",
    vars: ["url"],
    render: ({ appName, url }, theme) => ({
      subject: `We could not take payment for your ${appName} order`,
      text: `We could not charge your card for your recent order on ${appName}.\n\nUpdate your payment details:\n${url}`,
      html: layout(theme, appName, `<p>We could not charge your card for your recent order on ${escapeHtml(appName)}.</p>` +
        button(theme, url, "Update payment details")),
    }),
  },
  shipped: {
    class: "transactional",
    vars: ["carrier", "trackingNumber", "trackingUrl"],
    render: ({ appName, carrier, trackingNumber, trackingUrl }, theme) => ({
      subject: `Your ${appName} order has shipped`,
      text: `Your order shipped with ${carrier} (tracking ${trackingNumber}).\n\nTrack it:\n${trackingUrl}`,
      html: layout(theme, appName, `<p>Your order shipped with ${escapeHtml(carrier)} ` +
        `(tracking ${escapeHtml(trackingNumber)}).</p>` + button(theme, trackingUrl, "Track package")),
    }),
  },
  delivered: {
    class: "transactional",
    vars: [],
    render: ({ appName }, theme) => ({
      subject: `Your ${appName} order was delivered`,
      text: `Your order from ${appName} was delivered. We hope you enjoy it.`,
      html: layout(theme, appName, "<p>Your order was delivered. We hope you enjoy it.</p>"),
    }),
  },
  refund_issued: {
    class: "transactional",
    vars: ["amount", "partial"],
    render: ({ appName, amount, partial }, theme) => ({
      subject: `Your ${appName} refund has been issued`,
      text: `A ${partial ? "partial " : ""}refund of ${amount} has been issued for your order on ${appName}.`,
      html: layout(theme, appName, `<p>A ${partial ? "partial " : ""}refund of ${money(amount)} has been issued ` +
        `for your order on ${escapeHtml(appName)}.</p>`),
    }),
  },
  abandoned_cart: {
    class: "marketing",
    vars: ["url"],
    render: ({ appName, url }, theme) => ({
      subject: `You left something in your ${appName} cart`,
      text: `Your cart on ${appName} is waiting for you:\n${url}`,
      html: layout(theme, appName, `<p>Your cart is waiting for you.</p>` + button(theme, url, "Return to cart")),
    }),
  },
};

export function render(templates, name, vars, theme = DEFAULT_THEME) {
  const tpl = templates[name];
  if (!tpl || typeof tpl.render !== "function") throw new Error(`no email template named ${name}`);
  for (const key of tpl.vars || []) {
    if (vars[key] === undefined || vars[key] === null) throw new Error(`email template ${name} needs "${key}"`);
  }
  const out = tpl.render(vars, theme);
  const subject = oneLine(out.subject);
  if (!subject || !out.text) throw new Error(`email template ${name} gave no subject or text`);
  return { subject, text: String(out.text), html: out.html ? String(out.html) : undefined, class: tpl.class };
}
