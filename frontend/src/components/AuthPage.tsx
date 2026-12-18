/**
 * Sign in, create an account, reset a password, confirm an email (design B, "Engawa"):
 * a moonlit panel with the three routes, and the form on the page's own theme.
 */
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { Loader2 } from 'lucide-react';
import { ApiError } from '@/lib/api';
import {
  authApi,
  googleErrorFromUrl,
  googleStartUrl,
  pathFor,
  tokenFromUrl,
  type AuthConfig,
  type PublicView,
  type User,
} from '@/lib/auth';
import { APP_NAME_FALLBACK, cn } from '@/lib/utils';

interface Props {
  view: Exclude<PublicView, 'landing'>;
  notice?: string;
  onNavigate: (view: PublicView, notice?: string) => void;
  onSignedIn: (user: User) => void;
}

const field =
  'h-12 w-full rounded-control border border-line bg-raised px-3.5 text-[16px] text-ink outline-none transition-colors placeholder:text-faint focus:border-signal focus:ring-2 focus:ring-signal/25';
const label = 'flex flex-col gap-1.5 text-[14px] font-medium';
const primary =
  'inline-flex h-12 w-full items-center justify-center gap-2 rounded-control bg-signal text-[16px] font-medium text-signal-ink transition-opacity hover:opacity-90 disabled:opacity-60';
const linkBtn = 'text-[14px] text-ink underline underline-offset-[3px] hover:text-signal';

function message(err: unknown): string {
  return err instanceof ApiError ? err.message : 'Something went wrong. Try again.';
}

/** "Continue with Google" and an "or" rule, above the email form (only when the server has Google set up). */
function GoogleButton({ label: text }: { label: string }) {
  return (
    <>
      <a
        href={googleStartUrl('/')}
        className="inline-flex h-12 w-full items-center justify-center gap-2.5 rounded-control border border-line-strong bg-raised text-[16px] font-medium text-ink transition-colors hover:border-ink/40"
      >
        <svg viewBox="0 0 18 18" className="size-[18px]" aria-hidden>
          <path fill="#4285F4" d="M17.64 9.2c0-.64-.06-1.25-.16-1.84H9v3.48h4.84a4.14 4.14 0 0 1-1.8 2.72v2.26h2.92c1.7-1.57 2.68-3.88 2.68-6.62Z" />
          <path fill="#34A853" d="M9 18c2.43 0 4.47-.8 5.96-2.18l-2.92-2.26c-.8.54-1.84.86-3.04.86-2.34 0-4.32-1.58-5.03-3.7H.96v2.33A9 9 0 0 0 9 18Z" />
          <path fill="#FBBC05" d="M3.97 10.72a5.4 5.4 0 0 1 0-3.44V4.95H.96a9 9 0 0 0 0 8.1l3.01-2.33Z" />
          <path fill="#EA4335" d="M9 3.58c1.32 0 2.5.45 3.44 1.35l2.58-2.58A9 9 0 0 0 .96 4.95l3.01 2.33C4.68 5.16 6.66 3.58 9 3.58Z" />
        </svg>
        {text}
      </a>
      <div className="flex items-center gap-3 text-[13px] text-faint" aria-hidden>
        <span className="h-px flex-1 bg-line" />
        or
        <span className="h-px flex-1 bg-line" />
      </div>
    </>
  );
}

/** The panel is always night (Tsukimi), so it uses the night heading font in both themes. */
const NIGHT_HEADING = { fontFamily: "'Shippori Mincho B1', 'Yu Mincho', serif" };

function Panel({ name }: { name: string }) {
  const routes: [string, string][] = [
    ['#8fb3d9', 'Chat answers directly, and remembers what you tell it.'],
    ['#d8b46a', 'Documents answers cite the page they came from.'],
    ['#8dbf9a', 'Deep research writes a report with linked sources.'],
  ];
  return (
    <aside className="relative flex basis-full flex-col justify-between overflow-hidden bg-[#0c1220] px-6 py-6 text-[#e6dfd0] sm:px-10 lg:min-h-full lg:flex-1 lg:basis-0 lg:px-12 lg:py-10">
      <div
        aria-hidden
        className="pointer-events-none absolute -right-28 -top-28 size-[460px] rounded-full"
        style={{ background: 'radial-gradient(circle, rgba(230,223,208,.18), rgba(230,223,208,0) 64%)' }}
      />
      <svg aria-hidden viewBox="0 0 120 120" className="absolute right-6 top-5 size-14 lg:right-16 lg:top-[72px] lg:size-[120px]">
        <path d="M78 14 A48 48 0 1 0 106 80 A38 38 0 1 1 78 14Z" fill="#e6dfd0" opacity=".85" />
      </svg>
      <a href={pathFor('landing')} className="relative text-[24px] font-semibold" style={NIGHT_HEADING}>
        {name}
      </a>
      <div className="relative mt-3 flex max-w-[440px] flex-col gap-6 lg:my-12">
        <h2 className="text-[22px] font-semibold leading-[1.3] lg:text-[36px]" style={NIGHT_HEADING}>
          Three roads, one question.
        </h2>
        <ul className="hidden flex-col gap-3.5 text-[15px] leading-[1.6] text-[#c9cedb] lg:flex">
          {routes.map(([color, text]) => (
            <li key={text} className="flex items-baseline gap-3.5">
              <span aria-hidden className="h-[3px] w-[22px] shrink-0 rounded-full" style={{ background: color }} />
              {text}
            </li>
          ))}
        </ul>
      </div>
      <p className="relative hidden text-[13px] text-[#a3a9b8] lg:block">Nothing is changed or sent without your OK.</p>
    </aside>
  );
}

