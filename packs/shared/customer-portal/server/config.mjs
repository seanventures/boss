// The portal's configuration, read from the pack's effective config (the pack defaults with the
// customer's overlay on top, as GET /v1/solution-packs/{id}/status returns it). Only the
// portal_* keys of overlay-fragment.json are read; each is clamped to a safe range, so an
// overlay can tune the portal but never switch a protection off.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// A path, not a URL object: under a DOM test environment `URL` is the DOM's, which fs refuses.
export const OVERLAY_FRAGMENT = JSON.parse(
  readFileSync(join(dirname(fileURLToPath(import.meta.url)), "..", "overlay-fragment.json"), "utf8"));

const RANGES = {
  portal_link_ttl_minutes: [1, 60],
  portal_code_max_attempts: [1, 10],
  portal_session_idle_minutes: [5, 240],
  portal_session_max_hours: [1, 72],
  portal_sign_in_per_contact_per_15min: [1, 20],
  portal_sign_in_per_ip_per_15min: [5, 500],
  portal_email_per_item_per_hour: [1, 20],
  portal_upload_max_mb: [1, 25],
};

function defaults() {
  const out = {};
  for (const [section, spec] of Object.entries(OVERLAY_FRAGMENT)) {
    if (section === "//") continue;
    for (const [key, def] of Object.entries(spec.keys)) out[key] = def.default;
  }
  return out;
}

const HEX = /^#[0-9a-fA-F]{6}$/;

function luminance(hex) {
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
}

/** WCAG contrast ratio of a #rrggbb colour against white. */
export function contrastOnWhite(hex) {
  return 1.05 / (luminance(hex) + 0.05);
}

/** A primary colour that is a #rrggbb hex with AA (4.5:1) contrast for white button text. */
export function safePrimaryColor(value, fallback = "#1e4f8c") {
  const v = String(value || "");
  return HEX.test(v) && contrastOnWhite(v) >= 4.5 ? v : fallback;
}

export function safeLogoUrl(value) {
  const v = String(value || "");
  return /^https:\/\/[^\s"'<>]+$/i.test(v) ? v : "";
}

function safeEmail(value) {
  const v = String(value || "").trim();
  return v.length <= 254 && /^[^\s@<>"]{1,64}@[^\s@<>".]{1,63}(\.[^\s@<>".]{1,63}){1,8}$/.test(v) ? v : "";
}

export function portalConfig(effectiveConfig = {}) {
  const flat = defaults();
  for (const section of Object.values(effectiveConfig || {})) {
    if (!section || typeof section !== "object") continue;
    for (const [key, value] of Object.entries(section)) {
      if (key in flat && typeof value === typeof flat[key]) flat[key] = value;
    }
  }
  for (const [key, [lo, hi]] of Object.entries(RANGES)) {
    const n = Math.round(Number(flat[key]));
    flat[key] = Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : defaults()[key];
  }
  return {
    branding: {
      orgName: String(flat.portal_org_name || "Customer services").slice(0, 80),
      logoUrl: safeLogoUrl(flat.portal_logo_url),
      primaryColor: safePrimaryColor(flat.portal_primary_color),
      supportEmail: safeEmail(flat.portal_support_email),
    },
    linkTtlMs: flat.portal_link_ttl_minutes * 60_000,
    codeMaxAttempts: flat.portal_code_max_attempts,
    sessionIdleMs: flat.portal_session_idle_minutes * 60_000,
    sessionMaxMs: flat.portal_session_max_hours * 3_600_000,
    signInPerContact: flat.portal_sign_in_per_contact_per_15min,
    signInPerIp: flat.portal_sign_in_per_ip_per_15min,
    emailPerItemPerHour: flat.portal_email_per_item_per_hour,
    uploadMaxBytes: flat.portal_upload_max_mb * 1024 * 1024,
    emailNotifications: Boolean(flat.portal_email_notifications),
  };
}

/** The G13 email theme (templates/apps/transactional-email) for this branding. */
export function emailTheme(branding) {
  return { primaryColor: branding.primaryColor, logoUrl: branding.logoUrl };
}
