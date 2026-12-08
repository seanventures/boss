/**
 * A MACHINE IN A PICKER, NAMED ONCE (UI re-walk G-3): "name, address", or just the name when the
 * address says nothing more — a host enrolled by its address is named by it, and the VM option
 * read "192.0.2.10, 192.0.2.10". Every host <option> in the console is drawn by this.
 */
export function hostLabel(h: { name?: string | null; address?: string | null }, sep = ", "): string {
  const name = (h.name ?? "").trim();
  const address = (h.address ?? "").trim();
  if (!address || address.toLowerCase() === name.toLowerCase()) return name || address;
  return name ? `${name}${sep}${address}` : address;
}
