import { after, before, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { createBooking, freeWindows, resetBookings } from "../src/bookings.js";
import { problems, responseSchema, startService } from "./_contract.js";

const D = "2026-03-04";
const b = (start, end, date = D) => ({ start: `${date}T${start}`, end: `${date}T${end}` });
const w = (start, end) => ({ start: `${D}T${start}`, end: `${D}T${end}` });

test("an empty day is free from opening to closing", () => {
  assert.deepEqual(freeWindows([], D), [w("08:00", "18:00")]);
});

test("bookings in any order leave the gaps between them", () => {
  assert.deepEqual(freeWindows([b("13:00", "14:00"), b("09:00", "10:30")], D),
    [w("08:00", "09:00"), w("10:30", "13:00"), w("14:00", "18:00")]);
});

test("back to back bookings leave no window between them", () => {
  assert.deepEqual(freeWindows([b("08:00", "09:00"), b("09:00", "10:00")], D), [w("10:00", "18:00")]);
});

test("bookings outside the opening hours or the day are cut to them", () => {
  assert.deepEqual(freeWindows([b("07:00", "09:00"), b("17:30", "19:00")], D),
    [w("09:00", "17:30")]);
  assert.deepEqual(freeWindows([{ start: "2026-03-03T22:00", end: `${D}T08:30` }], D),
    [w("08:30", "18:00")]);
  assert.deepEqual(freeWindows([b("09:00", "10:00", "2026-03-05")], D), [w("08:00", "18:00")]);
});

let svc;
before(async () => { svc = await startService(); });
after(async () => svc.close());
beforeEach(() => resetBookings());

test("GET /rooms/{id}/free answers as the contract says", async () => {
  createBooking({ room: "vega", title: "All hands", ...b("10:00", "11:00") });
  const res = await svc.call("GET", `/rooms/vega/free?date=${D}`);
  assert.equal(res.status, 200);
  assert.deepEqual(problems(res.body, responseSchema("GET", "/rooms/{id}/free", 200)), []);
  assert.deepEqual(res.body, { room: "vega", date: D, free: [w("08:00", "10:00"), w("11:00", "18:00")] });
  assert.deepEqual(await svc.call("GET", "/rooms/mars/free?date=2026-03-04"),
    { status: 404, body: { error: "unknown_room" } });
  assert.deepEqual(await svc.call("GET", "/rooms/vega/free?date=tomorrow"),
    { status: 400, body: { error: "invalid_date" } });
});
