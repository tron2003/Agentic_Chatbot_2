import { api } from './api';

/** Only the most recent navigation may commit messages, project scope or errors. */
export class ConversationLoader {
  private current: AbortController | null = null;

  get pending() {
    return this.current !== null;
  }

  cancel() {
    this.current?.abort();
    this.current = null;
  }

  async open(
    id: string,
    onReady: (data: Awaited<ReturnType<typeof api.conversation>>) => void,
    onError: (error: unknown) => void,
  ) {
    this.cancel();
    const controller = new AbortController();
    this.current = controller;
    try {
      const data = await api.conversation(id, controller.signal);
      if (!controller.signal.aborted) onReady(data);
    } catch (error) {
      if (!controller.signal.aborted) onError(error);
    } finally {
      if (this.current === controller) this.current = null;
    }
  }
}
