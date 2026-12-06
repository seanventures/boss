# Pantry

The household shopping list. Add what you need, tick it off in the shop, and see how much is
left to buy. Everything lives in the browser (localStorage); there is no account and no backend.

- `index.html`, `styles.css`: the page.
- `src/list.js`: the list's rules (add, merge, tick, remove, count) as pure functions, unit tested.
- `src/app.js`: draws the list in the page and calls `src/list.js`.
- `server.js`: serves the page on `$PORT` (default 3000) for local use and previews.

Plain browser ES modules, no build step and no dependencies (Node 20 or newer only to serve it
and to run the tests). `npm start` serves it; `npm test` runs the unit tests under `node --test`.

## How the page is built

- The add form is `#add`, with `#name` (the item) and `#qty` (how many, default 1).
- Problems with the form are said in `#error` (`role="alert"`).
- The list is `#list`; each row is an `li` with a checkbox ("Bought <name>"), the name, the
  quantity and a remove button ("Remove <name>").
- `#remaining` says how many items are still to buy, e.g. "3 left".
