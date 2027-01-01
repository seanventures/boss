// Structural accessibility checks over a rendered DOM (WCAG 2.2 AA, the parts a DOM can prove):
// names for every control, image and link; one h1 and no skipped heading level; unique ids;
// ARIA references that resolve; a main landmark. axe-core is not in the repo's dependency
// tree, so these are the portal's own rules; a pack app that has axe can run it on top.

function accessibleName(el: Element, doc: Document): string {
  const labelledby = el.getAttribute("aria-labelledby");
  if (labelledby) {
    return labelledby.split(/\s+/).map((id) => doc.getElementById(id)?.textContent || "").join(" ").trim();
  }
  const aria = el.getAttribute("aria-label");
  if (aria && aria.trim()) return aria.trim();
  if (el.id) {
    const label = doc.querySelector(`label[for="${el.id}"]`);
    if (label && label.textContent?.trim()) return label.textContent.trim();
  }
  const wrapping = el.closest("label");
  if (wrapping && wrapping.textContent?.trim()) return wrapping.textContent.trim();
  if (el.tagName === "IMG") return (el.getAttribute("alt") || "").trim();
  if (["BUTTON", "A"].includes(el.tagName)) return (el.textContent || "").trim();
  return "";
}

export function a11yFindings(root: Element): string[] {
  const doc = root.ownerDocument;
  const out: string[] = [];
  for (const el of root.querySelectorAll("input:not([type=hidden]), textarea, select")) {
    if (!accessibleName(el, doc)) out.push(`a ${el.tagName.toLowerCase()} (${el.getAttribute("name") || el.id}) has no label`);
  }
  for (const el of root.querySelectorAll("button, a[href]")) {
    if (!accessibleName(el, doc)) out.push(`a ${el.tagName.toLowerCase()} has no accessible name`);
  }
  for (const el of root.querySelectorAll("img")) {
    if (!el.hasAttribute("alt")) out.push(`an image (${el.getAttribute("src")}) has no alt`);
  }
  for (const el of root.querySelectorAll("[role=img]")) {
    if (!accessibleName(el, doc)) out.push("a role=img element has no name");
  }
  const headings = [...root.querySelectorAll("h1, h2, h3, h4, h5, h6")];
  const h1s = headings.filter((h) => h.tagName === "H1");
  if (h1s.length !== 1) out.push(`${h1s.length} h1 elements (want exactly one)`);
  let level = 0;
  for (const h of headings) {
    const n = Number(h.tagName[1]);
    if (level && n > level + 1) out.push(`heading "${h.textContent?.trim()}" skips from h${level} to h${n}`);
    if (!h.textContent?.trim()) out.push(`an empty h${n}`);
    level = n;
  }
  const ids = [...root.querySelectorAll("[id]")].map((e) => e.id);
  for (const id of new Set(ids)) if (ids.filter((x) => x === id).length > 1) out.push(`duplicate id ${id}`);
  for (const attr of ["aria-labelledby", "aria-describedby", "aria-controls"]) {
    for (const el of root.querySelectorAll(`[${attr}]`)) {
      for (const id of (el.getAttribute(attr) || "").split(/\s+/).filter(Boolean)) {
        if (!doc.getElementById(id)) out.push(`${attr}="${id}" points at nothing`);
      }
    }
  }
  if (!root.querySelector("main")) out.push("no main landmark");
  return out;
}
