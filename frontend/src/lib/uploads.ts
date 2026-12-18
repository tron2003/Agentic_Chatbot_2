import type { UploadJob, UploadJobsResponse, UploadResponse } from './types';

/**
 * File types the document library accepts. Keep in step with SUPPORTED_EXTENSIONS
 * in src/agentic_chatbot/utils/document_loader.py: the server rejects anything else
 * (tests/test_formats_and_images.py fails if the two lists differ).
 *
 * Documents come first because Windows shows this list in the file dialog's
 * "Custom Files" filter, and files not in it are hidden from the dialog.
 */
export const UPLOAD_ACCEPT = [
  '.pdf', '.docx', '.xlsx', '.xlsm', '.xls', '.pptx', '.odt', '.ods', '.odp', '.rtf', '.epub', '.eml',
  '.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp',
  '.csv', '.tsv', '.txt', '.md', '.markdown', '.rst', '.json', '.jsonl', '.xml',
  '.yaml', '.yml', '.toml', '.ini', '.cfg', '.log', '.sql', '.html', '.htm', '.css',
  '.py', '.js', '.ts', '.jsx', '.tsx', '.java', '.go', '.rs', '.c', '.cpp', '.h', '.hpp',
  '.rb', '.php', '.sh', '.bat', '.ps1', '.r', '.kt', '.swift', '.scala',
].join(',');

export const UPLOAD_TYPES_LABEL =
  'PDF, Word, Excel, PowerPoint, OpenDocument, RTF, e-books, email, images, HTML, CSV, text, Markdown, JSON and code';

const ACCEPTED = new Set(UPLOAD_ACCEPT.split(','));

/** The file's extension, lower case with the dot (".pdf"), or "" when it has none. */
export function extensionOf(name: string): string {
  const match = /\.[^.\\/]+$/.exec(name);
  return match ? match[0].toLowerCase() : '';
}

/** Why the library can't take this file, or null when it can. Checked before uploading, so the chip says why at once. */
export function unsupportedReason(name: string): string | null {
  const ext = extensionOf(name);
  if (ACCEPTED.has(ext)) return null;
  return `${name}: ${ext ? `${ext} files aren't` : "files without an extension aren't"} supported. You can add ${UPLOAD_TYPES_LABEL}.`;
}

// ── uploads with progress ─────────────────────────────────────────────────────

/** What a file chip shows while its file is indexed. */
export interface UploadProgress {
  status: UploadJob['status'] | 'sending';
  percent: number;
  done: number;
  total: number;
  error?: string | null;
}

export interface UploadDeps {
  start: (signal: AbortSignal) => Promise<UploadJobsResponse>;
  poll: (ids: string[]) => Promise<UploadJobsResponse>;
  /** Called with each file's progress, in the order the files were given. */
  onProgress?: (progress: UploadProgress[]) => void;
  sleep?: (ms: number) => Promise<void>;
  now?: () => number;
  /** How long sending the files may take before giving up (the server answers as soon as they're saved). */
  sendTimeoutMs: number;
  /** A file whose job reports no change for this long is given up on (the server has its own per-batch limits). */
  stallTimeoutMs?: number;
  intervalMs?: number;
}

/** Time allowed to send the files: 60 s plus 15 s per MB (a slow connection still gets through). */
export function sendTimeoutFor(files: { size: number }[]): number {
  const mb = files.reduce((n, f) => n + f.size, 0) / (1024 * 1024);
  return Math.round(60_000 + mb * 15_000);
}

export function progressLabel(p: UploadProgress): string {
  switch (p.status) {
    case 'sending':
      return 'Sending…';
    case 'queued':
      return 'Waiting for the previous file…';
    case 'parsing':
      return 'Reading the file…';
    case 'embedding':
      return p.total ? `Indexing ${p.done}/${p.total} passages · ${p.percent}%` : 'Indexing…';
    case 'saving':
      return 'Saving…';
    case 'done':
      return 'Added to your library';
    default:
      return p.error ?? 'Upload failed';
  }
}

