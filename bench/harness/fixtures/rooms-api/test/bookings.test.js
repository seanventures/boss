import { beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { cancelBooking, createBooking, listBookings, resetBookings } from "../src/bookings.js";

beforeEach(() => resetBookings());

const orion = (start, end, title = "Standup") => ({ room: "orion", title, start, end });

test("a booking is created and listed by start time", () => {
  createBooking(orion("2026-03-02T11:00", "2026-03-02T12:00", "Review"));
  const first = createBooking(orion("2026-03-02T09:00", "2026-03-02T09:15"));
  assert.equal(first.id, "bk_2");
  assert.deepEqual(listBookings({ room: "orion" }).map((b) => b.title), ["Standup", "Review"]);
});

test("a bad booking is refused with a reason", () => {
  const cases = [
    [{ ...orion("2026-03-02T09:00", "2026-03-02T10:00"), room: "mars" }, "unknown_room"],
    [{ ...orion("2026-03-02T09:00", "2026-03-02T10:00"), title: "  " }, "title_required"],
    [orion("2026-03-02 09:00", "2026-03-02T10:00"), "invalid_time"],
    [orion("2026-03-02T10:00", "2026-03-02T10:00"), "invalid_range"],
  ];
  for (const [input, code] of cases) {
    assert.throws(() => createBooking(input), (exc) => exc.code === code, code);
  }
});

test("a booking that starts inside another one is a clash", () => {
  const a = createBooking(orion("2026-03-02T09:00", "2026-03-02T10:00"));
  assert.throws(() => createBooking(orion("2026-03-02T09:30", "2026-03-02T10:30")),
    (exc) => exc.status === 409 && exc.extra.clash === a.id);
});

test("a cancelled booking is gone", () => {
  const a = createBooking(orion("2026-03-02T09:00", "2026-03-02T10:00"));
  assert.equal(cancelBooking(a.id), true);
  assert.equal(cancelBooking(a.id), false);
  assert.deepEqual(listBookings(), []);
});