function Tabs({ view, onNavigate, signupOpen }: { view: string; onNavigate: Props['onNavigate']; signupOpen: boolean }) {
  const tab = (v: 'signin' | 'signup', text: string) => (
    <button
      type="button"
      role="tab"
      aria-selected={view === v}
      onClick={() => onNavigate(v)}
      className={cn(
        '-mb-px border-b-2 px-0.5 py-2.5 text-[15px] transition-colors',
        view === v ? 'border-signal font-medium text-ink' : 'border-transparent text-muted hover:text-ink',
      )}
    >
      {text}
    </button>
  );
  return (
    <div role="tablist" aria-label="Account" className="flex gap-7 border-b border-line">
      {tab('signin', 'Sign in')}
      {signupOpen && tab('signup', 'Create account')}
    </div>
  );
}

function ErrorText({ children }: { children: ReactNode }) {
  return (
    <p role="alert" className="rounded-control border border-danger/35 bg-danger/[0.06] px-3.5 py-2.5 text-[14px] text-ink">
      {children}
    </p>
  );
}

export function AuthPage({ view, notice, onNavigate, onSignedIn }: Props) {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sent, setSent] = useState<{ text: string; resend?: string } | null>(null);
  const [unverified, setUnverified] = useState(false);
  const verifying = useRef(false);
  const appName = config?.app_name || APP_NAME_FALLBACK;
  const minPassword = config?.min_password ?? 12;

  useEffect(() => {
    authApi.config().then(setConfig).catch(() => {});
  }, []);

  useEffect(() => {
    setError(view === 'signin' ? googleErrorFromUrl() : null);  // sent back by Google sign-in
    setSent(null);
    setUnverified(false);
  }, [view]);

  // /verify?token=…: confirm straight away and sign in.
  useEffect(() => {
    if (view !== 'verify' || verifying.current) return;
    verifying.current = true;
    authApi
      .verify(tokenFromUrl())
      .then((res) => onSignedIn(res.user))
      .catch((err) => setError(message(err)));
  }, [view, onSignedIn]);

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (err) {
      if (err instanceof ApiError && err.code === 'EMAIL_NOT_VERIFIED') setUnverified(true);
      setError(message(err));
    } finally {
      setBusy(false);
    }
  };

  const signIn = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => onSignedIn((await authApi.login(email, password)).user));
  };

  const signUp = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      const res = await authApi.signup(email, password, name);
      if (res.user && !res.verification_required) onSignedIn(res.user);
      else
        setSent({
          text: `We sent a link to ${res.email ?? email}. Open it to finish creating your account. It works for 24 hours.`,
          resend: res.email ?? email,
        });
    });
  };

  const forgot = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      await authApi.forgot(email);
      setSent({ text: 'If an account uses that address, a reset link is on its way. It works for one hour.' });
    });
  };

  const reset = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => onSignedIn((await authApi.reset(tokenFromUrl(), password)).user));
  };

  const resend = (address: string) =>
    run(async () => {
      await authApi.resend(address);
      setSent({ text: `We sent a new link to ${address}. It works for 24 hours.`, resend: address });
    });

  const busyIcon = busy ? <Loader2 className="size-4 animate-spin" aria-hidden /> : null;
  const passwordHint = <span className="text-[13px] font-normal text-muted">At least {minPassword} characters.</span>;

  let body: ReactNode;
  if (sent) {
    body = (
      <div className="flex flex-col gap-4">
        <h1 className="font-display text-[32px] font-semibold">Check your email</h1>
        <p className="text-[15px] leading-[1.7] text-muted">{sent.text}</p>
        {config?.email_delivery === 'log' && (
          <p className="rounded-control border border-line bg-sunk px-3.5 py-3 text-[14px] leading-[1.6]">
            Email isn’t set up on this server yet, so nothing was sent. The link is in the backend terminal, in the line
            that starts with “Email not sent”.
          </p>
        )}
        {error && <ErrorText>{error}</ErrorText>}
        <div className="flex flex-wrap gap-5">
          {sent.resend && (
            <button type="button" className={linkBtn} disabled={busy} onClick={() => void resend(sent.resend!)}>
              Send it again
            </button>
          )}
          <button type="button" className={linkBtn} onClick={() => onNavigate('signin')}>Back to sign in</button>
        </div>
      </div>
    );
  } else if (view === 'verify') {
    body = (
      <div className="flex flex-col gap-4">
        <h1 className="font-display text-[32px] font-semibold">Confirming your email</h1>
        {error ? (
          <>
            <ErrorText>{error}</ErrorText>
            <button type="button" className={cn(linkBtn, 'self-start')} onClick={() => onNavigate('signin')}>Go to sign in</button>
          </>
        ) : (
          <p className="flex items-center gap-2 text-[15px] text-muted"><Loader2 className="size-4 animate-spin" aria-hidden /> One moment…</p>
        )}
      </div>
    );
  } else if (view === 'reset') {
    body = (
      <form onSubmit={reset} className="flex flex-col gap-[18px]">
        <h1 className="font-display text-[32px] font-semibold">Choose a new password</h1>
        <label className={label}>
          New password
          <input className={field} type="password" autoComplete="new-password" required minLength={minPassword}
            value={password} onChange={(e) => setPassword(e.target.value)} />
          {passwordHint}
        </label>
        {error && <ErrorText>{error}</ErrorText>}
        <button type="submit" className={primary} disabled={busy}>{busyIcon}Save and sign in</button>
        <button type="button" className={cn(linkBtn, 'self-start')} onClick={() => onNavigate('forgot')}>Ask for a new link</button>
      </form>
    );
  } else if (view === 'forgot') {
    body = (
      <form onSubmit={forgot} className="flex flex-col gap-[18px]">
        <h1 className="font-display text-[32px] font-semibold">Forgot your password?</h1>
        <p className="text-[15px] leading-[1.7] text-muted">Enter your email and we’ll send a link to choose a new one.</p>
        <label className={label}>
          Email
          <input className={field} type="email" autoComplete="email" required placeholder="you@example.com"
            value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        {error && <ErrorText>{error}</ErrorText>}
        <button type="submit" className={primary} disabled={busy}>{busyIcon}Send reset link</button>
        <button type="button" className={cn(linkBtn, 'self-start')} onClick={() => onNavigate('signin')}>Back to sign in</button>
      </form>
    );
  } else if (view === 'signup') {
    body = (
      <form onSubmit={signUp} className="flex flex-col gap-[18px]">
        <h1 className="font-display text-[32px] font-semibold">Start your first route</h1>
        {config?.google && <GoogleButton label="Sign up with Google" />}
        <label className={label}>
          Your name
          <input className={field} type="text" autoComplete="name" maxLength={80} placeholder={`What should ${appName} call you?`}
            value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label className={label}>
          Email
          <input className={field} type="email" autoComplete="email" required placeholder="you@example.com"
            value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <label className={label}>
          Password
          <input className={field} type="password" autoComplete="new-password" required minLength={minPassword}
            value={password} onChange={(e) => setPassword(e.target.value)} />
          {passwordHint}
        </label>
        {error && <ErrorText>{error}</ErrorText>}
        <button type="submit" className={primary} disabled={busy}>{busyIcon}Create account</button>
        <p className="text-[13px] leading-[1.6] text-muted">
          By creating an account you agree to the <a href="#terms" className="underline">Terms</a> and{' '}
          <a href="#privacy" className="underline">Privacy policy</a>.
        </p>
      </form>
    );
  } else {
    body = (
      <form onSubmit={signIn} className="flex flex-col gap-[18px]">
        <h1 className="font-display text-[32px] font-semibold">Good to see you again</h1>
        {notice && <p className="text-[15px] text-muted">{notice}</p>}
        {config?.google && <GoogleButton label="Continue with Google" />}
        <label className={label}>
          Email
          <input className={field} type="email" autoComplete="email" required placeholder="you@example.com"
            value={email} onChange={(e) => setEmail(e.target.value)} />
        </label>
        <label className={label}>
          Password
          <input className={field} type="password" autoComplete="current-password" required
            value={password} onChange={(e) => setPassword(e.target.value)} />
        </label>
        <div className="-mt-1 flex justify-end">
          <button type="button" className={linkBtn} onClick={() => onNavigate('forgot')}>Forgot password?</button>
        </div>
        {error && <ErrorText>{error}</ErrorText>}
        {unverified && (
          <button type="button" className={cn(linkBtn, 'self-start')} disabled={busy} onClick={() => void resend(email)}>
            Send the confirmation link again
          </button>
        )}
        <button type="submit" className={primary} disabled={busy}>{busyIcon}Sign in</button>
      </form>
    );
  }

  const showTabs = !sent && (view === 'signin' || view === 'signup');
  return (
    <div className="scroll-quiet flex h-full flex-wrap content-start overflow-y-auto lg:content-stretch">
      <Panel name={appName} />
      <main className="flex basis-full items-center justify-center px-6 py-10 lg:flex-1 lg:basis-0 lg:py-12">
        <div className="flex w-full max-w-[400px] flex-col gap-7">
          {showTabs && <Tabs view={view} onNavigate={onNavigate} signupOpen={config?.signup_open ?? true} />}
          {body}
        </div>
      </main>
    </div>
  );
}
