import { forwardRef, memo, useCallback, useEffect, useImperativeHandle, useRef, useState, type DragEvent, type KeyboardEvent } from 'react';
import { ArrowUp, CircleAlert, CircleCheck, Loader2, Paperclip, Square, Telescope, Upload, X } from 'lucide-react';
import { useChat } from '@/lib/chat-store';
import { ensureJapaneseFont } from '@/lib/fonts';
import { classifyClipboard, isFirefox, readClipboard } from '@/lib/paste';
import type { Attachment } from '@/lib/types';
import { progressLabel, unsupportedReason, UPLOAD_ACCEPT, UPLOAD_TYPES_LABEL, type UploadProgress } from '@/lib/uploads';
import { cn, formatBytes } from '@/lib/utils';

// Ctrl+V with no text box focused goes to the composer that mounted last (there is one on screen at a time).
let composerSeq = 0;
let pasteOwner = 0;
const EDITABLE = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]';

interface Pending {
  key: string;
  name: string;
  status: 'uploading' | 'ok' | 'error';
  doc?: Attachment;
  error?: string;
  /** Indexing stage and percentage while uploading. */
  progress?: UploadProgress;
}

export interface ComposerHandle {
  focus: () => void;
  setText: (text: string) => void;
}

// memo: the composer sits inside the message list's parent, which re-renders on
// every typed frame of an answer. Its props never change, so it can skip those.
export const Composer = memo(
  forwardRef<ComposerHandle, { placeholder?: string; autoFocus?: boolean }>(function Composer(
    { placeholder = 'Ask a question', autoFocus },
    ref,
  ) {
    const { send, stop, streaming, upload, meta, serverDown, toast, awaitingApproval } = useChat();
    const [text, setText] = useState('');
    // Deep research for the next message: plan, search in parallel, write a cited report.
    const [deep, setDeep] = useState(false);
    const deepAvailable = meta?.deep_research ?? meta?.web_search ?? true;
    const [files, setFiles] = useState<Pending[]>([]);
    const [dragging, setDragging] = useState(false);
    const textareaRef = useRef<HTMLTextAreaElement>(null);
    const fileRef = useRef<HTMLInputElement>(null);
    // dragenter/dragleave fire for every child element; count them so the drop
    // highlight doesn't flicker as the pointer crosses the textarea and buttons.
    const dragDepth = useRef(0);
    const maxChars = meta?.limits.max_message_chars ?? 16000;

    const resize = () => {
      const el = textareaRef.current;
      if (!el) return;
      el.style.height = 'auto';
      el.style.height = `${Math.min(el.scrollHeight, 240)}px`;
    };

    useImperativeHandle(ref, () => ({
      focus: () => textareaRef.current?.focus(),
      setText: (t: string) => {
        setText(t);
        requestAnimationFrame(() => {
          resize();
          const el = textareaRef.current;
          if (el) {
            el.focus();
            el.setSelectionRange(t.length, t.length);
          }
        });
      },
    }));

    const maxMb = meta?.limits.max_upload_mb ?? 25;
    const addFiles = useCallback(
      async (picked: File[]) => {
        if (!picked.length) return;
        // Types the library can't read fail straight away too (pasted and dropped files skip the dialog's filter).
        const unsupported = picked.filter((f) => unsupportedReason(f.name));
        if (unsupported.length) {
          setFiles((prev) => [
            ...prev,
            ...unsupported.map((f, i) => ({
              key: `${Date.now()}-type-${i}-${f.name}`,
              name: f.name,
              status: 'error' as const,
              error: unsupportedReason(f.name)!,
            })),
          ]);
          toast(unsupported.length === 1 ? unsupportedReason(unsupported[0].name)! : `${unsupported.length} files aren't a supported type.`, 'error');
        }
        const all = picked.filter((f) => !unsupportedReason(f.name));
        // Files over the server's limit fail straight away, with the reason, instead of uploading for nothing.
        const tooBig = all.filter((f) => f.size > maxMb * 1024 * 1024);
        const list = all.filter((f) => f.size <= maxMb * 1024 * 1024);
        if (tooBig.length) {
          setFiles((prev) => [
            ...prev,
            ...tooBig.map((f, i) => ({
              key: `${Date.now()}-big-${i}-${f.name}`,
              name: f.name,
              status: 'error' as const,
              error: `${f.name} is ${formatBytes(f.size)}; the limit is ${maxMb} MB (MAX_UPLOAD_MB in .env).`,
            })),
          ]);
          tooBig.forEach((f) => toast(`${f.name} is ${formatBytes(f.size)}, over the ${maxMb} MB upload limit.`, 'error'));
        }
        if (!list.length) return;
        const batch: Pending[] = list.map((f, i) => ({ key: `${Date.now()}-${i}-${f.name}`, name: f.name, status: 'uploading' }));
        setFiles((prev) => [...prev, ...batch]);
        const res = await upload(list, (progress) =>
          setFiles((prev) =>
            prev.map((p) => {
              const idx = batch.findIndex((b) => b.key === p.key);
              return idx === -1 || p.status !== 'uploading' ? p : { ...p, progress: progress[idx] };
            }),
          ),
        );
        setFiles((prev) =>
          prev.map((p) => {
            const idx = batch.findIndex((b) => b.key === p.key);
            if (idx === -1) return p;
            const r = res?.results[idx];
            if (r?.status === 'ok' && r.document) return { ...p, status: 'ok', doc: { id: r.document.id, name: r.document.name } };
            return { ...p, status: 'error', error: r?.error ?? 'Upload failed' };
          }),
        );
        textareaRef.current?.focus();
      },
      [upload, maxMb, toast],
    );

    // Ctrl+V: files, screenshots, big tables and long text become attachments; short text pastes as usual
    // (lib/paste.ts). Returns true when it handled the paste, so the browser shouldn't paste too.
    const firefoxNoted = useRef(false);
    const handlePaste = useCallback(
      (data: DataTransfer | null): boolean => {
        const clip = readClipboard(data);
        const decision = classifyClipboard(clip);
        if (decision.kind === 'text') return false;
        if (decision.note) toast(decision.note, 'info');
        if (decision.kind === 'none') return true;
        if (decision.reason === 'table') toast(`Added the pasted table as ${decision.files[0].name}, so you can ask for totals and comparisons.`, 'info');
        if (decision.reason === 'long-text') toast(`Long text added as ${decision.files[0].name}, so the message stays short.`, 'info');
        if (decision.reason === 'files' && clip.files.length === 1 && isFirefox() && !firefoxNoted.current) {
          firefoxNoted.current = true;
          toast('Firefox pastes only the first of several copied files. To add more at once, drop them here or use Attach.', 'info');
        }
        void addFiles(decision.files);
        return true;
      },
      [addFiles, toast],
    );

    // Paste with no text box focused (after clicking an empty part of the page) still reaches the composer.
    const pasteRef = useRef(handlePaste);
    pasteRef.current = handlePaste;
    useEffect(() => {
      const id = ++composerSeq;
      pasteOwner = id;
      const onPaste = (e: ClipboardEvent) => {
        if (pasteOwner !== id || e.defaultPrevented) return;
        const target = e.target instanceof Element ? e.target : null;
        // The message box handles its own paste; other fields, and open dialogs, keep theirs.
        if (target === textareaRef.current || target?.closest(EDITABLE) || document.querySelector('[role="dialog"]')) return;
        if (pasteRef.current(e.clipboardData)) {
          e.preventDefault();
          return;
        }
        const pasted = e.clipboardData?.getData('text/plain') ?? '';
        if (!pasted) return;
        e.preventDefault();
        setText((prev) => (prev ? `${prev}${prev.endsWith('\n') ? '' : '\n'}${pasted}` : pasted));
        requestAnimationFrame(() => {
          resize();
          const el = textareaRef.current;
          el?.focus();
          el?.setSelectionRange(el.value.length, el.value.length);
        });
      };
      document.addEventListener('paste', onPaste);
      return () => {
        document.removeEventListener('paste', onPaste);
        if (pasteOwner === id) pasteOwner = 0;
      };
    }, []);

    const uploading = files.some((f) => f.status === 'uploading');
    const ready = files.filter((f) => f.status === 'ok' && f.doc).map((f) => f.doc!);
    const tooLong = text.length > maxChars;
    const canSend = !!text.trim() && !streaming && !uploading && !tooLong && !serverDown;

    const submit = () => {
      if (!canSend) return;
      const message = text;
      const mode = deep && deepAvailable ? 'deep_research' : 'auto';
      setText('');
      setFiles([]);
      setDeep(false); // one report at a time; switch it on again for the next one
      requestAnimationFrame(resize);
      void send(message, ready, mode);
    };

    const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
        e.preventDefault();
        submit();
      }
    };

    const hasFiles = (e: DragEvent) => e.dataTransfer.types.includes('Files');

    return (
      <div
        onDragEnter={(e) => {
          if (!hasFiles(e)) return;
          e.preventDefault();
          dragDepth.current += 1;
          setDragging(true);
        }}
        onDragOver={(e) => {
          if (hasFiles(e)) e.preventDefault();
        }}
        onDragLeave={() => {
          dragDepth.current = Math.max(0, dragDepth.current - 1);
          if (dragDepth.current === 0) setDragging(false);
        }}
        onDrop={(e) => {
          e.preventDefault();
          dragDepth.current = 0;
          setDragging(false);
          void addFiles(Array.from(e.dataTransfer.files));
        }}
        className={cn(
          'relative rounded-[22px] border border-line-strong/70 bg-raised shadow-lift transition-[border-color,box-shadow] duration-500 focus-within:border-line-strong dark:border-line-strong',
          dragging && 'border-accent ring-4 ring-accent/10',
        )}
      >
        {dragging && (
          <div className="pointer-events-none absolute inset-0 z-(--z-raised) flex items-center justify-center gap-2 rounded-[22px] bg-raised/90 text-[14.5px] font-medium text-accent">
            <Upload className="size-4" /> Drop files to add them to your library
          </div>
        )}

        {files.length > 0 && (
          <ul className="flex flex-wrap gap-2 px-4 pt-3.5" aria-label="Attached files">
            {files.map((f) => (
              <li
                key={f.key}
                title={
                  f.status === 'error'
                    ? f.error
                    : f.status === 'uploading'
                      ? f.progress ? progressLabel(f.progress) : 'Adding to your library…'
                      : 'Added to your library'
                }
                className={cn(
                  'animate-chip-in relative inline-flex max-w-[18rem] items-center gap-1.5 overflow-hidden rounded-control border py-1 pl-2.5 pr-1.5 text-[12.5px] transition-colors duration-300',
                  f.status === 'error' && 'border-danger/45 text-danger',
                  f.status === 'uploading' && 'border-line text-muted',
                  f.status === 'ok' && 'border-line text-ink',
                )}
              >
                {f.status === 'uploading' ? (
                  <Loader2 className="size-3.5 shrink-0 animate-spin [animation-duration:1.6s]" strokeWidth={1.6} />
                ) : f.status === 'ok' ? (
                  <CircleCheck className="size-3.5 shrink-0 text-route-agent" strokeWidth={1.6} />
                ) : (
                  <CircleAlert className="size-3.5 shrink-0" strokeWidth={1.6} />
                )}
                <span className="truncate">{f.name}</span>
                {f.status === 'uploading' && f.progress && f.progress.percent > 0 && (
                  <span className="shrink-0 tabular-nums text-faint">{f.progress.percent}%</span>
                )}
                {f.status === 'uploading' && (
                  <span
                    aria-hidden
                    className="absolute inset-x-0 bottom-0 h-0.5 origin-left bg-route-docs transition-transform duration-700"
                    style={{ transform: `scaleX(${(f.progress?.percent ?? 0) / 100})` }}
                  />
                )}
                <button
                  type="button"
                  onClick={() => setFiles((prev) => prev.filter((p) => p.key !== f.key))}
                  className="rounded-full p-0.5 text-faint transition-colors hover:text-ink"
                  aria-label={`Remove ${f.name}`}
                >
                  <X className="size-3" />
                </button>
              </li>
            ))}
          </ul>
        )}
        {files.some((f) => f.status === 'error') && (
          <ul className="space-y-0.5 px-4 pt-1.5" aria-live="polite">
            {files
              .filter((f) => f.status === 'error')
              .map((f) => (
                <li key={`err-${f.key}`} className="text-[12.5px] leading-snug text-danger">
                  {f.error}
                </li>
              ))}
          </ul>
        )}

        <label htmlFor="composer-input" className="sr-only">
          Message
        </label>
        <textarea
          id="composer-input"
          ref={textareaRef}
          value={text}
          autoFocus={autoFocus}
          rows={1}
          onChange={(e) => {
            setText(e.target.value);
            ensureJapaneseFont(e.target.value);
            resize();
          }}
          onKeyDown={onKeyDown}
          onPaste={(e) => {
            if (handlePaste(e.clipboardData)) e.preventDefault();
          }}
          placeholder={
            serverDown
              ? 'Waiting for the server…'
              : deep
                ? 'What should I research? I’ll plan, search and write a cited report.'
                : awaitingApproval
                  ? 'Approve or decline the action above, or send a new message to skip it'
                  : placeholder
          }
          className="block max-h-60 min-h-[58px] w-full resize-none bg-transparent px-5 pt-4 pb-2 text-[16px] leading-[1.7] text-ink outline-none placeholder:text-faint"
        />

        <div className="flex items-center justify-between gap-2 px-3 pb-3">
          <div className="flex items-center gap-2">
            <input
              ref={fileRef}
              type="file"
              multiple
              accept={UPLOAD_ACCEPT}
              className="hidden"
              onChange={(e) => {
                void addFiles(Array.from(e.target.files ?? []));
                e.target.value = '';
              }}
            />
            <button
              type="button"
              onClick={() => fileRef.current?.click()}
              className={cn(
                'group/attach inline-flex h-9 items-center gap-1.5 rounded-control border px-3.5 text-[13px]',
                'transition-[background-color,border-color,color] duration-300 ease-out',
                'hover:border-line-strong hover:text-ink active:bg-ink/[0.05]',
                uploading ? 'border-line-strong text-ink' : 'border-line text-muted',
              )}
              aria-label="Attach files to your document library"
              title={`Attach files (${UPLOAD_TYPES_LABEL}). They're added to your document library so you can ask about them. You can also drop files here, or paste them, a screenshot or a big table with Ctrl+V.`}
            >
              {uploading ? (
                <Loader2 className="size-4 animate-spin text-route-docs [animation-duration:1.6s]" strokeWidth={1.6} />
              ) : (
                <Paperclip className="size-4 transition-colors duration-300 group-hover/attach:text-route-docs" strokeWidth={1.6} />
              )}
              <span className="hidden sm:inline">{uploading ? 'Uploading…' : 'Attach'}</span>
              {ready.length > 0 && !uploading && (
                <span className="rounded-full bg-route-docs/15 px-1.5 text-[11.5px] font-medium text-route-docs">{ready.length}</span>
              )}
            </button>
            <button
              type="button"
              onClick={() => setDeep((d) => !d)}
              disabled={!deepAvailable}
              aria-pressed={deep}
              className={cn(
                'inline-flex h-9 items-center gap-1.5 rounded-control border px-3.5 text-[13px]',
                'transition-[background-color,border-color,color] duration-300 ease-out',
                'disabled:cursor-not-allowed disabled:opacity-40',
                deep
                  ? 'border-route-agent/55 bg-route-agent/10 text-route-agent'
                  : 'border-line text-muted hover:border-line-strong hover:text-ink',
              )}
              title={
                deepAvailable
                  ? 'Deep research: plans sub-questions, searches them in parallel, checks for gaps and writes a cited report. Takes longer than a normal answer.'
                  : 'Deep research needs web search (TAVILY_API_KEY or the ddgs package) or documents in your library.'
              }
            >
              <Telescope className={cn('size-4', deep && 'text-route-agent')} strokeWidth={1.6} />
              <span className="hidden sm:inline">Deep research</span>
            </button>
            {tooLong && (
              <span className="text-[12px] text-danger">
                {text.length.toLocaleString()} / {maxChars.toLocaleString()} characters
              </span>
            )}
          </div>

          {streaming ? (
            <button
              type="button"
              onClick={stop}
              className="inline-flex size-[42px] items-center justify-center rounded-full border border-line-strong text-ink transition-colors duration-300 hover:bg-ink/[0.05]"
              aria-label="Stop generating"
              title="Stop generating (Esc)"
            >
              <Square className="size-3.5 fill-current" />
            </button>
          ) : (
            <button
              type="button"
              onClick={submit}
              disabled={!canSend}
              className="inline-flex size-[42px] items-center justify-center rounded-full bg-ink text-bg transition-opacity duration-300 hover:opacity-85 disabled:opacity-25"
              aria-label="Send message"
              title="Send (Enter). Shift + Enter adds a new line."
            >
              {uploading ? <Loader2 className="size-4 animate-spin" /> : <ArrowUp className="size-[18px]" strokeWidth={2.5} />}
            </button>
          )}
        </div>
      </div>
    );
  }),
);
