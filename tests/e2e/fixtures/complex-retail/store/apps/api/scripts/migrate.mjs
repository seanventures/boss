// Applies db/migrations/*.sql in name order, once each.
import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { db, closeDb } from "../src/db.mjs";

const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../db/migrations");

export async function migrate() {
  const pool = db();
  await pool.query("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())");
  const done = new Set((await pool.query("SELECT name FROM schema_migrations")).rows.map((r) => r.name));
  const applied = [];
  for (const name of (await readdir(dir)).filter((f) => f.endsWith(".sql")).sort()) {
    if (done.has(name)) continue;
    const sql = await readFile(path.join(dir, name), "utf8");
    const client = await pool.connect();
    try {
      await client.query("BEGIN");
      await client.query(sql);
      await client.query("INSERT INTO schema_migrations (name) VALUES ($1)", [name]);
      await client.query("COMMIT");
      applied.push(name);
    } catch (err) {
      await client.query("ROLLBACK");
      throw err;
    } finally {
      client.release();
    }
  }
  return applied;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  migrate().then((applied) => {
    console.log(`[migrate] applied ${applied.length}: ${applied.join(", ") || "nothing new"}`);
    return closeDb();
  }).catch((err) => { console.error("[migrate]", err.message); process.exit(1); });
}
