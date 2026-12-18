/**
 * Settings → Account: your name, your password, a copy of everything, and deleting
 * the account. Deleting asks for the password and the word DELETE, then signs out.
 */
import { useEffect, useState, type FormEvent, type ReactNode } from 'react';
import { Download, KeyRound, PenLine, Trash2 } from 'lucide-react';
import { ApiError, api } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import type { AccountInfo } from '@/lib/types';
import { cn } from '@/lib/utils';

const field =
  'h-11 w-full rounded-control border border-line bg-raised px-3 text-[14.5px] text-ink outline-none transition-colors placeholder:text-faint focus:border-signal focus:ring-2 focus:ring-signal/25';
const action =
  'inline-flex min-h-[40px] items-center gap-2 rounded-control border border-line-strong px-4 text-[14px] text-ink transition-colors duration-300 hover:bg-ink/[0.04] disabled:opacity-50';
const primary = cn(action, 'border-signal bg-signal text-signal-ink hover:bg-signal/90');

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : 'Something went wrong. Try again.');

type Open = null | 'name' | 'password' | 'delete';

function Item({ icon, title, help, children }: { icon: ReactNode; title: string; help: string; children?: ReactNode }) {
  return (
    <div className="border-b border-line py-4 last:border-b-0">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-1 basis-[220px] items-start gap-3">
          <span className="mt-0.5 text-muted">{icon}</span>
          <div>
            <p className="text-[14.5px] text-ink">{title}</p>
            <p className="text-[13px] leading-relaxed text-muted">{help}</p>
          </div>
        </div>
        {children}
      </div>
    </div>
  );
}

