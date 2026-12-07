import { test } from "node:test";
import assert from "node:assert/strict";
import { VIEWS, addItem, toggleBought, visibleItems } from "../src/list.js";

function sample() {
  let items = addItem([], "Bread", 1, 1);
  items = addItem(items, "Eggs", 6, 2);
  items = addItem(items, "Milk", 2, 3);
  return toggleBought(items, 2);
}

const names = (items) => items.map((it) => it.name);

test("the three views", () => {
  assert.deepEqual(VIEWS, ["all", "tobuy", "bought"]);
  assert.deepEqual(names(visibleItems(sample(), "all")), ["Bread", "Eggs", "Milk"]);
  assert.deepEqual(names(visibleItems(sample(), "tobuy")), ["Bread", "Milk"]);
  assert.deepEqual(names(visibleItems(sample(), "bought")), ["Eggs"]);
});

test("all is the default and anything unknown shows everything", () => {
  assert.equal(visibleItems(sample()).length, 3);
  assert.equal(visibleItems(sample(), "nonsense").length, 3);
});

test("an empty view is an empty list, and the list given is not changed", () => {
  const items = Object.freeze(addItem([], "Tea", 1, 1));
  assert.deepEqual(visibleItems(items, "bought"), []);
  const all = visibleItems(items, "all");
  assert.notEqual(all, items);
  assert.deepEqual(all, items);
});
