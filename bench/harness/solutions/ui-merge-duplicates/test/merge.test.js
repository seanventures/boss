import { test } from "node:test";
import assert from "node:assert/strict";
import { addItem, remaining, toggleBought } from "../src/list.js";

test("adding an item already on the list adds to its quantity", () => {
  const items = addItem(addItem([], "milk", 2, 1), "milk", 3, 2);
  assert.deepEqual(items, [{ id: 1, name: "milk", qty: 5, bought: false }]);
});

test("capitals and spaces do not make a second row, and the first name is kept", () => {
  let items = addItem([], "Oat milk", 1, 1);
  items = addItem(items, "  OAT   MILK ", 2, 2);
  items = addItem(items, "oat milk", 1, 3);
  assert.equal(items.length, 1);
  assert.equal(items[0].name, "Oat milk");
  assert.equal(items[0].qty, 4);
});

test("an item ticked as bought is to buy again when it is added again", () => {
  let items = toggleBought(addItem([], "Eggs", 6, 1), 1);
  assert.equal(remaining(items), 0);
  items = addItem(items, "eggs", 6, 2);
  assert.deepEqual(items, [{ id: 1, name: "Eggs", qty: 12, bought: false }]);
  assert.equal(remaining(items), 1);
});

test("other items are left alone", () => {
  let items = addItem(addItem([], "Bread", 1, 1), "Jam", 1, 2);
  items = addItem(items, "BREAD", 1, 3);
  assert.deepEqual(items.map((it) => [it.name, it.qty]), [["Bread", 2], ["Jam", 1]]);
});