export function AccountControls({ minPassword = 12 }: { minPassword?: number }) {
  const { user, signOut } = useAuth();
  const [info, setInfo] = useState<AccountInfo | null>(null);
  const [open, setOpen] = useState<Open>(null);
  const [name, setName] = useState(user?.name ?? '');
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirmWord, setConfirmWord] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  // Accounts made with Google have no password: they confirm changes by typing their email (services/account.py).
  const noPassword = info?.user?.has_password === false;
  const confirmLabel = noPassword ? 'Your email address, to confirm' : 'Current password';

  useEffect(() => {
    api.account().then(setInfo, () => undefined);
  }, []);

  const toggle = (which: Open) => {
    setOpen((o) => (o === which ? null : which));
    setError(null);
    setNotice(null);
    setCurrent('');
    setNext('');
    setConfirmWord('');
  };

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const saveName = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      const res = await api.renameAccount(name.trim());
      setInfo((i) => (i ? { ...i, user: res.user } : i));
      setOpen(null);
      setNotice('Name saved. It shows everywhere after the next reload.');
    });
  };

  const savePassword = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      await api.changePassword(current, next);
      setOpen(null);
      setNotice('Password changed. You stay signed in here; every other device was signed out.');
    });
  };

  const exportAll = () =>
    void run(async () => {
      const { filename, blob } = await api.exportAccount();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
    });

  const remove = (e: FormEvent) => {
    e.preventDefault();
    void run(async () => {
      await api.deleteAccount(current);
      await signOut();
    });
  };

  const formBox = 'mt-3 grid gap-3 rounded-xl bg-ink/[0.03] p-4';
  const displayName = info?.user?.name ?? user?.name ?? '';

  return (
    <div className="pt-2">
      {notice && (
        <p className="mt-3 rounded-lg bg-route-agent/10 px-3 py-2 text-[13.5px] text-ink" role="status">
          {notice}
        </p>
      )}

      <Item icon={<PenLine className="size-4" strokeWidth={1.6} />} title="Name" help={displayName || 'Not set'}>
        <button type="button" className={action} onClick={() => toggle('name')} aria-expanded={open === 'name'}>
          Change
        </button>
      </Item>
      {open === 'name' && (
        <form onSubmit={saveName} className={formBox}>
          <label className="grid gap-1.5 text-[13.5px] font-medium text-ink">
            Your name
            <input className={field} value={name} maxLength={80} onChange={(e) => setName(e.target.value)} autoComplete="name" />
          </label>
          {error && <p className="text-[13.5px] text-danger" role="alert">{error}</p>}
          <div className="flex justify-end gap-2">
            <button type="button" className={action} onClick={() => toggle(null)}>Cancel</button>
            <button type="submit" className={primary} disabled={busy}>{busy ? 'Saving…' : 'Save'}</button>
          </div>
        </form>
      )}

      <Item
        icon={<KeyRound className="size-4" strokeWidth={1.6} />}
        title={noPassword ? 'Set a password' : 'Password'}
        help={noPassword ? 'You sign in with Google. A password lets you sign in with your email too.' : 'Changing it signs out every other device.'}
      >
        <button type="button" className={action} onClick={() => toggle('password')} aria-expanded={open === 'password'}>
          {noPassword ? 'Set' : 'Change'}
        </button>
      </Item>
      {open === 'password' && (
        <form onSubmit={savePassword} className={formBox}>
          <label className="grid gap-1.5 text-[13.5px] font-medium text-ink">
            {confirmLabel}
            <input className={field} type={noPassword ? 'email' : 'password'} required autoComplete={noPassword ? 'email' : 'current-password'} value={current} onChange={(e) => setCurrent(e.target.value)} />
          </label>
          <label className="grid gap-1.5 text-[13.5px] font-medium text-ink">
            New password
            <input className={field} type="password" required minLength={minPassword} autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} />
            <span className="text-[12.5px] font-normal text-faint">At least {minPassword} characters.</span>
          </label>
          {error && <p className="text-[13.5px] text-danger" role="alert">{error}</p>}
          <div className="flex justify-end gap-2">
            <button type="button" className={action} onClick={() => toggle(null)}>Cancel</button>
            <button type="submit" className={primary} disabled={busy || next.length < minPassword}>
              {busy ? 'Changing…' : 'Change password'}
            </button>
          </div>
        </form>
      )}

      <Item icon={<Download className="size-4" strokeWidth={1.6} />} title="Download your data" help="Chats, projects, document list and memories as one JSON file.">
        <button type="button" className={action} onClick={exportAll} disabled={busy}>
          Download
        </button>
      </Item>

      <Item
        icon={<Trash2 className="size-4 text-danger" strokeWidth={1.6} />}
        title="Delete account"
        help={
          info && !info.can_delete && info.user?.is_admin
            ? "As the admin you can delete your account once you're the only one left."
            : 'Deletes your chats, documents, projects, memories and saved keys. This can’t be undone.'
        }
      >
        <button
          type="button"
          className={cn(action, 'border-danger/40 text-danger hover:bg-danger/10')}
          onClick={() => toggle('delete')}
          disabled={!!info && !info.can_delete}
          aria-expanded={open === 'delete'}
        >
          Delete…
        </button>
      </Item>
      {open === 'delete' && (
        <form onSubmit={remove} className={cn(formBox, 'border border-danger/30 bg-danger/[0.04]')}>
          <p className="text-[13.5px] leading-relaxed text-ink">
            Everything in this account is removed straight away. Download your data first if you want a copy.
          </p>
          <label className="grid gap-1.5 text-[13.5px] font-medium text-ink">
            {noPassword ? confirmLabel : 'Password'}
            <input className={field} type={noPassword ? 'email' : 'password'} required autoComplete={noPassword ? 'email' : 'current-password'} value={current} onChange={(e) => setCurrent(e.target.value)} />
          </label>
          <label className="grid gap-1.5 text-[13.5px] font-medium text-ink">
            Type DELETE to confirm
            <input className={field} value={confirmWord} onChange={(e) => setConfirmWord(e.target.value)} autoComplete="off" />
          </label>
          {error && <p className="text-[13.5px] text-danger" role="alert">{error}</p>}
          <div className="flex justify-end gap-2">
            <button type="button" className={action} onClick={() => toggle(null)}>Cancel</button>
            <button
              type="submit"
              className={cn(action, 'border-danger bg-danger text-white hover:bg-danger/90')}
              disabled={busy || confirmWord.trim().toUpperCase() !== 'DELETE' || !current}
            >
              {busy ? 'Deleting…' : 'Delete my account'}
            </button>
          </div>
        </form>
      )}

      {error && open === null && <p className="pt-3 text-[13.5px] text-danger" role="alert">{error}</p>}
      <p className="pt-4 text-[13px] text-faint">
        <a href="/privacy" target="_blank" rel="noreferrer" className="underline underline-offset-[3px] hover:text-ink">Privacy</a>
        {' · '}
        <a href="/terms" target="_blank" rel="noreferrer" className="underline underline-offset-[3px] hover:text-ink">Terms</a>
      </p>
    </div>
  );
}
