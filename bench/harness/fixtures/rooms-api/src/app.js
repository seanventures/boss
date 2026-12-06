// The HTTP routes. JSON in, JSON out; errors are {"error": "<code>"}.
import {
  BookingError, ROOMS, cancelBooking, createBooking, findBooking, findRoom, listBookings,
} from "./bookings.js";

function send(res, status, body) {
  if (body === undefined) {
    res.writeHead(status).end();
    return;
  }
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

async function readJson(req) {
  let raw = "";
  for await (const chunk of req) raw += chunk;
  if (!raw) return {};
  return JSON.parse(raw);
}

export async function handle(req, res) {
  const url = new URL(req.url, "http://localhost");
  const parts = url.pathname.split("/").filter(Boolean);
  try {
    if (req.method === "GET" && url.pathname === "/health") return send(res, 200, { ok: true });
    if (req.method === "GET" && url.pathname === "/rooms") return send(res, 200, { rooms: ROOMS });
    if (parts[0] === "bookings" && parts.length === 1) {
      if (req.method === "GET") {
        const room = url.searchParams.get("room");
        if (room && !findRoom(room)) return send(res, 400, { error: "unknown_room" });
        return send(res, 200, { bookings: listBookings({ room }) });
      }
      if (req.method === "POST") {
        let body;
        try {
          body = await readJson(req);
        } catch {
          return send(res, 400, { error: "invalid_json" });
        }
        return send(res, 201, createBooking(body));
      }
    }
    if (parts[0] === "bookings" && parts.length === 2) {
      if (req.method === "GET") {
        const b = findBooking(parts[1]);
        return b ? send(res, 200, b) : send(res, 404, { error: "not_found" });
      }
      if (req.method === "DELETE") {
        return cancelBooking(parts[1]) ? send(res, 204) : send(res, 404, { error: "not_found" });
      }
    }
    return send(res, 404, { error: "not_found" });
  } catch (exc) {
    if (exc instanceof BookingError) return send(res, exc.status, { error: exc.code, ...exc.extra });
    return send(res, 500, { error: "internal" });
  }
}
