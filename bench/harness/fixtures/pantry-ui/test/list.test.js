import { test } from "node:test";
import assert from "node:assert/strict";
import { addItem, normalizeName, remaining, removeItem, toggleBought } from "../src/list.js";

test("a name is stored trimmed with single spaces", () => {
  assert.equal(normalizeName("  oat   milk "), "oat milk");
  assert.equal(normalizeName(undefined), "");
});

test("an item is added with its quantity, to buy", () => {
  const items = addItem([], "Bread", 2, 1);
  assert.deepEqual(items, [{ id: 1, name: "Bread", qty: 2, bought: false }]);
});

test("a blank name or a bad quantity is refused", () => {
  assert.throws(() => addItem([], "   "), /name_required/);
  assert.throws(() => addItem([], "Eggs", 0), /invalid_qty/);
  assert.throws(() => addItem([], "Eggs", 1.5), /invalid_qty/);
});

test("ticking and removing", () => {
  let items = addItem(addItem([], "Bread", 1, 1), "Eggs", 6, 2);
  items = toggleBought(items, 1);
  assert.equal(items[0].bought, true);
  assert.equal(remaining(items), 1);
  items = removeItem(items, 2);
  assert.deepEqual(items.map((it) => it.name), ["Bread"]);
  assert.equal(remaining(items), 0);
});

test("the list given is never changed", () => {
  const items = Object.freeze([Object.freeze({ id: 1, name: "Tea", qty: 1, bought: false })]);
  assert.doesNotThrow(() => toggleBought(items, 1));
  assert.doesNotThrow(() => addItem(items, "Jam", 1, 2));
});
