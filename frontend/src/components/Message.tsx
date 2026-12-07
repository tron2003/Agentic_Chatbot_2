import { memo, useState } from 'react';
import { Brain, Check, Copy, FileDown, Loader2, Paperclip, RotateCcw, Telescope } from 'lucide-react';
import { ApprovalCard, ApprovalLog } from './ApprovalCard';
import { ROUTE_VAR, RouteMark } from './ui/Marks';
import { LiveActivity } from './LiveActivity';
import { LazyMarkdown as Markdown } from './LazyMarkdown';
import { Sources } from './Sources';
import { Timeline } from './Timeline';
import { useChat } from '@/lib/chat-store';
import { ensureJapaneseFont } from '@/lib/fonts';
import { ROUTE_LABEL, type Route, type UIMessage } from '@/lib/types';
import { formatDuration } from '@/lib/utils';

export { ROUTE_VAR };

/**
 * The top of an answer: the route's mark (a brush stroke by day, a crescent by night),
 * its name, and why it was chosen. While the route is being chosen the mark breathes.
 */
function RouteHeader({ route, reason, pending, waiting }: { route?: Route; reason?: string; pending: boolean; waiting: boolean }) {
  const color = waiting ? 'var(--signal)' : route ? ROUTE_VAR[route] : 'var(--text-muted)';
  return (
    <div className="mb-3 flex min-w-0 items-center gap-2.5" title={reason}>
      <RouteMark route={route} waiting={waiting} choosing={!route && pending} />
      <span className="shrink-0 text-[13px] font-bold tracking-[0.03em]" style={{ color }}>
        {route ? ROUTE_LABEL[route] : pending ? 'Choosing a route' : 'Answer'}
      </span>
      {reason && route && !pending ? <span className="hidden min-w-0 truncate text-[12.5px] text-faint sm:inline">{reason}</span> : null}
    </div>
  );
}

function UserMessage({ message }: { message: UIMessage }) {
  ensureJapaneseFont(message.content);
  return (
    <div className="flex justify-end">
      <div className="max-w-[85%] sm:max-w-[72%]">
        <div className="rounded-[18px] rounded-br-[5px] border border-bubble-line bg-bubble px-[18px] py-3 text-[16px] leading-[1.7] text-ink">
          <p className="whitespace-pre-wrap break-words">{message.content}</p>
        </div>
        {message.mode === 'deep_research' && (
          <p className="mt-1.5 flex items-center justify-end gap-1 text-[12px] font-medium text-route-agent">
            <Telescope className="size-3" strokeWidth={1.6} /> Deep research
          </p>
        )}
        {message.attachments?.length ? (
          <ul className="mt-1.5 flex flex-wrap justify-end gap-1.5">
            {message.attachments.map((a) => (
              <li key={a.id} className="inline-flex items-center gap-1 rounded-control border border-line px-2.5 py-0.5 text-[12px] text-muted">
                <Paperclip className="size-3" />
                {a.name}
              </li>
            ))}
          </ul>
        ) : null}
      </div>
    </div>
  );
}

