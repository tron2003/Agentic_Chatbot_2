/**
 * The public landing page (design A, "Ensō"): what Reittiä does, for people who
 * aren't signed in. Follows the visitor's theme: Washi by day, Tsukimi by night.
 */
import type { MouseEvent, ReactNode } from 'react';
import { ApprovalSign, Logo } from '@/components/ui/Marks';
import { pathFor, type PublicView } from '@/lib/auth';
import { APP_NAME_FALLBACK } from '@/lib/utils';

function NavLink({ view, onNavigate, className, children }: {
  view: PublicView;
  onNavigate: (v: PublicView) => void;
  className?: string;
  children: ReactNode;
}) {
  const click = (e: MouseEvent) => {
    e.preventDefault();
    onNavigate(view);
  };
  return (
    <a href={pathFor(view)} onClick={click} className={className}>
      {children}
    </a>
  );
}

const ROUTES = [
  {
    color: 'var(--route-chat)',
    title: 'Chat',
    text: 'Everyday questions, answered directly. It remembers your name, preferences and projects, and you can see and delete what it remembers.',
  },
  {
    color: 'var(--route-docs)',
    title: 'Your documents',
    text: 'Add PDFs, Word, Excel, CSV and Markdown. Answers cite the passage and page they came from, and calculations on your sheets are done exactly, not guessed.',
  },
  {
    color: 'var(--route-agent)',
    title: 'Deep research',
    text: 'Big questions are split into parts, searched in parallel and written up as a report with linked sources. Export it as a PDF.',
  },
];

const FEATURES = [
  { title: 'Projects', text: 'Group chats with their own files and instructions.' },
  { title: 'Memory you control', text: 'See everything it remembers about you, and remove any of it.' },
  { title: 'Connections', text: 'Add MCP servers to give it more tools, each with its own permissions.' },
  { title: 'Day and night', text: 'Washi paper by day, moonlit indigo by night. It follows your system.' },
];

const primary =
  'inline-flex h-12 items-center rounded-control bg-signal px-7 text-[16px] font-medium text-signal-ink transition-opacity hover:opacity-90';
const secondary =
  'inline-flex h-12 items-center rounded-control border border-line px-7 text-[16px] text-ink transition-colors hover:border-ink/50';

