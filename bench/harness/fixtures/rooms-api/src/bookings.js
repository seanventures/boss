// The rooms, their bookings (in memory) and the clash rule.
//
// Times are local wall-clock "YYYY-MM-DDTHH:MM" strings; in that form they sort as text, so they
// are compared as strings.

export const ROOMS = [
  { id: "orion", name: "Orion", seats: 8 },
  { id: "lyra", name: "Lyra", seats: 4 },
  { id: "vega", name: "Vega", seats: 12 },
];

const TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/;

export class BookingError extends Error {
  constructor(status, code, extra = {}) {
    super(code);
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

export function isTime(value) {
  return typeof value === "string" && TIME.test(value) && !Number.isNaN(Date.parse(value));
}

export function findRoom(id) {
  return ROOMS.find((r) => r.id === id) || null;
}

/** Whether booking `b` clashes with booking `a` of the same room. Back to back is fine: one that
 * ends at 10:00 and one that starts at 10:00 do not clash. */
export function overlaps(a, b) {
  return b.start >= a.start && b.start < a.end;
}

let seq = 0;
let bookings = [];

export function resetBookings() {
  seq = 0;
  bookings = [];
}

function byStart(x, y) {
  return x.start < y.start ? -1 : x.start > y.start ? 1 : x.seq - y.seq;
}

const view = ({ seq: _seq, ...b }) => ({ ...b });

export function listBookings({ room } = {}) {
  return bookings.filter((b) => !room || b.room === room).sort(byStart).map(view);
}

export function findBooking(id) {
  const b = bookings.find((x) => x.id === id);
  return b ? view(b) : null;
}

export function createBooking(input) {
  const body = input && typeof input === "object" ? input : {};
  if (!findRoom(body.room)) throw new BookingError(400, "unknown_room");
  const title = typeof body.title === "string" ? body.title.trim() : "";
  if (!title) throw new BookingError(400, "title_required");
  if (!isTime(body.start) || !isTime(body.end)) throw new BookingError(400, "invalid_time");
  if (body.end <= body.start) throw new BookingError(400, "invalid_range");
  seq += 1;
  const booking = { id: `bk_${seq}`, room: body.room, title, start: body.start, end: body.end, seq };
  const clash = bookings.find((b) => b.room === booking.room && overlaps(b, booking));
  if (clash) throw new BookingError(409, "room_taken", { clash: clash.id });
  bookings.push(booking);
  return view(booking);
}

export function cancelBooking(id) {
  const before = bookings.length;
  bookings = bookings.filter((b) => b.id !== id);
  return bookings.length !== before;
}
