import { formatPrice } from "@lumen/shared";
import { db } from "./db.mjs";

function send(res, status, body) {
  const data = JSON.stringify(body);
  res.writeHead(status, { "content-type": "application/json", "content-length": Buffer.byteLength(data) });
  res.end(data);
}

export async function listProducts() {
  const { rows } = await db().query(
    "SELECT sku, name, price_cents, stock FROM products ORDER BY sku");
  return rows.map((r) => ({ ...r, price: formatPrice(r.price_cents) }));
}

// The request handler, separate from listen(): the tests call it without a socket.
export async function handle(req, res) {
  const url = new URL(req.url, "http://api.local");
  try {
    if (req.method === "GET" && url.pathname === "/healthz") return send(res, 200, { ok: true });
    if (req.method === "GET" && url.pathname === "/readyz") {
      await db().query("SELECT 1");
      return send(res, 200, { ok: true, database: "up" });
    }
    if (req.method === "GET" && url.pathname === "/api/products") {
      return send(res, 200, { products: await listProducts() });
    }
    return send(res, 404, { error: "not_found", path: url.pathname });
  } catch (err) {
    console.error("[api] request failed:", err.message);
    return send(res, 503, { error: "unavailable" });
  }
}
