/**
 * Accounts on the client: the API calls, the signed-in user, and the tiny
 * path router for the public pages (/, /signin, /signup, /forgot, /verify, /reset).
 * The chat app keeps its own #/c/… hash routes once someone is signed in.
 */
import { createContext, useContext } from 'react';
import { request } from './api';

export interface User {
  id: string;
  email: string;
  name: string;
  is_admin: boolean;
  email_verified: boolean;
}

export interface AuthConfig {
  accounts: boolean;
  signup_open: boolean;
  email_verification: boolean;
  app_name: string;
  min_password: number;
  /** "log": the server has no email set up, so links go to its terminal instead of an inbox. */
  email_delivery?: 'brevo' | 'smtp' | 'log';
  /** Shown on the Privacy, Terms and account-deletion pages (CONTACT_EMAIL). */
  contact_email?: string | null;
  /** "Continue with Google" is set up (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET on the server). */
  google?: boolean;
}

/** Where "Continue with Google" goes: a full page load, since Google's page can't open inside a fetch. */
export function googleStartUrl(next = '/'): string {
  const safe = next.startsWith('/') && !next.startsWith('//') ? next : '/';
  return `/api/auth/google/start?next=${encodeURIComponent(safe)}`;
}

const GOOGLE_ERRORS: Record<string, string> = {
  cancelled: 'Google sign-in was cancelled.',
  expired: 'That sign-in took too long or was opened in another browser. Try again.',
  unverified: 'Google hasn’t verified that email address, so it can’t be used to sign in here.',
  signup_closed: 'New accounts are invite-only on this server.',
  failed: 'Google sign-in didn’t work this time. Try again, or use your email and password.',
};

/** The message for /signin?google_error=…, which the server sends back when Google sign-in fails. */
export function googleErrorFromUrl(search = window.location.search): string | null {
  const code = new URLSearchParams(search).get('google_error');
  if (!code) return null;
  return GOOGLE_ERRORS[code] ?? GOOGLE_ERRORS.failed;
}

/** Public pages anyone can open, signed in or not (the store listing links to /delete-account). */
export type LegalView = 'privacy' | 'terms' | 'delete-account';

export function legalViewFromPath(pathname = window.location.pathname): LegalView | null {
  const page = pathname.replace(/\/+$/, '').slice(1);
  return page === 'privacy' || page === 'terms' || page === 'delete-account' ? page : null;
}

const json = (body: unknown): RequestInit => ({ method: 'POST', body: JSON.stringify(body) });

export const authApi = {
  config: () => request<AuthConfig>('/api/auth/config'),
  me: () => request<{ user: User; accounts: boolean }>('/api/auth/me'),
  signup: (email: string, password: string, name: string) =>
    request<{ user: User | null; verification_required: boolean; email?: string }>(
      '/api/auth/signup',
      json({ email, password, name }),
    ),
  login: (email: string, password: string) => request<{ user: User }>('/api/auth/login', json({ email, password })),
  logout: () => request<void>('/api/auth/logout', { method: 'POST' }),
  verify: (token: string) => request<{ user: User }>('/api/auth/verify', json({ token })),
  resend: (email: string) => request<{ sent: boolean }>('/api/auth/resend-verification', json({ email })),
  forgot: (email: string) => request<{ sent: boolean }>('/api/auth/forgot', json({ email })),
  reset: (token: string, password: string) => request<{ user: User }>('/api/auth/reset', json({ token, password })),
};

export type PublicView = 'landing' | 'signin' | 'signup' | 'forgot' | 'verify' | 'reset';

const PATHS: Record<PublicView, string> = {
  landing: '/',
  signin: '/signin',
  signup: '/signup',
  forgot: '/forgot',
  verify: '/verify',
  reset: '/reset',
};

export function viewFromPath(pathname = window.location.pathname): PublicView {
  const hit = (Object.entries(PATHS) as [PublicView, string][]).find(([, p]) => p !== '/' && pathname.startsWith(p));
  return hit ? hit[0] : 'landing';
}

export function pathFor(view: PublicView): string {
  return PATHS[view];
}

export function tokenFromUrl(): string {
  return new URLSearchParams(window.location.search).get('token') ?? '';
}

export interface AuthState {
  user: User | null;
  accounts: boolean;
  signOut: () => Promise<void>;
}

export const AuthContext = createContext<AuthState>({ user: null, accounts: false, signOut: async () => {} });

export function useAuth(): AuthState {
  return useContext(AuthContext);
}
