# Rooms API

Books the office's meeting rooms. The front desk's screen and the calendar add-in both call it,
so its HTTP contract (`contract/openapi.json`) is what they rely on: change the contract and the
code together.

- `src/bookings.js`: the rooms, the bookings (kept in memory) and the clash rule.
- `src/app.js`: the HTTP routes.
- `src/server.js`: starts the service on `$PORT` (default 3000) and `$HOST` (default 0.0.0.0).
- `contract/openapi.json`: the contract. `test/contract.test.js` checks live answers against it.

Plain Node ESM (Node 20 or newer), no dependencies. `npm test` runs the tests under `node --test`.

Times are local office wall-clock times written `YYYY-MM-DDTHH:MM` (no time zone); written that
way they sort as text.

## Routes

| Method | Path | Body | Answer |
|---|---|---|---|
| GET | `/health` | | `{"ok": true}` |
| GET | `/rooms` | | `{"rooms": [...]}` |
| GET | `/bookings?room=<id>` | | `{"bookings": [...]}` by start time; 400 `unknown_room` |
| POST | `/bookings` | `{"room", "title", "start", "end"}` | 201 and the booking; 400 `unknown_room`, `title_required`, `invalid_time` or `invalid_range`; 409 `room_taken` with the `clash` booking's id |
| GET | `/bookings/:id` | | the booking, or 404 `not_found` |
| DELETE | `/bookings/:id` | | 204, or 404 `not_found` |
