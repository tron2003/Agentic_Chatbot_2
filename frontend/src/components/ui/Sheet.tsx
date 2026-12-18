/**
 * A panel that slides in from the right over a dimmed page (library, memory, connections).
 *
 * Shared behaviour: a scrim that closes it on click, Escape to close, focus moved
 * into the panel on open and trapped there (useFocusTrap), focus returned to the
 * button that opened it, and the same slide timing everywhere.
 */
import { useRef, type ReactNode } from 'react';
import { AnimatePresence, motion, useIsPresent } from 'motion/react';
import { useFocusTrap, type InitialFocus } from '@/hooks/useFocusTrap';
import { cn } from '@/lib/utils';

export const SHEET_EASE = [0.2, 0.7, 0.2, 1] as const;

interface SheetProps {
  open: boolean;
  onClose: () => void;
  /** id of the panel's heading. */
  labelledBy: string;
  /** Tailwind max-width of the panel. */
  width?: string;
  initialFocus?: InitialFocus;
  className?: string;
  children: ReactNode;
}

export function Sheet({ open, ...props }: SheetProps) {
  return <AnimatePresence>{open && <SheetLayer key="sheet" {...props} />}</AnimatePresence>;
}

function SheetLayer({ onClose, labelledBy, width = 'max-w-[420px]', initialFocus, className, children }: Omit<SheetProps, 'open'>) {
  const ref = useRef<HTMLElement>(null);
  const present = useIsPresent(); // stop trapping as soon as the closing animation starts
  useFocusTrap(ref, present, { initialFocus, onEscape: onClose });
  return (
    <>
      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        className="fixed inset-0 z-(--z-sheet-scrim) bg-scrim"
        onClick={onClose}
        aria-hidden
      />
      <motion.aside
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy}
        tabIndex={-1}
        initial={{ x: '100%' }}
        animate={{ x: 0 }}
        exit={{ x: '100%' }}
        transition={{ duration: 0.45, ease: SHEET_EASE }}
        className={cn(
          'fixed inset-y-0 right-0 z-(--z-sheet) flex w-full flex-col border-l border-line sheet shadow-lift outline-none',
          width,
          className,
        )}
      >
        {children}
      </motion.aside>
    </>
  );
}
