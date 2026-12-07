import { useEffect, useRef, type RefObject } from 'react';
import { focusableIn, isTopLayer, nextTabIndex, popLayer, pushLayer } from '@/lib/focus-trap';

export type InitialFocus = 'first' | 'container' | RefObject<HTMLElement | null>;

/**
 * Keeps the keyboard inside `ref` while `active`: Tab cycles through its controls, Escape calls
 * `onEscape` (topmost layer only), and focus returns to where it was when the layer deactivates.
 */
export function useFocusTrap(
  ref: RefObject<HTMLElement | null>,
  active: boolean,
  { initialFocus = 'first', onEscape }: { initialFocus?: InitialFocus; onEscape?: () => void } = {},
): void {
  const escape = useRef(onEscape);
  escape.current = onEscape;

  useEffect(() => {
    const root = ref.current;
    if (!active || !root) return;
    const id = Symbol('layer');
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    pushLayer(id);

    const focusInitial = () => {
      if (root.contains(document.activeElement)) return; // the content already chose (autoFocus)
      const target =
        initialFocus === 'container' ? root : initialFocus === 'first' ? (focusableIn(root)[0] ?? root) : (initialFocus.current ?? root);
      target.focus({ preventScroll: true });
    };
    const frame = requestAnimationFrame(focusInitial);

    const onKeyDown = (e: KeyboardEvent) => {
      if (!isTopLayer(id) || e.defaultPrevented) return;
      if (e.key === 'Escape' && escape.current) {
        e.stopPropagation(); // close this layer only; don't also stop a streaming answer
        escape.current();
        return;
      }
      if (e.key !== 'Tab') return;
      const items = focusableIn(root);
      const index = items.indexOf(document.activeElement as HTMLElement);
      const next = nextTabIndex(root.contains(document.activeElement) ? index : -1, items.length, e.shiftKey);
      if (items.length === 0) {
        e.preventDefault();
        root.focus({ preventScroll: true });
      } else if (next !== null) {
        e.preventDefault();
        items[next].focus();
      }
    };
    // Focus that lands outside (a click on the page behind, a script) comes back to the layer.
    const onFocusIn = (e: FocusEvent) => {
      if (isTopLayer(id) && e.target instanceof Node && !root.contains(e.target)) focusInitial();
    };

    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('focusin', onFocusIn);
    return () => {
      cancelAnimationFrame(frame);
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('focusin', onFocusIn);
      popLayer(id);
      if (previous?.isConnected && (root.contains(document.activeElement) || document.activeElement === document.body)) {
        previous.focus({ preventScroll: true });
      }
    };
    // initialFocus is read once per activation on purpose.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, ref]);
}
