/**
 * The two themes' marks. Each renders both versions and lets CSS show one:
 * day (Washi) draws with ink and a vermilion seal, night (Tsukimi) with the moon
 * and a lantern. Decorative unless a label is given.
 */
import type { Route } from '@/lib/types';
import { cn } from '@/lib/utils';

export const ROUTE_VAR: Record<Route, string> = { chat: 'var(--route-chat)', rag: 'var(--route-docs)', agent: 'var(--route-agent)' };

/** Ensō (円相) by day, a crescent moon by night. */
export function Logo({ className = 'size-8' }: { className?: string }) {
  return (
    <span className={cn('relative inline-flex shrink-0', className)} aria-hidden>
      <svg viewBox="0 0 40 40" className="size-full dark:hidden">
        <path d="M33 13.5A15 15 0 1 0 31.5 29" fill="none" stroke="currentColor" strokeWidth="3.2" strokeLinecap="round" />
        <path d="M31.5 29c1.5-2.4 2.3-5 2.3-7.6" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" opacity=".55" />
      </svg>
      <svg viewBox="0 0 30 30" className="hidden size-full dark:block">
        <circle cx="15" cy="15" r="11" fill="#e9dfc8" />
        <circle cx="20.5" cy="11" r="10" fill="var(--bg-sunk)" />
      </svg>
    </span>
  );
}

/**
 * Marks an answer's route: a short brush stroke by day, a crescent by night,
 * in the route's colour. Breathes while the route is still being chosen.
 */
export function RouteMark({ route, waiting, choosing }: { route?: Route; waiting?: boolean; choosing?: boolean }) {
  const color = waiting ? 'var(--signal)' : route ? ROUTE_VAR[route] : 'var(--line-strong)';
  return (
    <span className={cn('inline-flex shrink-0 items-center', choosing && 'breathe-dot')} aria-hidden>
      <span className="h-[3px] w-[22px] rounded-full dark:hidden" style={{ background: color }} />
      <svg viewBox="0 0 16 16" className="hidden size-4 dark:block">
        <circle cx="8" cy="8" r="6" fill={color} />
        <circle cx="11" cy="6" r="5" fill="var(--bg)" />
      </svg>
    </span>
  );
}

/** The approval sign: a vermilion 承 ("approve") seal by day, a paper lantern by night. */
export function ApprovalSign() {
  return (
    <span className="inline-flex shrink-0" aria-hidden>
      <span
        className="flex size-11 rotate-[-4deg] items-center justify-center rounded-md border-2 border-signal font-display text-[24px] font-semibold leading-none text-signal dark:hidden"
        lang="ja"
      >
        承
      </span>
      <svg viewBox="0 0 40 52" className="hidden h-[52px] w-10 dark:block">
        <rect x="13" y="2" width="14" height="5" rx="1.5" fill="var(--signal-line)" />
        <rect x="13" y="45" width="14" height="5" rx="1.5" fill="var(--signal-line)" />
        <ellipse cx="20" cy="26" rx="16" ry="19" fill="var(--signal)" />
        <path d="M5 20h30M4 26h32M5 32h30" stroke="#b57a35" strokeWidth="1" />
      </svg>
    </span>
  );
}

/** Night only: a faint moon low in the sky behind the content. Day shows the paper alone. */
export function NightSky() {
  return (
    <div aria-hidden className="pointer-events-none fixed inset-0 z-0 hidden dark:block">
      {/* moonlight from the top-right corner, mostly off-screen, never behind text */}
      <div
        className="absolute -right-[150px] -top-[170px] size-[460px] rounded-full opacity-[0.12]"
        style={{ background: 'radial-gradient(circle at 42% 58%, #f1e8d2 0, #d9cdb0 22%, rgb(185 172 142 / 0.28) 46%, transparent 70%)' }}
      />
    </div>
  );
}
