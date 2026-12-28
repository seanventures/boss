// The connector's message templates: the full retail set (welcome, verify email, password reset,
// invite, order confirmation, payment failed, shipped, delivered, refund issued, abandoned cart)
// plus a general notification. Each template declares a `class` ("transactional" | "marketing"),
// a `vars` contract (the variable names it needs) and a `render(vars, theme)` function returning
// {subject, text, html}. Every variable is escaped in the HTML part, and CR/LF never reach a
// subject (no header injection). Restyle them in the app's own voice and brand by passing
// `templates` to createEmail, and its own colors/logo/font by passing `theme`; keep the escaping.

// A caller-supplied template name or vars, not a bug in the connector: the route layer maps
// this to 400, never 500.
export class EmailInputError extends Error {}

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

// A theme color must be a hex code or a plain CSS color keyword: nothing that could break out of
// a style attribute or inject a CSS declaration (no ";", "(", "url(", etc).
function safeColor(value, fallback) {
  const v = String(value ?? "");
  return /^#[0-9a-fA-F]{3,8}$|^[a-zA-Z]{3,20}$/.test(v) ? v : fallback;
}

// A theme font stack: letters, digits, spaces, commas, hyphens and quotes only.
function safeFont(value, fallback) {
  const v = String(value ?? "");
  return /^[A-Za-z0-9 ,'"_-]{1,120}$/.test(v) ? v : fallback;
}

function safeTheme(theme) {
  const t = { ...DEFAULT_THEME, ...theme };
  return {
    primaryColor: safeColor(t.primaryColor, DEFAULT_THEME.primaryColor),
    textColor: safeColor(t.textColor, DEFAULT_THEME.textColor),
    mutedColor: safeColor(t.mutedColor, DEFAULT_THEME.mutedColor),
    logoUrl: t.logoUrl,
    font: safeFont(t.font, DEFAULT_THEME.font),
  };
}

function layout(theme, appName, bodyHtml) {
  const t = safeTheme(theme);
  const logo = safeLogoUrl(t);
  const logoHtml = logo ? `<p><img src="${escapeHtml(logo)}" alt="${escapeHtml(appName)}" style="max-height:32px"></p>` : "";
  return `<!doctype html><html><head><meta charset="utf-8">` +
    `<meta name="viewport" content="width=device-width,initial-scale=1">` +
    `<style>body{margin:0;padding:0}.email-wrap{max-width:600px;margin:0 auto;padding:24px}` +
    `img{max-width:100%}table{width:100%;max-width:100%}` +
    `@media (max-width:480px){.email-wrap{padding:16px}table{display:block;overflow-x:auto}}</style>` +
    `</head><body style="font-family:${escapeHtml(t.font)};line-height:1.5;color:${escapeHtml(t.textColor)}">` +
    `<div class="email-wrap">${logoHtml}${bodyHtml}` +
    `<p style="color:${escapeHtml(t.mutedColor)};font-size:12px">${escapeHtml(appName)}</p></div></body></html>`;
}

function button(theme, url, label) {
  const t = safeTheme(theme);
  return `<p><a href="${escapeHtml(url)}" style="display:inline-block;padding:10px 16px;border-radius:6px;` +
    `background:${escapeHtml(t.primaryColor)};color:#fff;text-decoration:none">${escapeHtml(label)}</a></p>`;
}

function money(value) {
  return escapeHtml(value);
}

function orderLines(lines) {
  return (lines || [])
    .filter((l) => l && typeof l === "object")
    .map((l) => `<tr><td>${escapeHtml(l.name ?? "")}</td><td>${escapeHtml(l.qty ?? "")}</td><td>${escapeHtml(l.price ?? "")}</td></tr>`)
    .join("");
}

function orderLinesText(lines) {
  return (lines || [])
    .filter((l) => l && typeof l === "object")
    .map((l) => `  ${l.qty ?? ""} x ${l.name ?? ""} - ${l.price ?? ""}`)
    .join("\n");
}

export const DEFAULT_TEMPLATES = {
  password_reset: {
    class: "transactional",
    vars: ["url", "minutes"],
    varTypes: { url: "string", minutes: "number" },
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
    varTypes: { url: "string", inviter: "string", role: "string", hours: "number" },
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
    varTypes: { title: "string", body: "string" },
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
    varTypes: { url: "string" },
    render: ({ appName, url }, theme) => ({
      subject: `Welcome to ${appName}`,
      text: `Thanks for joining ${appName}. Get started here:\n${url}`,
      html: layout(theme, appName, `<p>Thanks for joining ${escapeHtml(appName)}.</p>` + button(theme, url, "Get started")),
    }),
  },
  verify_email: {
    class: "transactional",
    vars: ["url"],
    varTypes: { url: "string" },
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
    // subtotal/shipping/tax are optional: when the app's own checkout has them, they print as an
    // itemised breakdown above the total; omitting them keeps the single-total layout other
    // callers (and this connector's own tests) already rely on.
    varTypes: { lines: "array", total: "string", address: "string", orderUrl: "string",
      subtotal: "string", shipping: "string", tax: "string" },
    render: ({ appName, lines, total, address, orderUrl, subtotal, shipping, tax }, theme) => {
      const breakdown = [
        subtotal !== undefined ? `Subtotal: ${subtotal}` : null,
        shipping !== undefined ? `Shipping: ${shipping}` : null,
        tax !== undefined ? `Tax: ${tax}` : null,
      ].filter(Boolean);
      const breakdownHtml = breakdown.length
        ? breakdown.map((line) => `<p>${escapeHtml(line)}</p>`).join("")
        : "";
      return {
        subject: `Your ${appName} order is confirmed`,
        text: `Thanks for your order from ${appName}.\n\n${orderLinesText(lines)}\n\n` +
          (breakdown.length ? `${breakdown.join("\n")}\n` : "") +
          `Total: ${total}\nShipping to: ${address}\n\nTrack your order:\n${orderUrl}`,
        html: layout(theme, appName, `<p>Thanks for your order from ${escapeHtml(appName)}.</p>` +
          `<table>${orderLines(lines)}</table>${breakdownHtml}<p>Total: ${money(total)}</p>` +
          `<p>Shipping to: ${escapeHtml(address)}</p>` + button(theme, orderUrl, "View order")),
      };
    },
  },
  payment_failed: {
    class: "transactional",
    vars: ["url"],
    varTypes: { url: "string" },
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
    varTypes: { carrier: "string", trackingNumber: "string", trackingUrl: "string" },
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
    varTypes: { amount: "string", partial: "boolean" },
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
    varTypes: { url: "string" },
    render: ({ appName, url }, theme) => ({
      subject: `You left something in your ${appName} cart`,
      text: `Your cart on ${appName} is waiting for you:\n${url}`,
      html: layout(theme, appName, `<p>Your cart is waiting for you.</p>` + button(theme, url, "Return to cart")),
    }),
  },
};

// The runtime type-check behind a template's optional `varTypes` contract: "array" (Array.isArray),
// "boolean", "number" (finite) or "string" (the typeof name). An absent key is checked only when
// `vars` names it as required (the plain `vars` presence contract, above); `varTypes` adds a
// SHAPE check for whichever of those keys are present, so `lines: "not an array"` or
// `partial: "yes"` is refused before anything renders or sends, same as a missing variable.
function matchesType(value, type) {
  if (type === "array") return Array.isArray(value);
  if (type === "boolean") return typeof value === "boolean";
  if (type === "number") return typeof value === "number" && Number.isFinite(value);
  if (type === "string") return typeof value === "string";
  return true; // an unknown declared type never blocks a send; it is a contract bug, not a caller's
}

// Fix the class, not the instance: a caller-supplied template registry (the `templates` option
// to createEmail) must shape up like the built-in ones before anything can be sent with it, or
// an old function-style template silently breaks at send time instead of at startup.
export function validateTemplates(templates) {
  for (const [name, tpl] of Object.entries(templates || {})) {
    if (!tpl || typeof tpl !== "object") throw new Error(`email template "${name}" must be an object with class, vars and render`);
    if (tpl.class !== "transactional" && tpl.class !== "marketing") {
      throw new Error(`email template "${name}" needs class: "transactional" or "marketing"`);
    }
    if (!Array.isArray(tpl.vars)) throw new Error(`email template "${name}" needs a vars array (its variable contract)`);
    if (typeof tpl.render !== "function") throw new Error(`email template "${name}" needs a render(vars, theme) function`);
  }
}

export function render(templates, name, vars, theme = DEFAULT_THEME) {
  const tpl = templates[name];
  if (!tpl || typeof tpl.render !== "function") throw new EmailInputError(`no email template named ${name}`);
  for (const key of tpl.vars || []) {
    if (vars[key] === undefined || vars[key] === null) throw new EmailInputError(`email template ${name} needs "${key}"`);
  }
  for (const [key, type] of Object.entries(tpl.varTypes || {})) {
    if (vars[key] === undefined || vars[key] === null) continue; // presence is the `vars` contract's job
    if (!matchesType(vars[key], type)) throw new EmailInputError(`email template ${name} needs "${key}" to be a ${type}`);
  }
  const out = tpl.render(vars, theme);
  const subject = oneLine(out.subject);
  if (!subject || !out.text) throw new Error(`email template ${name} gave no subject or text`);
  return { subject, text: String(out.text), html: out.html ? String(out.html) : undefined, class: tpl.class };
}
