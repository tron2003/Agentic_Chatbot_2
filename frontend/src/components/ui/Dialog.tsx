/**
 * A centred dialog over a dimmed page (a bottom sheet on phones): the model
 * picker and the access-key prompt.
 *
 * Same behaviour as Sheet: Escape and the scrim close it (unless `onClose` is
 * left out, for prompts that must be answered), focus is trapped inside and
 * returned afterwards.
 */
import { useRef, type ReactNode } from 'react';
import { AnimatePresence, motion, useIsPresent } from 'motion/react';
import { useFocusTrap, type InitialFocus } from '@/hooks/useFocusTrap';
import { cn } from '@/lib/utils';
import { SHEET_EASE } from './Sheet';

interface DialogProps {
  open: boolean;
  /** Leave out for a dialog that can't be dismissed (Escape and the scrim do nothing). */
  onClose?: () => void;
  labelledBy: string;
  initialFocus?: InitialFocus;
  /** Stacking order of the whole layer, e.g. z-(--z-dialog). */
  layer?: string;
  /** Size and shape of the panel. */
  className?: string;
  children: ReactNode;
}

export function Dialog({ open, ...props }: DialogProps) {
  return <AnimatePresence>{open && <DialogLayer key="dialog" {...props} />}</AnimatePresence>;
}

function DialogLayer({ onClose, labelledBy, initialFocus, layer = 'z-(--z-dialog)', className, children }: Omit<DialogProps, 'open'>) {
  const ref = useRef<HTMLDivElement>(null);
  const present = useIsPresent();
  useFocusTrap(ref, present, { initialFocus, onEscape: onClose });
  return (
    <div className={cn('fixed inset-0 flex items-end justify-center p-0 sm:items-center sm:p-4', layer)}>
      <motion.div
        className="absolute inset-0 bg-scrim"
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        onClick={onClose}
        aria-hidden
      />
      <motion.div
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy}
        tabIndex={-1}
        initial={{ opacity: 0, y: 16, scale: 0.98 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        exit={{ opacity: 0, y: 10, scale: 0.98 }}
        transition={{ duration: 0.45, ease: SHEET_EASE }}
        className={cn('relative w-full rounded-t-2xl border border-line sheet shadow-lift outline-none sm:rounded-2xl', className)}
      >
        {children}
      </motion.div>
    </div>
  );
}
