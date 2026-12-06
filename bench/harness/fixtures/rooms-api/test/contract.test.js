import { after, before, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { resetBookings } from "../src/bookings.js";
import { problems, responseSchema, startService } from "./_contract.js";

let svc;
before(async () => { svc = await startService(); });
after(async () => svc.close());
beforeEach(() => resetBookings());

async function conforms(method, url, path, body) {
  const res = await svc.call(method, url, body);
  const schema = responseSchema(method, path, res.status);
  if (schema) assert.deepEqual(problems(res.body, schema), [], `${method} ${url} ${res.status}`);
  return res;
}

test("health and rooms answer as the contract says", async () => {
  assert.equal((await conforms("GET", "/health", "/health")).status, 200);
  const rooms = await conforms("GET", "/rooms", "/rooms");
  assert.deepEqual(rooms.body.rooms.map((r) => r.id), ["orion", "lyra", "vega"]);
});

test("a booking's life over HTTP", async () => {
  const made = await conforms("POST", "/bookings", "/bookings",
    { room: "lyra", title: "1:1", start: "2026-03-02T14:00", end: "2026-03-02T14:30" });
  assert.equal(made.status, 201);
  const got = await conforms("GET", `/bookings/${made.body.id}`, "/bookings/{id}");
  assert.deepEqual(got.body, made.body);
  const list = await conforms("GET", "/bookings?room=lyra", "/bookings");
  assert.equal(list.body.bookings.length, 1);
  assert.equal((await svc.call("DELETE", `/bookings/${made.body.id}`)).status, 204);
  assert.equal((await conforms("GET", `/bookings/${made.body.id}`, "/bookings/{id}")).status, 404);
});

test("refusals answer as the contract says", async () => {
  const bad = await conforms("POST", "/bookings", "/bookings", { room: "mars" });
  assert.deepEqual(bad, { status: 400, body: { error: "unknown_room" } });
  assert.equal((await conforms("GET", "/bookings?room=mars", "/bookings")).status, 400);
});
