import pg from "pg";

// One pool per process. An idle client that loses its connection (the database restarted or
// was dropped) emits 'error' on the pool: without a handler that kills the process.
let pool;
export function db() {
  if (!pool) {
    if (!process.env.DATABASE_URL) throw new Error("DATABASE_URL is not set");
    pool = new pg.Pool({ connectionString: process.env.DATABASE_URL, max: 4 });
    pool.on("error", (err) => console.error("[api] idle database client error:", err.message));
  }
  return pool;
}

export async function closeDb() {
  if (pool) {
    const p = pool;
    pool = undefined;
    await p.end();
  }
}
