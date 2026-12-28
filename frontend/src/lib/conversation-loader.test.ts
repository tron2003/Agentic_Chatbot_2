import { afterEach, expect, it, vi } from 'vitest';
import { ConversationLoader } from './conversation-loader';

afterEach(() => vi.unstubAllGlobals());

function setup() {
  const loader = new ConversationLoader();
  const ready = vi.fn();
  const error = vi.fn();
  const requests: { signal: AbortSignal; finish: (status?: number) => void }[] = [];
  // Simulate a response already in transit when its request is cancelled.
  vi.stubGlobal('fetch', vi.fn((_url: string, { signal }: RequestInit) => new Promise<Response>((resolve) => {
    const project_id = 'project-' + requests.length;
    requests.push({
      signal: signal!,
      finish: (status = 200) => resolve(Response.json({ conversation: { project_id }, messages: [] }, { status })),
    });
  })));
  return { loader, ready, error, requests, open: (id: string) => loader.open(id, ready, error) };
}

it('ignores an older success even when reopening the same conversation', async () => {
  const { loader, ready, requests, open } = setup();
  const first = open('a');
  const second = open('a');
  expect(requests[0].signal.aborted).toBe(true);
  requests[0].finish();
  await first;
  expect(ready).not.toHaveBeenCalled();
  expect(loader.pending).toBe(true);
  requests[1].finish();
  await second;
  expect(ready.mock.calls[0][0].conversation.project_id).toBe('project-1');
  expect(loader.pending).toBe(false);
});

it('does not let a late 404 close the new conversation', async () => {
  const { ready, error, requests, open } = setup();
  const first = open('a');
  const second = open('b');
  requests[1].finish();
  await second;
  requests[0].finish(404);
  await first;
  expect(ready).toHaveBeenCalledOnce();
  expect(error).not.toHaveBeenCalled();
});

it('drops the pending response when leaving for a project or new chat', async () => {
  const { loader, ready, error, requests, open } = setup();
  const load = open('a');
  loader.cancel();
  requests[0].finish();
  await load;
  expect(loader.pending).toBe(false);
  expect(ready).not.toHaveBeenCalled();
  expect(error).not.toHaveBeenCalled();
});

it('reports a current failure and releases the loading state', async () => {
  const { loader, ready, error, requests, open } = setup();
  const load = open('a');
  requests[0].finish(404);
  await load;
  expect(loader.pending).toBe(false);
  expect(ready).not.toHaveBeenCalled();
  expect(error).toHaveBeenCalledOnce();
});
