/**
 * Focus trapping for sheets and dialogs (components/ui/Sheet.tsx, Dialog.tsx).
 *
 * While a layer is open, Tab and Shift+Tab cycle through its controls only,
 * Escape closes the topmost layer (and nothing underneath it), and focus goes
 * back to where it was when the layer closes. Layers stack: a dialog opened
 * over a sheet takes the keyboard until it closes.
 */

export const FOCUSABLE = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  'summary',
  '[tabindex]:not([tabindex="-1"])',
  '[contenteditable="true"]',
].join(',');

/** Controls inside `root` that Tab can reach, in document order (hidden ones skipped). */
export function focusableIn(root: HTMLElement): HTMLElement[] {
  return Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
    (el) => !el.closest('[inert], [aria-hidden="true"]') && el.getClientRects().length > 0,
  );
}

/**
 * Where Tab should go from `index` among `count` controls, or null to let the browser move normally.
 * `index` is -1 when focus is outside the layer.
 */
export function nextTabIndex(index: number, count: number, backwards: boolean): number | null {
  if (count === 0) return null;
  if (index < 0) return backwards ? count - 1 : 0;
  if (backwards && index === 0) return count - 1;
  if (!backwards && index === count - 1) return 0;
  return null;
}

// ── the stack of open layers ─────────────────────────────────────────────────

const layers: symbol[] = [];

export function pushLayer(id: symbol): void {
  if (!layers.includes(id)) layers.push(id);
}

export function popLayer(id: symbol): void {
  const i = layers.lastIndexOf(id);
  if (i >= 0) layers.splice(i, 1);
}

export function isTopLayer(id: symbol): boolean {
  return layers[layers.length - 1] === id;
}

export function openLayerCount(): number {
  return layers.length;
}
