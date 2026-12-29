// Loads db/seed/products.json; idempotent (ON CONFLICT on the SKU).
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { db, closeDb } from "../src/db.mjs";

const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../db/seed/products.json");

export async function seed() {
  const products = JSON.parse(await readFile(file, "utf8"));
  for (const p of products) {
    await db().query(
      "INSERT INTO products (sku, name, price_cents, stock) VALUES ($1, $2, $3, $4) "
      + "ON CONFLICT (sku) DO UPDATE SET name = EXCLUDED.name, price_cents = EXCLUDED.price_cents, stock = EXCLUDED.stock",
      [p.sku, p.name, p.price_cents, p.stock]);
  }
  return products.length;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  seed().then((n) => { console.log(`[seed] ${n} products`); return closeDb(); })
    .catch((err) => { console.error("[seed]", err.message); process.exit(1); });
}
