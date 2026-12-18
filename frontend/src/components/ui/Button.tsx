import { forwardRef, type ButtonHTMLAttributes } from 'react';
import { cn } from '@/lib/utils';

/**
 * The shared button (design-system audit, 30 Nov: every button was hand-built, so sizes and states drifted).
 * New buttons use this; older ones move over when they're touched.
 *
 * - primary: the one main action of a dialog or form (accent fill).
 * - secondary: an alternative action (outlined, on the raised surface).
 * - quiet: low-emphasis actions in toolbars and lists (text only, a tint on hover).
 * - danger: deleting or ending something (quiet until hovered, then the danger colour).
 *
 * Sizes use the type tokens: sm = text-small (13), md = text-ui (14). Corners follow --r-control, so
 * Washi's pills and Kumo's 12 px corners come from the theme, not from each button.
 */
export type ButtonVariant = 'primary' | 'secondary' | 'quiet' | 'danger';
export type ButtonSize = 'sm' | 'md';

const VARIANTS: Record<ButtonVariant, string> = {
  primary: 'bg-accent font-semibold text-accent-ink hover:opacity-90',
  secondary: 'border border-line bg-raised text-ink hover:border-line-strong',
  quiet: 'text-muted hover:bg-ink/[0.05] hover:text-ink',
  danger: 'text-muted hover:bg-danger/10 hover:text-danger',
};

const SIZES: Record<ButtonSize, string> = {
  sm: 'min-h-8 gap-1.5 px-2.5 text-small',
  md: 'min-h-10 gap-2 px-4 text-ui',
};

export function buttonClasses(variant: ButtonVariant = 'secondary', size: ButtonSize = 'md', block = false): string {
  return cn(
    'inline-flex items-center justify-center rounded-control transition duration-300 active:scale-[0.98]',
    'focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
    'disabled:pointer-events-none disabled:opacity-40',
    VARIANTS[variant],
    SIZES[size],
    block && 'w-full',
  );
}

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  /** Full width (dialog forms). */
  block?: boolean;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = 'secondary', size = 'md', block = false, className, type = 'button', ...props },
  ref,
) {
  return <button ref={ref} type={type} className={cn(buttonClasses(variant, size, block), className)} {...props} />;
});
