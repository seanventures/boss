// Runs the store contract on the Postgres store, with every query answered over stdio by the
// process that spawned this one (engine/tests/packs/test_customer_portal_pg_store.py, which
// holds the database connection). So the real SQL of createPgStore runs on a real Postgres in
// CI without the node `pg` package.
//
// Protocol, one JSON object per line.
//   this -> parent: {"reset": true} | {"sql": "...", "params": [...]} | {"case": name, "ok": bool, "error"?}
//                   | {"done": true}
//   parent -> this: {"rows": [...]} | {"error": "..."}  (one answer per reset/sql line)
import readline from "node:readline";

import { createPgStore } from "../server/store.mjs";
import { STORE_CASES } from "./store-contract.mjs";

const rl = readline.createInterface({ input: process.stdin });
const waiting = [];
rl.on("line", (line) => {
  const next = waiting.shift();
  if (next) next(JSON.parse(line));
});

function ask(message) {
  return new Promise((resolve, reject) => {
    waiting.push((answer) => (answer.error ? reject(new Error(answer.error)) : resolve(answer)));
    process.stdout.write(JSON.stringify(message) + "\n");
  });
}

const store = createPgStore({ query: (sql, params) => ask({ sql, params }) });
let failed = 0;
for (const [name, run] of STORE_CASES) {
  await ask({ reset: true });
  try {
    await run(store);
    process.stdout.write(JSON.stringify({ case: name, ok: true }) + "\n");
  } catch (err) {
    failed += 1;
    process.stdout.write(JSON.stringify({ case: name, ok: false, error: String(err && err.message) }) + "\n");
  }
}
process.stdout.write(JSON.stringify({ done: true }) + "\n");
rl.close();
process.exitCode = failed ? 1 : 0;
