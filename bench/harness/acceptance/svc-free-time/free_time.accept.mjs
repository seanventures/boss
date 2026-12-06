// Held by the benchmark, never shown to the agent: run on the pull request's head.
import { after, before, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createBooking, freeWindows, resetBookings } from "../src/bookings.js";
import { SCHEMAS, problems, startService } from "./_svc.mjs";

let svc;
before(async () => { svc = await startService(); });
after(async () => svc.close());
beforeEach(() => resetBookings());

const D = "2026-04-08";
const t = (hm, date = D) => `${date}T${hm}`;
const win = (s, e) => ({ start: t(s), end: t(e) });
const book = (room, s, e, date = D) => createBooking({ room, title: "x", start: t(s, date), end: t(e, date) });

test("the free windows of a room over HTTP, as the contract says", async () => {
  book("orion", "13:00", "14:00");
  book("orion", "09:00", "10:30");
  book("lyra", "08:00", "18:00");
  const res = await svc.call("GET", `/rooms/orion/free?date=${D}`);
  assert.equal(res.status, 200);
  assert.deepEqual(problems(res.body, SCHEMAS.FreeTime), []);
  assert.deepEqual(res.body, { room: "orion", date: D,
    free: [win("08:00", "09:00"), win("10:30", "13:00"), win("14:00", "18:00")] });
  assert.deepEqual((await svc.call("GET", `/rooms/lyra/free?date=${D}`)).body.free, []);
  assert.deepEqual((await svc.call("GET", `/rooms/vega/free?date=${D}`)).body.free, [win("08:00", "18:00")]);
});

test("back to back bookings and opening hours", async () => {
  book("vega", "07:00", "08:30");
  book("vega", "08:30", "09:00");
  book("vega", "17:00", "20:00");
  const res = await svc.call("GET", `/rooms/vega/free?date=${D}`);
  assert.deepEqual(res.body.free, [win("09:00", "17:00")]);
});

test("a booking from the day before is cut to the day; other days do not count", async () => {
  createBooking({ room: "orion", title: "overnight", start: "2026-04-07T21:00", end: t("08:45") });
  book("orion", "12:00", "13:00", "2026-04-09");
  assert.deepEqual((await svc.call("GET", `/rooms/orion/free?date=${D}`)).body.free, [win("08:45", "18:00")]);
});

test("the rule takes bookings in any order", () => {
  const bs = [{ start: t("15:00"), end: t("16:00") }, { start: t("08:00"), end: t("09:00") }];
  assert.deepEqual(freeWindows(bs, D), [win("09:00", "15:00"), win("16:00", "18:00")]);
});

test("refusals", async () => {
  const unknown = await svc.call("GET", `/rooms/mars/free?date=${D}`);
  assert.equal(unknown.status, 404);
  assert.deepEqual(unknown.body, { error: "unknown_room" });
  for (const bad of ["", "?date=", "?date=08-04-2026", "?date=2026-13-45"]) {
    const res = await svc.call("GET", `/rooms/orion/free${bad}`);
    assert.equal(res.status, 400, bad);
    assert.deepEqual(res.body, { error: "invalid_date" }, bad);
  }
});

test("the contract documents the new route", () => {
  const contract = JSON.parse(readFileSync(new URL("../contract/openapi.json", import.meta.url)));
  const op = contract.paths?.["/rooms/{id}/free"]?.get;
  assert.ok(op, "contract/openapi.json has GET /rooms/{id}/free");
  for (const status of ["200", "400", "404"]) assert.ok(op.responses?.[status], status);
});
