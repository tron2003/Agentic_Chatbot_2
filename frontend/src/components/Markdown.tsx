import { memo, useState, type ReactNode } from 'react';
import ReactMarkdown, { type Components, type Options } from 'react-markdown';
import rehypeHighlight from 'rehype-highlight';
import rehypeKatex from 'rehype-katex';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import { Check, Copy, ImageOff } from 'lucide-react';
// KaTeX's stylesheet travels with this (lazily loaded) module instead of the main CSS.
import 'katex/dist/katex.min.css';
import { ensureJapaneseFont } from '@/lib/fonts';
import { normalizeMath, rehypeCaret, splitBlocks } from '@/lib/markdown-stream';
import { currentOrigin, isOpenableUrl, isSafeImageSrc } from '@/lib/safe-media';
import { hostname } from '@/lib/utils';

function textOf(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (node && typeof node === 'object' && 'props' in node) {
    return textOf((node as { props: { children?: ReactNode } }).props.children);
  }
  return '';
}

function CodeBlock({ children, language }: { children: ReactNode; language?: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(textOf(children).replace(/\n$/, ''));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      /* clipboard blocked */
    }
  };
  return (
    <div className="group/code relative overflow-hidden rounded-2xl border border-line bg-code">
      <div className="flex items-center justify-between border-b border-line/80 px-4 py-1.5 text-[12px] text-faint">
        <span className="font-mono">{language || 'text'}</span>
        <button
          type="button"
          onClick={copy}
          className="inline-flex items-center gap-1.5 rounded-md px-1.5 py-0.5 text-muted transition-colors hover:text-ink"
          aria-label={copied ? 'Copied' : 'Copy code'}
        >
          {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <pre className="scroll-quiet overflow-x-auto px-4 py-3.5 font-mono text-[13.5px] leading-[1.65]">{children}</pre>
    </div>
  );
}

const components: Components = {
  pre({ children }) {
    const child = Array.isArray(children) ? children[0] : children;
    const className: string = (child as { props?: { className?: string } })?.props?.className ?? '';
    const language = /language-([\w-]+)/.exec(className)?.[1];
    return <CodeBlock language={language}>{children}</CodeBlock>;
  },
  a({ href, children }) {
    // The title shows the full address on hover, so a link's real destination is never hidden behind its text.
    return (
      <a href={href} title={href} target="_blank" rel="noopener noreferrer">
        {children}
      </a>
    );
  },
  img({ src, alt }) {
    // Pictures from other sites don't load by themselves (lib/safe-media.ts): an injected instruction could
    // otherwise make the answer leak data through an image address, with no click.
    const url = typeof src === 'string' ? src : '';
    if (isSafeImageSrc(url, currentOrigin())) return <img src={url} alt={alt ?? ''} loading="lazy" />;
    const label = alt?.trim() || 'Image';
    if (!isOpenableUrl(url)) return <span className="text-muted">[{label}]</span>;
    return (
      <a
        href={url}
        title={url}
        target="_blank"
        rel="noopener noreferrer"
        className="inline-flex items-center gap-1 rounded-md border border-line px-1.5 py-0.5 text-[13px] text-muted no-underline hover:text-ink"
      >
        <ImageOff className="size-3.5 shrink-0" aria-hidden />
        <span>
          {label} · {hostname(url)} (not loaded)
        </span>
      </a>
    );
  },
  table({ children }) {
    return <table className="scroll-quiet">{children}</table>;
  },
};

// Plugin lists are module constants so react-markdown sees the same arrays every render.
// Single $ never starts maths, so prices in answers stay text; $$ … $$ (and \[ \], \( \)) render with KaTeX.
const REMARK: Options['remarkPlugins'] = [remarkGfm, [remarkMath, { singleDollarTextMath: false }]];
const KATEX = [rehypeKatex, { throwOnError: false, strict: 'ignore', output: 'html' }] as const;
const HIGHLIGHT: Options['rehypePlugins'] = [KATEX as never, [rehypeHighlight, { detect: true, ignoreMissing: true }]];
const CARET: Options['rehypePlugins'] = [KATEX as never, rehypeCaret];
const NONE: Options['rehypePlugins'] = [KATEX as never];

/**
 * One finished chunk of a streaming answer. Memoised on its text, so once a
 * paragraph or list is complete it is never parsed or rendered again while the
 * rest of the answer is still being typed.
 */
const Block = memo(function Block({ text, caret }: { text: string; caret: boolean }) {
  return (
    <ReactMarkdown remarkPlugins={REMARK} rehypePlugins={caret ? CARET : NONE} components={components} skipHtml>
      {text}
    </ReactMarkdown>
  );
});

export const Markdown = memo(function Markdown({ text, streaming }: { text: string; streaming?: boolean }) {
  ensureJapaneseFont(text);
  if (!streaming) {
    return (
      <div className="prose-answer">
        <ReactMarkdown remarkPlugins={REMARK} rehypePlugins={HIGHLIGHT} components={components} skipHtml>
          {normalizeMath(text)}
        </ReactMarkdown>
      </div>
    );
  }
  // While streaming, only the last block changes; react-markdown renders no
  // wrapper element, so the blocks are still direct children of .prose-answer.
  const blocks = splitBlocks(normalizeMath(text));
  return (
    <div className="prose-answer">
      {blocks.map((block, i) => (
        <Block key={i} text={block} caret={i === blocks.length - 1} />
      ))}
    </div>
  );
});
