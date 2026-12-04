import { useEffect, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { ChevronDown } from 'lucide-react';
import { SiteBadge } from './LiveActivity';
import { ROUTE_VAR } from './ui/Marks';
import type { Route, Step } from '@/lib/types';
import { cn, formatDuration, hostname } from '@/lib/utils';

/** What a search found, popping in one by one: a lettered badge and the site, linked. */
function FoundItems({ items }: { items: NonNullable<Step['items']> }) {
  return (
    <ul className="mt-1.5 flex flex-wrap gap-1.5" aria-label="Found">
      {items.slice(0, 6).map((it, i) => {
        const host = it.url ? hostname(it.url) : '';
        const label = host || it.title;
        const chip = (
          <>
            <SiteBadge host={label || '?'} />
            <span className="max-w-[11rem] truncate">{label}</span>
          </>
        );
        const cls =
          'inline-flex items-center gap-1.5 rounded-full border border-line py-0.5 pl-0.5 pr-2.5 text-[12px] text-muted transition-colors';
        return (
          <li key={`${it.url ?? it.title}-${i}`} style={{ animationDelay: `${i * 70}ms` }} className="activity-in">
            {it.url ? (
              <a href={it.url} target="_blank" rel="noopener noreferrer" title={it.title} className={cn(cls, 'hover:border-line-strong hover:text-ink')}>
                {chip}
              </a>
            ) : (
              <span title={it.title} className={cls}>
                {chip}
              </span>
            )}
          </li>
        );
      })}
    </ul>
  );
}


/**
 * The steps behind an answer, as a quiet column of marks: running steps breathe,
 * finished ones fill in. Open while the answer is being produced, folded to a
 * one-line summary ("3 steps · 1.8 s") afterwards.
 */
export function Timeline({ steps, route, live, elapsedMs }: { steps: Step[]; route?: Route; live: boolean; elapsedMs?: number }) {
  // Memory work (recall, save, summarise) isn't shown here: saving shows as a small "Memory updated" note under the answer.
  const visible = steps.filter((s) => s.kind !== 'route' && s.kind !== 'memory');
  const [open, setOpen] = useState(live);

  useEffect(() => {
    setOpen(live);
  }, [live]);

  if (!visible.length) return null;
  const waiting = visible.find((s) => s.status === 'waiting');
  const color = waiting ? 'var(--signal)' : route ? ROUTE_VAR[route] : 'var(--line-strong)';
  const running = visible.find((s) => s.status === 'running');
  const toolCount = visible.filter((s) => s.kind === 'tool').length;
  const searches = visible.filter((s) => s.id.startsWith('research-') && s.kind === 'tool').length;
  const tools = searches
    ? `, ${searches} ${searches === 1 ? 'search' : 'searches'}`
    : toolCount
      ? `, ${toolCount} ${toolCount === 1 ? 'tool call' : 'tool calls'}`
      : '';
  const stepCount = `${visible.length} ${visible.length === 1 ? "step" : "steps"}`;
  const summary = waiting
    ? `${stepCount}, paused for your OK`
    : live
      ? running?.title ?? 'Working'
      : `${stepCount}${tools}`;

  return (
    <div className="mb-3">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="group inline-flex items-center gap-2 rounded-lg py-1 pr-2 text-[13px] text-muted transition-colors hover:text-ink"
      >
        <span className={cn('size-1.5 rounded-full', live && 'breathe-dot')} style={{ background: color }} aria-hidden />
        <span className={cn(live && 'text-ink')}>{summary}</span>
        {!live && elapsedMs ? <span className="text-faint">· {formatDuration(elapsedMs)}</span> : null}
        <ChevronDown className={cn('size-3.5 transition-transform', open && 'rotate-180')} />
      </button>

      <AnimatePresence initial={false}>
        {open && (
          <motion.ol
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.4, ease: [0.2, 0.7, 0.2, 1] }}
            className="relative overflow-hidden pl-[5px]"
          >
            {visible.map((s, i) => {
              const dot = s.status === 'waiting' ? 'var(--signal)' : route ? ROUTE_VAR[route] : 'var(--line-strong)';
              return (
              <li key={s.id} className="relative flex gap-3 pb-3 pt-1 last:pb-1">
                {/* line segment */}
                {i < visible.length - 1 && (
                  <span className="absolute left-[5px] top-[18px] bottom-[-4px] w-px -translate-x-1/2" style={{ background: dot, opacity: 0.35 }} />
                )}
                <span className="relative mt-[6px] flex size-[11px] shrink-0 items-center justify-center">
                  <span
                    className={cn(
                      'relative size-[9px] rounded-full border-[1.5px]',
                      s.status === 'declined' && 'border-dashed',
                      (s.status === 'running' || s.status === 'waiting') && 'breathe-dot',
                    )}
                    style={{
                      borderColor: s.status === 'error' ? 'var(--danger)' : s.status === 'declined' ? 'var(--line-strong)' : dot,
                      background: s.status === 'done' ? dot : 'var(--bg)',
                    }}
                  />
                </span>
                <div className="min-w-0 flex-1">
                  <p
                    className={cn(
                      'text-[13.5px] font-medium leading-snug',
                      s.status === 'running' ? 'breathe-text' : s.status === 'declined' ? 'text-muted line-through decoration-line-strong' : 'text-ink',
                    )}
                  >
                    {s.title}
                  </p>
                  {s.detail ? (
                    <p
                      className={cn(
                        'mt-0.5 text-[13px] leading-snug text-muted',
                        s.kind === 'thinking' || s.kind === 'memory' ? 'line-clamp-6 whitespace-pre-line' : 'line-clamp-2 break-all',
                      )}
                    >
                      {s.detail}
                    </p>
                  ) : null}
                  {s.result && s.status !== 'running' ? (
                    <p
                      className={cn(
                        'mt-0.5 line-clamp-2 text-[12.5px] leading-snug',
                        s.status === 'error' ? 'text-danger' : s.status === 'waiting' ? 'font-medium text-signal' : 'text-faint',
                      )}
                    >
                      {s.result}
                    </p>
                  ) : null}
                  {s.items?.length && s.status !== 'running' ? <FoundItems items={s.items} /> : null}
                </div>
              </li>
              );
            })}
          </motion.ol>
        )}
      </AnimatePresence>
    </div>
  );
}
