// Against the build's own PostgreSQL (DATABASE_URL, given by BOSS's build services). The handler
// is called directly: no socket, so nothing here depends on which loopback ports the sandbox
// allows.
import { test, after } from "node:test";
import assert from "node:assert/strict";
import { migrate } from "../scripts/migrate.mjs";
import { seed } from "../scripts/seed.mjs";
import { handle } from "../src/app.mjs";
import { closeDb } from "../src/db.mjs";

function call(path) {
  return new Promise((resolve) => {
    const res = {
      status: 0, headers: {}, body: "",
      writeHead(status, headers) { this.status = status; this.headers = headers; },
      end(data) { this.body = data; resolve(this); },
    };
    handle({ method: "GET", url: path }, res);
  });
}

after(() => closeDb());

test("migrations apply once and the seed loads the catalogue", async () => {
  await migrate();
  assert.deepEqual(await migrate(), [], "a second migrate applies nothing");
  assert.ok((await seed()) >= 3);
});

test("GET /api/products lists the seeded catalogue with shopper prices", async () => {
  const res = await call("/api/products");
  assert.equal(res.status, 200);
  const { products } = JSON.parse(res.body);
  const lamp = products.find((p) => p.sku === "LMN-001");
  assert.equal(lamp.name, "Lumen Desk Lamp");
  assert.equal(lamp.price, "$49.99");
});

test("GET /readyz says the database is up; an unknown path is a 404", async () => {
  assert.equal((await call("/readyz")).status, 200);
  assert.equal((await call("/nope")).status, 404);
});
