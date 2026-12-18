import { describe, expect, it } from 'vitest';
import type { UploadJob, UploadJobsResponse } from './types';
import { extensionOf, progressLabel, sendTimeoutFor, unsupportedReason, uploadWithProgress, type UploadProgress } from './uploads';

describe('supported file types', () => {
  it('accepts the new formats and refuses others with a reason, before uploading', () => {
    for (const name of ['deck.PPTX', 'notes.odt', 'Screenshot 2026-12-17 16.40.05.png', 'mail.eml', 'book.epub', 'old.rtf']) {
      expect(unsupportedReason(name)).toBeNull();
    }
    expect(unsupportedReason('setup.exe')).toMatch(/^setup\.exe: \.exe files aren't supported\. You can add PDF, Word/);
    expect(unsupportedReason('Makefile')).toMatch(/files without an extension aren't supported/);
    expect(extensionOf('archive.tar.GZ')).toBe('.gz');
  });
});

const job = (id: string, patch: Partial<UploadJob> = {}): UploadJob => ({
  id, name: `${id}.pdf`, size_bytes: 10, status: 'queued', done: 0, total: 0, percent: 0, created_at: 0, updated_at: 0, ...patch,
});

/** A fake clock: sleep() moves time forward instead of waiting. */
function clock() {
  let t = 0;
  return { now: () => t, sleep: async (ms: number) => { t += ms; } };
}

describe('uploadWithProgress', () => {
  it('polls until every job finishes and reports progress per file', async () => {
    const polls: UploadJobsResponse[] = [
      { jobs: [job('a', { status: 'embedding', done: 4, total: 8, percent: 52 }), job('b')], missing: [] },
      { jobs: [job('a', { status: 'done', done: 8, total: 8, percent: 100, document: { id: 'd1', name: 'a.pdf', file_type: '.pdf', size_bytes: 10, chunks: 8, created_at: '' } }), job('b', { status: 'error', error: 'No text' })], missing: [] },
    ];
    const seen: UploadProgress[][] = [];
    const res = await uploadWithProgress(['a.pdf', 'b.pdf'], {
      start: async () => ({ jobs: [job('a'), job('b')], missing: [] }),
      poll: async () => polls.shift()!,
      onProgress: (p) => seen.push(p),
      sendTimeoutMs: 1000,
      ...clock(),
    });
    expect(seen[0].map((p) => p.status)).toEqual(['sending', 'sending']);
    expect(seen.some((p) => p[0].status === 'embedding' && p[0].percent === 52)).toBe(true);
    expect(res.documents_added).toBe(1);
    expect(res.chunks_added).toBe(8);
    expect(res.results[1]).toEqual({ name: 'b.pdf', status: 'error', error: 'No text' });
  });

  it('passes on the warning for a file that looks like it carries injected instructions', async () => {
    const warning = 'notes.md tells the model to ignore its instructions (1 of 3 passages).';
    const res = await uploadWithProgress(['notes.md'], {
      start: async () => ({ jobs: [job('a', { status: 'done', percent: 100, warning })], missing: [] }),
      poll: async () => ({ jobs: [], missing: [] }),
      sendTimeoutMs: 1000,
      ...clock(),
    });
    expect(res.results[0]).toMatchObject({ status: 'ok', warning });
    expect(res.documents_added).toBe(1); // a warning never stops the upload
  });

  it('gives up on a job that stops changing', async () => {
    const res = await uploadWithProgress(['a.pdf'], {
      start: async () => ({ jobs: [job('a', { status: 'embedding', done: 1, total: 9 })], missing: [] }),
      poll: async () => ({ jobs: [job('a', { status: 'embedding', done: 1, total: 9 })], missing: [] }),
      sendTimeoutMs: 1000,
      stallTimeoutMs: 5000,
      intervalMs: 1000,
      ...clock(),
    });
    expect(res.results[0].status).toBe('error');
    expect(res.results[0].error).toMatch(/no progress/);
  });

  it('reports jobs the server forgot after a restart', async () => {
    const res = await uploadWithProgress(['a.pdf'], {
      start: async () => ({ jobs: [job('a')], missing: [] }),
      poll: async () => ({ jobs: [], missing: ['a'] }),
      sendTimeoutMs: 1000,
      ...clock(),
    });
    expect(res.results[0].error).toMatch(/server restarted/);
  });

  it('stops sending after the time limit', async () => {
    const start = (signal: AbortSignal) =>
      new Promise<UploadJobsResponse>((_, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
    await expect(uploadWithProgress(['a.pdf'], { start, poll: async () => ({ jobs: [], missing: [] }), sendTimeoutMs: 10 }))
      .rejects.toThrow(/took longer than/);
  });
});

describe('upload helpers', () => {
  it('scales the send time limit with size and labels each stage', () => {
    expect(sendTimeoutFor([{ size: 0 }])).toBe(60_000);
    expect(sendTimeoutFor([{ size: 2 * 1024 * 1024 }])).toBe(90_000);
    expect(progressLabel({ status: 'embedding', percent: 40, done: 3, total: 8 })).toBe('Indexing 3/8 passages · 40%');
    expect(progressLabel({ status: 'queued', percent: 0, done: 0, total: 0 })).toMatch(/Waiting/);
  });
});