function AssistantMessage({ message, isLast, onRegenerate, busy }: { message: UIMessage; isLast: boolean; onRegenerate: () => void; busy: boolean }) {
  const [copied, setCopied] = useState(false);
  const [exporting, setExporting] = useState(false);
  const { setMemoryPanelOpen, exportPdf } = useChat();
  const live = message.status === 'streaming';
  const empty = !message.content.trim();
  const waiting = !!message.pendingApproval?.length && !live;
  // A Deep research report (has a finished writer step) gets an Export PDF button.
  const isReport = !empty && message.steps.some((s) => s.id === 'research-write' && s.status !== 'running') && !message.id.startsWith('pending');
  const memorySaved = message.steps.find((s) => s.id === 'memory-save' && s.status === 'done');

  const exportReport = async () => {
    setExporting(true);
    await exportPdf(message.id);
    setExporting(false);
  };

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(message.content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard blocked */
    }
  };

  return (
    <article className="group/msg relative" aria-busy={live}>
      <RouteHeader route={message.route} reason={message.routeReason} pending={live} waiting={waiting} />

      <Timeline steps={message.steps} route={message.route} live={live} elapsedMs={message.elapsedMs} />

      {!empty ? (
        <Markdown text={message.content} streaming={live} />
      ) : live ? (
        <LiveActivity steps={message.steps} route={message.route} />
      ) : null}

      {waiting && <ApprovalCard messageId={message.id} actions={message.pendingApproval!} />}

      {message.approvals?.length && !waiting ? <ApprovalLog items={message.approvals} /> : null}

      {message.status === 'error' && (
        <div role="alert" className="mt-3 flex flex-wrap items-center gap-3 rounded-2xl border border-danger/35 bg-danger/[0.06] px-4 py-3 text-[14.5px] text-ink">
          <span className="min-w-0 flex-1">{message.error || 'The answer could not be completed.'}</span>
          {isLast && (
            <button type="button" onClick={onRegenerate} disabled={busy} className="rounded-control border border-line-strong px-3.5 py-1.5 text-[13px] font-medium transition-colors hover:bg-ink/[0.04] disabled:opacity-50">
              Try again
            </button>
          )}
        </div>
      )}

      {message.status === 'stopped' && <p className="mt-2 text-[13px] text-faint">Stopped before the answer finished.</p>}

      <Sources items={message.sources} />

      {memorySaved && !live && (
        <button
          type="button"
          onClick={() => setMemoryPanelOpen(true)}
          title={memorySaved.detail || 'Open memory'}
          className="mt-3 inline-flex items-center gap-1.5 rounded-control px-1 py-0.5 text-[12.5px] text-faint transition-colors hover:text-ink"
        >
          <Brain className="size-3.5 text-accent" strokeWidth={1.6} />
          Memory updated
        </button>
      )}

      {!live && !waiting && (
        <div className="mt-3 flex flex-wrap items-center gap-1 text-faint transition-opacity duration-500 sm:opacity-75 sm:group-hover/msg:opacity-100 sm:group-focus-within/msg:opacity-100">
          {isReport && (
            <button
              type="button"
              onClick={exportReport}
              disabled={exporting}
              className="mr-1 inline-flex items-center gap-1.5 rounded-control border border-route-agent/45 px-3 py-1 text-[12.5px] font-medium text-route-agent transition-colors hover:bg-route-agent/10 disabled:opacity-60"
              aria-label="Export this report as a PDF"
            >
              {exporting ? <Loader2 className="size-3.5 animate-spin" /> : <FileDown className="size-3.5" />}
              {exporting ? 'Creating PDF…' : 'Export PDF'}
            </button>
          )}
          {!empty && (
            <button type="button" onClick={copy} className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-[12.5px] transition-colors hover:text-ink" aria-label="Copy answer">
              {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
              {copied ? 'Copied' : 'Copy'}
            </button>
          )}
          {isLast && (
            <button type="button" onClick={onRegenerate} disabled={busy} className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-[12.5px] transition-colors hover:text-ink disabled:opacity-40" aria-label="Regenerate answer">
              <RotateCcw className="size-3.5" />
              Regenerate
            </button>
          )}
          {message.elapsedMs ? (
            <span
              className="ml-2 text-[12px]"
              title={message.servedModel ? `${message.model} picked ${message.servedModel} for this answer` : undefined}
            >
              {formatDuration(message.elapsedMs)}
              {message.servedModel
                ? ` with ${message.servedModel} via ${message.model}`
                : message.model
                  ? ` with ${message.model}`
                  : ''}
            </span>
          ) : null}
        </div>
      )}
    </article>
  );
}

export const Message = memo(function Message(props: { message: UIMessage; isLast: boolean; onRegenerate: () => void; busy: boolean }) {
  return props.message.role === 'user' ? <UserMessage message={props.message} /> : <AssistantMessage {...props} />;
});
