// Background refreshes (polls, DRC results, a board saved in KiCad) must not pull the page out from
// under you: no input is rebuilt while you type in it, no button between press and release, and
// letters meant for a field never act as shortcuts.

/** Does this control take letters itself? */
export function takesText(el: Element | null): boolean {
  if (el instanceof HTMLInputElement) return !["checkbox", "radio", "button", "submit"].includes(el.type);
  return el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement || !!(el as HTMLElement | null)?.isContentEditable;
}

let pressed: Element | null = null; // under the mouse button, while it is down
let typedAt = -Infinity; // last key that went into a field
const held = new Map<HTMLElement, () => void>();

/** Is this part of the page in use? Then leave it alone; ``render`` runs as soon as it is free.
 *  ``anyway``: the user asked for this one, so only a press in progress can hold it. */
export function inUse(el: HTMLElement, render: () => void, anyway = false): boolean {
  const typing = !anyway && takesText(document.activeElement) && el.contains(document.activeElement);
  const busy = typing || (!!pressed && el.contains(pressed));
  if (busy) held.set(el, render);
  else held.delete(el);
  return busy;
}

function release() {
  // after the click (or the change) that ends the use has been handled
  setTimeout(() => {
    const todo = [...held.values()];
    held.clear();
    todo.forEach((render) => render()); // one still in use holds itself again
  });
}

window.addEventListener("pointerdown", (e) => ((pressed = e.target as Element), (typedAt = -Infinity)), true);
for (const t of ["pointerup", "pointercancel", "dragend"]) window.addEventListener(t, () => ((pressed = null), release()), true);
window.addEventListener("focusout", release, true);
window.addEventListener("blur", () => ((pressed = null), release()));
window.addEventListener("keydown", (e) => {
  if (takesText(e.target as Element)) typedAt = e.key === "Enter" || e.key === "Escape" ? -Infinity : performance.now();
}, true);

/** Single-key shortcuts are off in a field, behind a dialog or a blocking notice, and for a second
 *  after a field you were typing in went away: the rest of the word is not a command. */
export function shortcutsOff(e: KeyboardEvent): boolean {
  return (
    takesText(e.target as Element) ||
    takesText(document.activeElement) ||
    (/^(Arrow|Home$|End$)/.test(e.key) && !!(e.target as Element).closest?.('[role="tablist"]')) || // they go from tab to tab there
    !!document.querySelector("dialog[open], .blocking:not([hidden])") ||
    performance.now() - typedAt < 1000
  );
}

const drawn = new WeakMap<HTMLElement, string>();

/** Set the contents of ``el``; false (and nothing touched) if they are the same as last time.
 *  The focused control is focused again in the new contents. */
export function setHtml(el: HTMLElement, html: string): boolean {
  if (drawn.get(el) === html) return false;
  drawn.set(el, html);
  const a = document.activeElement as HTMLElement | null;
  const inside = a && a !== el && el.contains(a) ? a : null;
  const find = inside ? selectorOf(inside) : "";
  const caret = inside instanceof HTMLInputElement && ["text", "search"].includes(inside.type) ? [inside.selectionStart, inside.selectionEnd] : null;
  el.innerHTML = html;
  const again = find ? el.querySelector<HTMLElement>(find) : null;
  again?.focus({ preventScroll: true });
  if (caret && again instanceof HTMLInputElement) again.setSelectionRange(caret[0], caret[1]);
  return true;
}

function selectorOf(a: HTMLElement): string {
  if (a.id) return `#${CSS.escape(a.id)}`;
  const data = (x: Element) => [...x.attributes].filter((t) => t.name.startsWith("data-")).map((t) => `[${t.name}="${CSS.escape(t.value)}"]`).join("");
  const own = data(a);
  if (!own) return "";
  const item = a.parentElement?.closest("[data-id], [data-move]");
  return `${item ? data(item) + " " : ""}${a.tagName.toLowerCase()}${own}`;
}
