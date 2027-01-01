// The portal's email templates, in the shape of the G13 email set
// (templates/apps/transactional-email/stacks/node/email/templates.mjs): each has a `class`, a
// `vars` contract, `varTypes` and `render(vars, theme)` returning {subject, text, html}. A pack
// passes them to G13's createEmail({ templates: portalTemplates(provider), theme }) and hands the
// resulting `email` to the portal as its mailer, so portal mail goes out through the same
// transport, outbox, retries and mail catcher as every other message the app sends.
//
// One template per status of the provider (`portal_<kind>_<status>`), plus sign-in, a document
// request and a new message. Emails carry the status in customer words and a link, never case
// detail: no amounts, no messages, no documents, nothing a forwarded or shared inbox should hold.

export function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function oneLine(value) {
  return String(value ?? "").replace(/[\r\n\t]+/g, " ").trim().slice(0, 200);
}

const HEX = /^#[0-9a-fA-F]{3,8}$/;

function layout(theme, appName, bodyHtml) {
  const logo = /^https:\/\/[^\s"'<>]+$/i.test(String(theme?.logoUrl || "")) ? theme.logoUrl : "";
  const logoHtml = logo
    ? `<p><img src="${escapeHtml(logo)}" alt="${escapeHtml(appName)}" style="max-height:32px"></p>` : "";
  return `<!doctype html><html lang="en"><head><meta charset="utf-8">` +
    `<meta name="viewport" content="width=device-width,initial-scale=1"><title>${escapeHtml(appName)}</title></head>` +
    `<body style="margin:0;padding:0;font-family:system-ui,sans-serif;line-height:1.5;color:#1f2328">` +
    `<div style="max-width:600px;margin:0 auto;padding:24px">${logoHtml}${bodyHtml}` +
    `<p style="color:#57606a;font-size:12px">${escapeHtml(appName)}</p></div></body></html>`;
}

function button(theme, url, label) {
  const color = HEX.test(String(theme?.primaryColor || "")) ? theme.primaryColor : "#1e4f8c";
  return `<p><a href="${escapeHtml(url)}" style="display:inline-block;padding:12px 20px;border-radius:6px;` +
    `background:${escapeHtml(color)};color:#ffffff;text-decoration:none;font-weight:600">${escapeHtml(label)}</a></p>`;
}

function link(url) {
  return `<p style="font-size:13px;color:#57606a">Or paste this link into your browser:<br>` +
    `<a href="${escapeHtml(url)}" style="word-break:break-all">${escapeHtml(url)}</a></p>`;
}

const SIGN_IN = {
  class: "transactional",
  vars: ["url", "code", "minutes", "appName"],
  varTypes: { url: "string", code: "string", minutes: "number", appName: "string" },
  render: ({ appName, url, code, minutes }, theme) => ({
    subject: `Your ${oneLine(appName)} sign-in link`,
    text: `Open this link to see your case status. It works once, within ${minutes} minutes:\n${url}\n\n` +
      `Or enter this code on the sign-in page: ${code}\n\n` +
      "If you did not ask to sign in, ignore this email. Nobody can sign in without this link or code.",
    html: layout(theme, appName,
      `<p>Open this link to see your case status. It works once, within ${escapeHtml(minutes)} minutes.</p>` +
      button(theme, url, "Sign in") + link(url) +
      `<p>Or enter this code on the sign-in page:</p>` +
      `<p style="font-size:24px;letter-spacing:4px;font-weight:700">${escapeHtml(code)}</p>` +
      "<p>If you did not ask to sign in, ignore this email. Nobody can sign in without this link or code.</p>"),
  }),
};

function statusTemplate(provider, status) {
  const noun = provider.labels.item;
  return {
    class: "transactional",
    vars: ["url", "ref", "appName"],
    varTypes: { url: "string", ref: "string", appName: "string" },
    render: ({ appName, url, ref }, theme) => ({
      subject: `Your ${noun} ${oneLine(ref)}: ${status.label}`,
      text: `${status.customer_text}\n\nSign in to see the details of your ${noun} ${ref}:\n${url}`,
      html: layout(theme, appName,
        `<p><b>${escapeHtml(status.label)}</b></p><p>${escapeHtml(status.customer_text)}</p>` +
        `<p>Sign in to see the details of your ${escapeHtml(noun)} ${escapeHtml(ref)}.</p>` +
        button(theme, url, `View your ${noun}`)),
    }),
  };
}

function eventTemplate(subjectOf, lineOf, action) {
  return {
    class: "transactional",
    vars: ["url", "ref", "item", "appName"],
    varTypes: { url: "string", ref: "string", item: "string", appName: "string" },
    render: ({ appName, url, ref, item }, theme) => ({
      subject: subjectOf(item, oneLine(ref)),
      text: `${lineOf(item, ref)}\n\n${url}`,
      html: layout(theme, appName, `<p>${escapeHtml(lineOf(item, ref))}</p>` + button(theme, url, action)),
    }),
  };
}

export const EVENT_TEMPLATES = {
  portal_sign_in: SIGN_IN,
  portal_document_requested: eventTemplate(
    (item, ref) => `We need a document for your ${item} ${ref}`,
    (item, ref) => `We need a document from you to continue your ${item} ${ref}. Sign in to upload it.`,
    "Upload the document"),
  portal_message_received: eventTemplate(
    (item, ref) => `New message about your ${item} ${ref}`,
    (item, ref) => `You have a new message about your ${item} ${ref}. Sign in to read it.`,
    "Read the message"),
};

export function statusTemplateName(provider, statusKey) {
  return `portal_${provider.kind}_${statusKey}`;
}

/** Every template the portal sends for these providers: pass to G13's createEmail({ templates }). */
export function portalTemplates(...providers) {
  const out = { ...EVENT_TEMPLATES };
  for (const p of providers) {
    for (const s of p.statuses) out[statusTemplateName(p, s.key)] = statusTemplate(p, s);
  }
  return out;
}