export function Landing({ onNavigate }: { onNavigate: (view: PublicView) => void }) {
  const name = APP_NAME_FALLBACK;
  return (
    <div className="scroll-quiet relative h-full overflow-y-auto overflow-x-hidden">
      <div
        aria-hidden
        className="pointer-events-none absolute -right-40 -top-44 hidden size-[520px] rounded-full dark:block"
        style={{ background: 'radial-gradient(circle, rgba(230,223,208,.16), rgba(230,223,208,0) 65%)' }}
      />
      <header className="relative mx-auto flex max-w-[1200px] flex-wrap items-center justify-between gap-4 px-6 py-7 sm:px-8">
        <a href="/" className="flex items-center gap-3">
          <Logo className="size-[30px]" />
          <span className="font-display text-[24px] font-semibold">{name}</span>
        </a>
        <nav aria-label="Main" className="flex flex-wrap items-center gap-5 text-[15px] sm:gap-7">
          <a href="#routes" className="hidden hover:text-signal sm:inline">How it works</a>
          <a href="#ask" className="hidden hover:text-signal sm:inline">Approvals</a>
          <NavLink view="signin" onNavigate={onNavigate} className="hover:text-signal">Sign in</NavLink>
          <NavLink view="signup" onNavigate={onNavigate} className="rounded-control border border-ink px-5 py-2.5 hover:text-signal">
            Create account
          </NavLink>
        </nav>
      </header>

      <main>
        <section className="relative mx-auto flex max-w-[900px] flex-col items-center gap-7 px-6 pb-24 pt-16 text-center sm:px-8">
          <svg viewBox="0 0 160 160" className="size-[148px] dark:hidden" aria-hidden>
            <path
              d="M128 52 C118 26 88 14 62 22 C30 32 16 68 28 100 C40 130 78 146 108 132 C124 124 134 110 136 96"
              fill="none" stroke="currentColor" strokeWidth="9" strokeLinecap="round" opacity=".88"
            />
            <circle cx="138" cy="40" r="6" fill="var(--signal)" />
          </svg>
          <svg viewBox="0 0 160 160" className="hidden size-[148px] dark:block" aria-hidden>
            <path d="M104 24 A60 60 0 1 0 140 104 A48 48 0 1 1 104 24Z" fill="#e6dfd0" opacity=".9" />
            <circle cx="136" cy="36" r="5" fill="var(--signal)" />
          </svg>
          <h1 className="font-display text-[clamp(2.5rem,6vw,4.25rem)] font-semibold leading-[1.15] text-balance">
            A calm assistant that knows where to look.
          </h1>
          <p className="max-w-[620px] text-[19px] leading-[1.8] text-muted">
            {name} picks the route for every question: a direct answer, your own documents with the passages it used,
            or Deep research across the web. Nothing is changed or sent without your OK.
          </p>
          <div className="mt-2 flex flex-wrap justify-center gap-3.5">
            <NavLink view="signup" onNavigate={onNavigate} className={primary}>Create your account</NavLink>
            <NavLink view="signin" onNavigate={onNavigate} className={secondary}>Sign in</NavLink>
          </div>
          <p className="text-[14px] text-muted">Sign up with your email address.</p>
        </section>

        <section id="routes" className="sheet border-y border-line px-6 py-24 sm:px-8">
          <div className="mx-auto max-w-[1100px]">
            <h2 className="text-center font-display text-[38px] font-semibold">One question, three routes</h2>
            <p className="mx-auto mt-3.5 max-w-[560px] text-center text-[17px] text-muted">
              You just ask. {name} shows which route it took and why, above every answer.
            </p>
            <div className="mt-16 grid gap-12 md:grid-cols-3">
              {ROUTES.map((r) => (
                <div key={r.title} className="flex flex-col gap-3.5">
                  <span aria-hidden className="block h-[5px] w-11 rounded-full" style={{ background: r.color }} />
                  <h3 className="font-display text-[24px] font-semibold">{r.title}</h3>
                  <p className="leading-[1.8] text-muted">{r.text}</p>
                </div>
              ))}
            </div>
          </div>
        </section>

        <section id="ask" className="mx-auto flex max-w-[1100px] flex-wrap items-center gap-16 px-6 py-[104px] sm:px-8">
          <div className="flex min-w-[min(380px,100%)] flex-1 flex-col gap-4">
            <h2 className="font-display text-[38px] font-semibold">It asks before it acts.</h2>
            <p className="text-[17px] leading-[1.85] text-muted">
              When an answer needs to write a file or use one of your connected apps, {name} stops and shows exactly
              what it will do. Approve, or decline. Sending a new message declines too.
            </p>
          </div>
          <div className="flex min-w-[min(420px,100%)] flex-1 flex-col gap-4 rounded-2xl border border-signal-line bg-signal-surface p-7">
            <div className="flex items-center gap-4">
              <ApprovalSign />
              <div>
                <p className="font-display text-[20px] font-semibold">Waiting for your OK</p>
                <p className="text-[14px] text-muted">Nothing happens until you decide.</p>
              </div>
            </div>
            <div className="rounded-xl bg-ink/[0.04] px-4 py-3.5 text-[14px] leading-[1.7] dark:bg-black/25">
              <span className="font-medium">Write file</span> <span className="text-muted">notes/consistent-hashing.md</span>
            </div>
            <div className="flex gap-2.5" aria-hidden>
              <span className="rounded-control bg-signal px-5 py-2.5 text-[15px] text-signal-ink">Approve</span>
              <span className="rounded-control border border-line px-5 py-2.5 text-[15px]">Decline</span>
            </div>
          </div>
        </section>

        <section className="sheet border-y border-line px-6 py-[88px] sm:px-8">
          <div className="mx-auto grid max-w-[1100px] gap-9 sm:grid-cols-2 lg:grid-cols-4">
            {FEATURES.map((f) => (
              <div key={f.title}>
                <h3 className="font-display text-[20px] font-semibold">{f.title}</h3>
                <p className="mt-2.5 leading-[1.75] text-muted">{f.text}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="mx-auto flex max-w-[760px] flex-col items-center gap-5 px-6 py-28 text-center sm:px-8">
          <h2 className="font-display text-[44px] font-semibold">Start with one question.</h2>
          <NavLink view="signup" onNavigate={onNavigate} className={primary}>Create your account</NavLink>
        </section>
      </main>

      <footer className="border-t border-line px-6 py-7 sm:px-8">
        <div className="mx-auto flex max-w-[1200px] flex-wrap justify-between gap-4 text-[14px] text-muted">
          <span>{name} · Answers can be wrong. Check the sources for anything important.</span>
          <span className="flex gap-6">
            <a href="/privacy" className="hover:text-ink">Privacy</a>
            <a href="/terms" className="hover:text-ink">Terms</a>
            <a href="/delete-account" className="hover:text-ink">Delete account</a>
          </span>
        </div>
      </footer>
    </div>
  );
}
