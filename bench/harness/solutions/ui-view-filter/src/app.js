// Draws the list and wires the form. The rules live in ./list.js.
import { addItem, remaining, removeItem, toggleBought, visibleItems } from "./list.js";

const KEY = "pantry.items";
let items = load();
let view = "all";
let nextId = items.reduce((max, it) => Math.max(max, it.id), 0) + 1;

function load() {
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) || "[]");
    return Array.isArray(saved) ? saved : [];
  } catch {
    return [];
  }
}

function save() {
  try {
    localStorage.setItem(KEY, JSON.stringify(items));
  } catch {
    /* private mode: the list lives for this visit only */
  }
}

function row(it) {
  const li = document.createElement("li");
  li.dataset.id = String(it.id);
  li.className = it.bought ? "bought" : "";
  const tick = document.createElement("input");
  tick.type = "checkbox";
  tick.checked = it.bought;
  tick.setAttribute("aria-label", `Bought ${it.name}`);
  tick.addEventListener("change", () => update(toggleBought(items, it.id)));
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = it.name;
  const qty = document.createElement("span");
  qty.className = "qty";
  qty.textContent = `×${it.qty}`;
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "Remove";
  remove.setAttribute("aria-label", `Remove ${it.name}`);
  remove.addEventListener("click", () => update(removeItem(items, it.id)));
  li.append(tick, name, qty, remove);
  return li;
}

function render() {
  const shown = visibleItems(items, view);
  const list = document.querySelector("#list");
  if (shown.length) {
    list.replaceChildren(...shown.map(row));
  } else {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "Nothing here";
    list.replaceChildren(empty);
  }
  for (const button of document.querySelectorAll("#views button")) {
    button.setAttribute("aria-pressed", String(button.dataset.view === view));
  }
  document.querySelector("#remaining").textContent = `${remaining(items)} left`;
}

function update(next) {
  items = next;
  save();
  render();
}

const MESSAGES = { name_required: "Say what to add.", invalid_qty: "How many must be 1 or more." };

document.querySelector("#add").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const error = document.querySelector("#error");
  try {
    update(addItem(items, form.name.value, form.qty.value, nextId++));
    error.textContent = "";
    form.name.value = "";
    form.qty.value = "1";
    form.name.focus();
  } catch (exc) {
    error.textContent = MESSAGES[exc.message] || "That could not be added.";
  }
});

for (const button of document.querySelectorAll("#views button")) {
  button.addEventListener("click", () => {
    view = button.dataset.view;
    render();
  });
}

render();
document.body.dataset.ready = "true";
