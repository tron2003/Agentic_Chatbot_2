/**
 * The answer renderer, loaded on demand.
 *
 * react-markdown, remark/rehype, highlight.js and KaTeX (with its stylesheet)
 * are ~600 KB together, and the home page, landing and sign-in pages don't
 * need them. They download in the background once the app is idle
 * (preloadMarkdown, called from App), so by the time an answer arrives the
 * chunk is normally ready; if not, the text shows as plain text for a moment.
 */
import { lazy, memo, Suspense } from 'react';

const load = () => import('./Markdown');
const Markdown = lazy(() => load().then((m) => ({ default: m.Markdown })));

let preloaded = false;

export function preloadMarkdown(): void {
  if (preloaded) return;
  preloaded = true;
  const start = () => void load().catch(() => (preloaded = false));
  const idle = (window as Window & { requestIdleCallback?: (cb: () => void, o?: { timeout: number }) => number })
    .requestIdleCallback;
  if (idle) idle(start, { timeout: 2500 });
  else window.setTimeout(start, 600);
}

export const LazyMarkdown = memo(function LazyMarkdown({ text, streaming }: { text: string; streaming?: boolean }) {
  return (
    <Suspense
      fallback={
        <div className="prose-answer">
          <p className="whitespace-pre-wrap break-words">{text}</p>
        </div>
      }
    >
      <Markdown text={text} streaming={streaming} />
    </Suspense>
  );
});
