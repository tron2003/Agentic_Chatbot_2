/**
 * Shows the chat app to signed-in users, and the landing and sign-in pages to
 * everyone else. With accounts switched off on the server, /api/auth/me answers
 * with the local user and the app opens straight away, as before.
 */
import { lazy, Suspense, useCallback, useEffect, useState, type ReactNode } from 'react';
import { ApiError, AUTH_REQUIRED_EVENT } from '@/lib/api';
import { AuthContext, authApi, legalViewFromPath, pathFor, viewFromPath, type PublicView, type User } from '@/lib/auth';

// Signed-in users (and servers without accounts) never see these, so they load only when needed.
const AuthPage = lazy(() => import('@/components/AuthPage').then((m) => ({ default: m.AuthPage })));
const Landing = lazy(() => import('@/components/Landing').then((m) => ({ default: m.Landing })));
const LegalPage = lazy(() => import('@/components/LegalPage').then((m) => ({ default: m.LegalPage })));

type Gate =
  | { kind: 'loading' }
  | { kind: 'app'; user: User; accounts: boolean }
  | { kind: 'public'; view: PublicView; notice?: string };

export function AuthGate({ children }: { children: ReactNode }) {
  // /privacy, /terms and /delete-account open for everyone, without asking who you are.
  const legal = legalViewFromPath();
  if (legal) {
    return (
      <Suspense fallback={<div className="h-full" aria-busy="true" />}>
        <LegalPage view={legal} />
      </Suspense>
    );
  }
  return <Gated>{children}</Gated>;
}

function Gated({ children }: { children: ReactNode }) {
  const [gate, setGate] = useState<Gate>({ kind: 'loading' });

  const go = useCallback((view: PublicView, notice?: string) => {
    const path = pathFor(view);
    if (window.location.pathname !== path) history.pushState(null, '', path);
    setGate({ kind: 'public', view, notice });
  }, []);

  const enter = useCallback((user: User) => {
    // Leave /signin, /verify?token=… and so on for the app's root.
    history.replaceState(null, '', '/' + window.location.hash);
    setGate({ kind: 'app', user, accounts: true });
  }, []);

  useEffect(() => {
    let cancelled = false;
    authApi
      .me()
      .then((res) => {
        if (cancelled) return;
        if (res.accounts && window.location.pathname !== '/') history.replaceState(null, '', '/' + window.location.hash);
        setGate({ kind: 'app', user: res.user, accounts: res.accounts });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 401) setGate({ kind: 'public', view: viewFromPath() });
        // An older server without accounts, or a network error: open the app, which shows its own errors.
        else setGate({ kind: 'app', user: { id: 'local', email: '', name: '', is_admin: true, email_verified: true }, accounts: false });
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // The session ended while using the app (signed out elsewhere, expired): back to sign-in.
  useEffect(() => {
    const onRequired = () =>
      setGate((g) => (g.kind === 'app' && g.accounts ? { kind: 'public', view: 'signin', notice: 'Your session ended. Sign in again.' } : g));
    window.addEventListener(AUTH_REQUIRED_EVENT, onRequired);
    return () => window.removeEventListener(AUTH_REQUIRED_EVENT, onRequired);
  }, []);

  useEffect(() => {
    const onPop = () => setGate((g) => (g.kind === 'public' ? { kind: 'public', view: viewFromPath() } : g));
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const signOut = useCallback(async () => {
    try {
      await authApi.logout();
    } finally {
      history.replaceState(null, '', '/');
      setGate({ kind: 'public', view: 'landing' });
    }
  }, []);

  if (gate.kind === 'loading') {
    return <div className="h-full" aria-busy="true" />;
  }
  if (gate.kind === 'public') {
    return (
      <Suspense fallback={<div className="h-full" aria-busy="true" />}>
        {gate.view === 'landing' ? (
          <Landing onNavigate={go} />
        ) : (
          <AuthPage view={gate.view} notice={gate.notice} onNavigate={go} onSignedIn={enter} />
        )}
      </Suspense>
    );
  }
  return (
    <AuthContext.Provider value={{ user: gate.user, accounts: gate.accounts, signOut }}>{children}</AuthContext.Provider>
  );
}
