/**
 * Public pages anyone can open, signed in or not: /privacy, /terms and /delete-account.
 * The account-deletion page is the web page app stores ask for: it says how to delete
 * an account in the app, what is removed, and who to write to if you can't sign in.
 * Plain language, and only what the app really does (see services/account.py).
 */
import { useEffect, useState, type ReactNode } from 'react';
import { Logo } from '@/components/ui/Marks';
import { authApi, type AuthConfig, type LegalView } from '@/lib/auth';
import { APP_NAME_FALLBACK } from '@/lib/utils';

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="mt-10">
      <h2 className="font-display text-[22px] font-semibold text-ink">{title}</h2>
      <div className="mt-3 space-y-3 text-[16px] leading-[1.8] text-muted">{children}</div>
    </section>
  );
}

function Contact({ email }: { email?: string | null }) {
  return email ? (
    <a href={`mailto:${email}`} className="text-ink underline underline-offset-[3px]">
      {email}
    </a>
  ) : (
    <>the person who runs this server</>
  );
}

function Privacy({ app, email }: { app: string; email?: string | null }) {
  return (
    <>
      <p className="text-[17px] leading-[1.8] text-muted">What {app} keeps about you, where, and how to remove it.</p>
      <Section title="What is stored">
        <p>Your email address, your name if you give one, and your password as a one-way hash (it can't be read back).</p>
        <p>
          Your chats, the files you add (with the text passages made from them for search), your projects, and the facts
          {app} remembers about you. You can see and delete those memories in Settings → Memory.
        </p>
        <p>
          A count of messages, tokens and uploads per day, to apply daily limits. If you save your own API keys, they are
          stored encrypted; only their last four characters are ever shown.
        </p>
      </Section>
      <Section title="Who processes it">
        <p>
          To answer, your message and the relevant parts of your files and memories are sent to the AI model provider in use
          (for example OpenRouter, Groq or Google Gemini, or the provider of a key you saved). Their own privacy terms apply
          to what they receive. Web search sends your search words to the search provider.
        </p>
        <p>Data is stored in the server's database and file storage. Nothing is sold or used for advertising.</p>
        <p>
          To find and fix problems, some conversations may be recorded in a monitoring service (LangSmith): the steps taken
          to answer, how long each took and how many tokens it used. Keys, passwords, email addresses and card-like numbers
          are removed first, and your account is identified only by a code that can't be turned back into it. These records
          are deleted automatically after 14 days, unless one is kept longer to investigate a specific problem.
        </p>
      </Section>
      <Section title="Your choices">
        <p>Download everything in your account as a file, or delete the account, in Settings → Account and usage.</p>
        <p>
          Questions: <Contact email={email} />.
        </p>
      </Section>
    </>
  );
}

function Terms({ app, email }: { app: string; email?: string | null }) {
  return (
    <>
      <p className="text-[17px] leading-[1.8] text-muted">The short version of how to use {app}.</p>
      <Section title="Answers can be wrong">
        <p>
          {app} uses AI models. Answers can be incomplete or wrong, even when they cite sources. Check anything important,
          and don't rely on it for medical, legal or financial decisions.
        </p>
      </Section>
      <Section title="Fair use">
        <p>
          Accounts have daily limits so the free service stays available to everyone. Don't use {app} to break the law,
          to harm others, or to get around these limits or the providers' own rules.
        </p>
      </Section>
      <Section title="Your content">
        <p>
          What you write and upload stays yours. You're responsible for having the right to upload it. You can delete it at
          any time, together with your account.
        </p>
      </Section>
      <Section title="Changes and availability">
        <p>
          This is a free service run on free hosting: it can be slow to wake up, change, or stop. Contact: <Contact email={email} />.
        </p>
      </Section>
    </>
  );
}

function DeleteAccount({ app, email }: { app: string; email?: string | null }) {
  return (
    <>
      <p className="text-[17px] leading-[1.8] text-muted">How to delete your {app} account and everything in it.</p>
      <Section title="In the app">
        <ol className="list-decimal space-y-2 pl-6">
          <li>Sign in.</li>
          <li>Open Settings (the menu at the bottom of the sidebar, or Ctrl + ,) and choose Account and usage.</li>
          <li>Choose Delete account, enter your password and type DELETE.</li>
        </ol>
        <p>Download your data first if you want to keep a copy.</p>
      </Section>
      <Section title="What is deleted">
        <p>
          Straight away and permanently: your chats and what the model remembers of them, your files and their search
          passages, your projects, your memories, your saved API keys, your usage counts, every signed-in session, and the
          account itself. Nothing is kept afterwards.
        </p>
      </Section>
      <Section title="Can't sign in?">
        <p>
          Reset your password from the sign-in page first. If that doesn't work, write to <Contact email={email} /> from the
          address you signed up with, and the account will be deleted for you.
        </p>
      </Section>
    </>
  );
}

const TITLES: Record<LegalView, string> = {
  privacy: 'Privacy',
  terms: 'Terms of use',
  'delete-account': 'Delete your account',
};

export function LegalPage({ view }: { view: LegalView }) {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  useEffect(() => {
    authApi.config().then(setConfig, () => undefined);
  }, []);
  const app = config?.app_name ?? APP_NAME_FALLBACK;
  const email = config?.contact_email;

  useEffect(() => {
    document.title = `${TITLES[view]} · ${app}`;
  }, [view, app]);

  return (
    <div className="scroll-quiet h-full overflow-y-auto">
      <header className="mx-auto flex max-w-[760px] items-center justify-between gap-4 px-6 py-7">
        <a href="/" className="flex items-center gap-3">
          <Logo className="size-[28px]" />
          <span className="font-display text-[22px] font-semibold">{app}</span>
        </a>
        <nav aria-label="Legal" className="flex gap-5 text-[14px] text-muted">
          <a href="/privacy" className="hover:text-ink">Privacy</a>
          <a href="/terms" className="hover:text-ink">Terms</a>
          <a href="/delete-account" className="hover:text-ink">Delete account</a>
        </nav>
      </header>
      <main className="mx-auto max-w-[760px] px-6 pb-24 pt-8">
        <h1 className="font-display text-[clamp(2rem,5vw,3rem)] font-semibold leading-tight text-ink">{TITLES[view]}</h1>
        <div className="mt-4">
          {view === 'privacy' && <Privacy app={app} email={email} />}
          {view === 'terms' && <Terms app={app} email={email} />}
          {view === 'delete-account' && <DeleteAccount app={app} email={email} />}
        </div>
      </main>
    </div>
  );
}
