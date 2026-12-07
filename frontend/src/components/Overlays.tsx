import { useRef, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { KeyRound, X } from 'lucide-react';
import { Dialog } from '@/components/ui/Dialog';
import { useChat } from '@/lib/chat-store';
import { cn } from '@/lib/utils';

export function Toasts() {
  const { toasts, dismissToast } = useChat();
  return (
    <div className="pointer-events-none fixed inset-x-0 bottom-28 z-[60] flex flex-col items-center gap-2 px-4" role="status" aria-live="polite">
      <AnimatePresence initial={false}>
        {toasts.map((t) => (
          <motion.div
            key={t.id}
            layout
            initial={{ opacity: 0, y: 12, scale: 0.98 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 6 }}
            className={cn(
              'pointer-events-auto bg-raised flex max-w-[30rem] items-start gap-3 rounded-xl border px-3.5 py-2.5 text-[14px] shadow-lift',
              t.kind === 'error' ? 'border-danger/50 text-ink' : 'border-line text-ink',
            )}
          >
            <span className={cn('mt-[7px] size-2 shrink-0 rounded-full', t.kind === 'error' ? 'bg-danger' : t.kind === 'success' ? 'bg-route-agent' : 'bg-route-chat')} />
            <span className="min-w-0 flex-1">{t.text}</span>
            <button type="button" onClick={() => dismissToast(t.id)} className="rounded p-0.5 text-faint hover:text-ink" aria-label="Dismiss">
              <X className="size-3.5" />
            </button>
          </motion.div>
        ))}
      </AnimatePresence>
    </div>
  );
}

export function ApiKeyDialog() {
  const { needsApiKey, submitApiKey } = useChat();
  const [value, setValue] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);
  // No onClose: the app can't work without the key, so Escape and the scrim don't dismiss it.
  return (
    <Dialog open={needsApiKey} labelledBy="key-title" initialFocus={inputRef} layer="z-[70]" className="max-w-[400px] p-5">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submitApiKey(value);
        }}
      >
        <KeyRound className="size-6 text-route-chat" />
        <h2 id="key-title" className="mt-3 font-display text-[19px] font-semibold text-ink">
          Enter the access key
        </h2>
        <p className="mt-1 text-[14px] leading-relaxed text-muted">This deployment requires a key. It's saved in this browser only.</p>
        <input
          ref={inputRef}
          type="password"
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder="Access key"
          autoComplete="current-password"
          className="mt-4 w-full rounded-xl border border-line bg-raised px-3 py-2.5 text-[15px] text-ink outline-none focus:border-line-strong"
        />
        <button type="submit" disabled={!value.trim()} className="mt-4 w-full rounded-xl bg-accent py-2.5 text-[14.5px] font-semibold text-accent-ink disabled:opacity-40">
          Unlock
        </button>
      </form>
    </Dialog>
  );
}

export function SetupBanner() {
  const { meta, serverDown, refreshMeta, setModelPickerOpen } = useChat();
  const [checking, setChecking] = useState(false);
  if (serverDown) {
    return (
      <div className="mx-auto bg-raised mt-16 w-fit max-w-[calc(100%-2rem)] rounded-xl border border-danger/50 px-4 py-2 text-center text-[13.5px] text-ink">
        Can't reach the server. Start the backend with <code className="font-mono text-[12.5px]">python run.py</code>; this page reconnects on its own.
      </div>
    );
  }
  if (meta && !meta.llm_ready) {
    return (
      <div
        role="status"
        className="mx-auto bg-raised mt-16 flex w-fit max-w-[calc(100%-2rem)] flex-wrap items-center justify-center gap-x-3 gap-y-1.5 rounded-xl border border-route-docs/60 px-4 py-2 text-center text-[13.5px] text-ink"
      >
        <span>{meta.llm_error ?? 'No language model is configured.'}</span>
        <button
          type="button"
          onClick={() => setModelPickerOpen(true)}
          className="rounded-lg bg-accent px-2.5 py-0.5 text-[12.5px] font-semibold text-accent-ink transition active:scale-[0.97]"
        >
          Choose a model
        </button>
        <button
          type="button"
          disabled={checking}
          onClick={async () => {
            setChecking(true);
            await refreshMeta();
            setChecking(false);
          }}
          className="rounded-lg border border-line bg-raised px-2.5 py-0.5 text-[12.5px] font-semibold transition hover:border-line-strong active:scale-[0.97] disabled:opacity-60"
        >
          {checking ? 'Checking…' : 'Check again'}
        </button>
      </div>
    );
  }
  return null;
}
