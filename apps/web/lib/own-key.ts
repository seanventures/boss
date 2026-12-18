/**
 * A lookup in a fixed action table by a key the request chose (audit C-11). `TABLE[key]` with a
 * plain object also answers inherited keys — "constructor", "toString", "__proto__" — so a request
 * naming one reached a function that was never an action. Only the table's own entries answer.
 */
export function ownEntry<T>(table: Record<string, T>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;
}
