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
