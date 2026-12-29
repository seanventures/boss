// Where the storefront reaches the API: LUMEN_API_URL, else the API's default local port.
export function apiBase(env = process.env) {
  const raw = String(env.LUMEN_API_URL || "http://127.0.0.1:4100").trim();
  return raw.replace(/\/+$/, "");
}