const TERMINAL = new Set(['done', 'error']);
const fromJob = (j: UploadJob): UploadProgress => ({
  status: j.status, percent: j.percent, done: j.done, total: j.total, error: j.error,
});

/**
 * Send files, then poll their indexing jobs until each one is done or failed.
 * Never hangs: sending has a time limit, a job that stops changing is given up
 * on, and a job the server no longer knows (it restarted) is reported as such.
 * Resolves to the same shape as the old one-shot upload.
 */
export async function uploadWithProgress(names: string[], deps: UploadDeps): Promise<UploadResponse> {
  const sleep = deps.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const now = deps.now ?? (() => Date.now());
  const stallMs = deps.stallTimeoutMs ?? 5 * 60_000;
  const interval = deps.intervalMs ?? 700;
  const progress: UploadProgress[] = names.map(() => ({ status: 'sending', percent: 0, done: 0, total: 0 }));
  const emit = () => deps.onProgress?.(progress.map((p) => ({ ...p })));
  emit();

  const controller = new AbortController();
  const timer = setTimeout(
    () => controller.abort(new Error(`Sending the files took longer than ${Math.round(deps.sendTimeoutMs / 1000)} s. Check the connection and try again.`)),
    deps.sendTimeoutMs,
  );
  let jobs: UploadJob[];
  try {
    jobs = (await deps.start(controller.signal)).jobs;
  } finally {
    clearTimeout(timer);
  }

  const latest = new Map<string, UploadJob>(jobs.map((j) => [j.id, j]));
  const changedAt = new Map<string, number>(jobs.map((j) => [j.id, now()]));
  const signature = (j: UploadJob) => `${j.status}:${j.done}:${j.total}`;
  const sync = () => {
    jobs.forEach((j, i) => {
      const cur = latest.get(j.id);
      if (cur && i < progress.length) progress[i] = fromJob(cur);
    });
    emit();
  };
  sync();

  while (jobs.some((j) => !TERMINAL.has(latest.get(j.id)!.status))) {
    await sleep(interval);
    const open = jobs.map((j) => latest.get(j.id)!).filter((j) => !TERMINAL.has(j.status));
    let res: UploadJobsResponse;
    try {
      res = await deps.poll(open.map((j) => j.id));
    } catch {
      res = { jobs: [], missing: [] }; // a failed poll is retried; the stall limit still applies
    }
    for (const j of res.jobs) {
      const before = latest.get(j.id);
      if (!before || signature(before) !== signature(j)) changedAt.set(j.id, now());
      latest.set(j.id, j);
    }
    for (const id of res.missing) {
      const j = latest.get(id)!;
      latest.set(id, { ...j, status: 'error', error: `The server restarted before ${j.name} was indexed. Add it again.` });
    }
    for (const j of open) {
      const cur = latest.get(j.id)!;
      if (!TERMINAL.has(cur.status) && now() - (changedAt.get(j.id) ?? now()) > stallMs) {
        latest.set(j.id, {
          ...cur,
          status: 'error',
          error: `${cur.name} made no progress for ${Math.round(stallMs / 60_000)} minutes. The embedding model may be stuck: restart Ollama and try again.`,
        });
      }
    }
    sync();
  }

  const results = jobs.map((j) => {
    const cur = latest.get(j.id)!;
    return cur.status === 'done'
      ? { name: cur.name, status: 'ok' as const, document: cur.document ?? null, ...(cur.warning ? { warning: cur.warning } : {}) }
      : { name: cur.name, status: 'error' as const, error: cur.error ?? `Couldn't add ${cur.name}.` };
  });
  return {
    results,
    documents_added: results.filter((r) => r.status === 'ok').length,
    chunks_added: results.reduce((n, r) => n + (r.status === 'ok' ? (r.document?.chunks ?? 0) : 0), 0),
  };
}
