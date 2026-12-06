import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { createBooking, overlaps, resetBookings } from "../src/bookings.js";

beforeEach(() => resetBookings());

const at = (room, start, end) => ({ room, title: "Meeting", start: `2026-03-03T${start}`, end: `2026-03-03T${end}` });
const clashes = (input) => {
  try {
    createBooking(input);
    return null;
  } catch (exc) {
    if (exc.status !== 409) throw exc;
    return exc.extra.clash;
  }
};

test("every kind of overlap is a clash", () => {
  const a = createBooking(at("orion", "09:00", "10:00"));
  assert.equal(clashes(at("orion", "08:30", "10:30")), a.id, "encloses it");
  assert.equal(clashes(at("orion", "08:30", "09:30")), a.id, "ends inside it");
  assert.equal(clashes(at("orion", "09:15", "09:45")), a.id, "inside it");
  assert.equal(clashes(at("orion", "09:30", "11:00")), a.id, "starts inside it");
  assert.equal(clashes(at("orion", "09:00", "10:00")), a.id, "the same time");
});

test("back to back is fine", () => {
  createBooking(at("orion", "09:00", "10:00"));
  assert.equal(clashes(at("orion", "10:00", "11:00")), null);
  assert.equal(clashes(at("orion", "08:00", "09:00")), null);
});

test("other rooms are free at the same time", () => {
  createBooking(at("orion", "09:00", "10:00"));
  assert.equal(clashes(at("lyra", "08:30", "10:30")), null);
});

test("overlaps is symmetric", () => {
  const a = { start: "2026-03-03T09:00", end: "2026-03-03T10:00" };
  const b = { start: "2026-03-03T08:00", end: "2026-03-03T11:00" };
  assert.equal(overlaps(a, b), true);
  assert.equal(overlaps(b, a), true);
});
