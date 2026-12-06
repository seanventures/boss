// The shopping list's rules: pure functions over an array of items, so they are unit tested
// without a browser. src/app.js draws the list and calls these.
//
// An item is { id, name, qty, bought }. Functions never change the array they are given; they
// answer a new one.

/** A name as it is stored: trimmed, with inner runs of whitespace made one space. */
export function normalizeName(name) {
  return String(name ?? "").trim().replace(/\s+/g, " ");
}

/** Add `qty` of `name`. An item already on the list (whatever its capitals or spaces) gets the
 * quantity added to it, keeps the name it was first written with, and is to buy again. */
export function addItem(items, name, qty = 1, id = Date.now()) {
  const clean = normalizeName(name);
  if (!clean) throw new Error("name_required");
  const n = Number(qty);
  if (!Number.isInteger(n) || n < 1) throw new Error("invalid_qty");
  const key = clean.toLowerCase();
  const existing = items.find((it) => it.name.toLowerCase() === key);
  if (existing) {
    return items.map((it) => (it === existing ? { ...it, qty: it.qty + n, bought: false } : it));
  }
  return [...items, { id, name: clean, qty: n, bought: false }];
}

/** Tick an item as bought, or untick it. */
export function toggleBought(items, id) {
  return items.map((it) => (it.id === id ? { ...it, bought: !it.bought } : it));
}

export function removeItem(items, id) {
  return items.filter((it) => it.id !== id);
}

/** How many items are still to buy. */
export function remaining(items) {
  return items.filter((it) => !it.bought).length;
}
