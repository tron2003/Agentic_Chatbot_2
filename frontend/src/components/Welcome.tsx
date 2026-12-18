import { useEffect, useMemo, useRef, useState } from 'react';
import { motion, useReducedMotion } from 'motion/react';
import { Composer, type ComposerHandle } from './Composer';
import { ROUTE_VAR } from './ui/Marks';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { useChat } from '@/lib/chat-store';
import type { MemoryItem, Route } from '@/lib/types';
import { APP_NAME_FALLBACK, greeting, nameFromMemories } from '@/lib/utils';

const SHEET = /\.(xlsx|xlsm|xls|csv|tsv)$/i;

/**
 * Home: only what starts a conversation. The greeting (with the name the assistant
 * remembers), the composer, three suggestions from the user's own files, and a
 * "Continue" line back to the last two chats. Everything else (library, memory,
 * connections, settings) lives in the account menu at the foot of the sidebar.
 */
export function Welcome({ onOpenLibrary }: { onOpenLibrary: () => void }) {
  // scopedDocuments here = the general library (files outside projects), which is what a chat from home can read.
  const { meta, scopedDocuments: documents, conversations, send, open } = useChat();
  const composer = useRef<ComposerHandle>(null);
  const reduced = useReducedMotion();
  const [memories, setMemories] = useState<MemoryItem[] | null>(null);
  const app = meta?.app_name ?? APP_NAME_FALLBACK;
  const memoryOn = meta?.memory?.long_term !== 'off';
  const now = useMemo(() => new Date(), []);

  useEffect(() => {
    if (!meta || !memoryOn) return;
    let live = true;
    api.memories().then(
      (m) => live && setMemories(m.items),
      () => live && setMemories([]),
    );
    return () => {
      live = false;
    };
  }, [meta, memoryOn]);

  const { user } = useAuth();
  // The name it learned in chat comes first; a new account falls back to the name it signed up with.
  const name = useMemo(
    () => nameFromMemories(memories ?? []) ?? (user?.name ? user.name.split(/\s+/)[0] : null),
    [memories, user?.name],
  );
  const recent = conversations.filter((c) => !c.project_id).slice(0, 2);
  const web = meta?.web_search ?? false;

  // Suggestions from what the user actually has: their files and their sheets.
  const suggestions = useMemo(() => {
    const sheet = documents.find((d) => SHEET.test(d.name));
    const file = documents.find((d) => !SHEET.test(d.name));
    const out: { route: Route; text: string; action?: () => void }[] = [];
    if (sheet) out.push({ route: 'agent', text: `What are the totals in ${sheet.name}?` });
    if (file) out.push({ route: 'rag', text: `Summarize the key points of ${file.name}` });
    if (!documents.length) out.push({ route: 'rag', text: 'Add a document, then ask about it', action: onOpenLibrary });
    out.push(
      web
        ? { route: 'agent', text: 'Research the latest LangGraph release and what changed' }
        : { route: 'agent', text: 'How many days are left until 1 January 2027?' },
    );
    if (out.length < 3) out.push({ route: 'chat', text: 'Explain the difference between RAG and fine-tuning' });
    return out.slice(0, 3);
  }, [documents, web, onOpenLibrary]);

  const enter = (delay: number) =>
    reduced ? {} : { initial: { opacity: 0, y: 6 }, animate: { opacity: 1, y: 0 }, transition: { duration: 0.8, delay, ease: [0.2, 0.7, 0.2, 1] as const } };

  return (
    <div className="mx-auto flex min-h-full w-full max-w-[780px] flex-col justify-center px-5 pb-16 pt-24 sm:px-10">
      <motion.h1
        {...enter(0)}
        className="font-display text-[clamp(2rem,4.4vw,3.2rem)] font-semibold leading-[1.1] text-ink text-balance"
      >
        {greeting(now)}
        {name ? `, ${name}.` : '.'}
      </motion.h1>

      <motion.div {...enter(0.1)} className="mt-7">
        <Composer ref={composer} autoFocus placeholder={`Message ${app}, or drop or paste a file`} />
        <ul className="mt-3.5 flex flex-wrap gap-2" aria-label="Suggestions">
          {suggestions.map((s) => (
            <li key={s.text}>
              <button
                type="button"
                onClick={() => (s.action ? s.action() : void send(s.text))}
                className="inline-flex max-w-full items-center gap-2 rounded-control border border-line bg-raised py-1.5 pl-3 pr-3.5 text-[13.5px] text-ink transition-colors duration-300 hover:border-line-strong"
              >
                <span className="size-1.5 shrink-0 rounded-full" style={{ background: ROUTE_VAR[s.route] }} aria-hidden />
                <span className="truncate">{s.text}</span>
              </button>
            </li>
          ))}
        </ul>
      </motion.div>

      {recent.length > 0 && (
        <motion.nav {...enter(0.2)} aria-label="Continue a recent chat" className="mt-7 flex flex-wrap items-center gap-x-5 gap-y-2 text-[14px]">
          <span className="text-faint">Continue:</span>
          {recent.map((c) => {
            const route = (c.last_route ?? null) as Route | null;
            return (
              <button
                key={c.id}
                type="button"
                onClick={() => void open(c.id)}
                className="inline-flex min-h-[32px] max-w-full items-center gap-2 text-muted transition-colors hover:text-ink"
              >
                <span className="h-[2px] w-3.5 shrink-0 rounded-full" style={{ background: route ? ROUTE_VAR[route] : 'var(--line-strong)' }} aria-hidden />
                <span className="truncate underline decoration-line-strong underline-offset-4">{c.title}</span>
              </button>
            );
          })}
        </motion.nav>
      )}
    </div>
  );
}
