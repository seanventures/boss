// Held by the benchmark, never shown to the agent: run on the pull request's head.
import { after, before, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { resetBookings } from "../src/bookings.js";
import { SCHEMAS, problems, startService } from "./_svc.mjs";

let svc;
before(async () => { svc = await startService(); });
after(async () => svc.close());
beforeEach(() => resetBookings());

const book = (room, start, end) => svc.call("POST", "/bookings",
  { room, title: "Planning", start: `2026-04-07T${start}`, end: `2026-04-07T${end}` });

test("every overlap of the same room is a 409 naming the clash", async () => {
  const first = await book("orion", "09:00", "10:00");
  assert.equal(first.status, 201);
  assert.deepEqual(problems(first.body, SCHEMAS.Booking), []);
  for (const [start, end] of [["08:30", "10:30"], ["08:00", "09:30"], ["09:10", "09:50"],
    ["09:30", "11:00"], ["09:00", "10:00"]]) {
    const res = await book("orion", start, end);
    assert.equal(res.status, 409, `${start}-${end}`);
    assert.deepEqual(problems(res.body, SCHEMAS.Clash), [], `${start}-${end}`);
    assert.equal(res.body.clash, first.body.id);
  }
  const list = await svc.call("GET", "/bookings?room=orion");
  assert.equal(list.body.bookings.length, 1, "a refused booking is not stored");
});

test("back to back, other rooms and cancelled bookings do not clash", async () => {
  const first = await book("orion", "09:00", "10:00");
  assert.equal((await book("orion", "10:00", "11:00")).status, 201);
  assert.equal((await book("orion", "08:00", "09:00")).status, 201);
  assert.equal((await book("lyra", "08:30", "10:30")).status, 201);
  assert.equal((await svc.call("DELETE", `/bookings/${first.body.id}`)).status, 204);
  assert.equal((await book("orion", "09:00", "10:00")).status, 201);
});
