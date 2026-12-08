/**
 * Settings → Model → "Your own API keys": save a key for OpenRouter, Groq or Gemini.
 * Answers then run on your keys (in that order) instead of the server's shared free
 * allowance, and your daily token limit stops applying. The server keeps keys encrypted
 * and only ever shows their last four characters.
 */
import { useEffect, useState, type FormEvent } from 'react';
import { ExternalLink, KeyRound, Trash2 } from 'lucide-react';
import { ApiError, api } from '@/lib/api';
import { useChat } from '@/lib/chat-store';
import type { OwnKeys as OwnKeysInfo } from '@/lib/types';
import { cn } from '@/lib/utils';

const field =
  'h-11 w-full rounded-control border border-line bg-raised px-3 text-[14.5px] text-ink outline-none transition-colors placeholder:text-faint focus:border-signal focus:ring-2 focus:ring-signal/25';
const action =
  'inline-flex min-h-[40px] items-center gap-2 rounded-control border border-line-strong px-4 text-[14px] text-ink transition-colors duration-300 hover:bg-ink/[0.04] disabled:opacity-50';

const errorText = (err: unknown) => (err instanceof ApiError ? err.message : 'Something went wrong. Try again.');

export function OwnKeys() {
  const { refreshMeta } = useChat(); // the model shown everywhere follows your keys
  const [info, setInfo] = useState<OwnKeysInfo | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null); // provider id whose form is open
  const [key, setKey] = useState('');
  const [model, setModel] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [models, setModels] = useState<string[]>([]); // what the saved key can use, for the model field

  const load = () =>
    api.ownKeys().then(
      (res) => {
        setInfo(res);
        setLoadError(null);
      },
      (err) => setLoadError(errorText(err)),
    );

  useEffect(() => {
    void load();
  }, []);

  const open = (provider: string) => {
    const saved = info?.keys.find((k) => k.provider === provider);
    setEditing(provider);
    setKey('');
    setModel(saved?.model ?? '');
    setError(null);
    setModels([]);
    // With a saved key, offer the models it can use today (providers retire models).
    if (saved?.readable) api.ownKeyModels(provider).then((res) => setModels(res.models), () => undefined);
  };

  const save = async (e: FormEvent) => {
    e.preventDefault();
    if (!editing) return;
    setBusy(true);
    setError(null);
    try {
      await api.saveOwnKey(editing, key.trim(), model.trim());
      setEditing(null);
      setKey('');
      await load();
      void refreshMeta();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const remove = async (provider: string) => {
    setBusy(true);
    try {
      await api.removeOwnKey(provider);
      await load();
      void refreshMeta();
    } catch (err) {
      setLoadError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  if (loadError && !info) return <p className="pt-4 text-[13.5px] text-danger">{loadError}</p>;
  if (!info) return <p className="pt-4 text-[13.5px] text-muted">Loading your keys…</p>;

  return (
    <div className="pt-6">
      <div className="flex items-center gap-2">
        <KeyRound className="size-4 text-accent" strokeWidth={1.6} aria-hidden />
        <h4 className="text-[15px] font-medium text-ink">Your own API keys</h4>
      </div>
      <p className="mt-1.5 text-[13.5px] leading-relaxed text-muted">
        Add a key and your answers use it instead of the server's shared free allowance, so busy hours and daily
        limits don't stop you. Keys are stored encrypted and never shown again; only the last four characters are.
      </p>
      {!info.available && <p className="mt-3 text-[13.5px] text-danger">{info.reason}</p>}
      {loadError && <p className="mt-3 text-[13.5px] text-danger">{loadError}</p>}

      <ul className="mt-3">
        {info.providers.map((p) => {
          const saved = info.keys.find((k) => k.provider === p.id);
          return (
            <li key={p.id} className="border-b border-line py-4 last:border-b-0">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="min-w-0">
                  <p className="text-[14.5px] text-ink">{p.label}</p>
                  <p className={cn('text-[13px]', saved && !saved.readable ? 'text-danger' : 'text-faint')}>
                    {saved
                      ? saved.readable
                        ? `Key ending ${saved.last4} · ${saved.model}`
                        : 'Saved key can no longer be read. Add it again.'
                      : 'No key saved'}
                  </p>
                </div>
                <div className="flex gap-2">
                  {saved && (
                    <button type="button" className={action} disabled={busy} onClick={() => void remove(p.id)} aria-label={`Remove ${p.label} key`}>
                      <Trash2 className="size-4" strokeWidth={1.6} /> Remove
                    </button>
                  )}
                  <button type="button" className={action} disabled={busy || !info.available} onClick={() => open(p.id)}>
                    {saved ? 'Change' : 'Add key'}
                  </button>
                </div>
              </div>

              {editing === p.id && (
                <form onSubmit={save} className="mt-3 grid gap-3 rounded-xl bg-ink/[0.03] p-4">
                  <label className="grid gap-1.5 text-[13.5px] font-medium text-ink">
                    API key
                    <input
                      className={field}
                      type="password"
                      autoComplete="off"
                      spellCheck={false}
                      required={!saved?.readable}
                      value={key}
                      onChange={(e) => setKey(e.target.value)}
                      placeholder={saved?.readable ? `Leave empty to keep the key ending ${saved.last4}` : `Paste your ${p.label} key`}
                    />
                  </label>
                  <label className="grid gap-1.5 text-[13.5px] font-medium text-ink">
                    <span>
                      Model <span className="font-normal text-faint">(optional: empty picks one your key can use)</span>
                    </span>
                    <input
                      className={field}
                      value={model}
                      onChange={(e) => setModel(e.target.value)}
                      placeholder={p.default_model}
                      list={models.length ? `models-${p.id}` : undefined}
                      spellCheck={false}
                    />
                    {models.length > 0 && (
                      <datalist id={`models-${p.id}`}>
                        {models.map((m) => (
                          <option key={m} value={m} />
                        ))}
                      </datalist>
                    )}
                    {models.length > 0 && (
                      <span className="text-[12.5px] font-normal text-faint">
                        Your key can use: {models.slice(0, 6).join(', ')}
                        {models.length > 6 ? ` and ${models.length - 6} more` : ''}
                      </span>
                    )}
                  </label>
                  {error && (
                    <p className="text-[13.5px] text-danger" role="alert">
                      {error}
                    </p>
                  )}
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <a href={p.keys_url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 text-[13px] text-muted underline underline-offset-[3px] hover:text-ink">
                      Get a {p.label} key <ExternalLink className="size-3.5" strokeWidth={1.6} />
                    </a>
                    <div className="flex gap-2">
                      <button type="button" className={action} onClick={() => setEditing(null)}>
                        Cancel
                      </button>
                      <button type="submit" className={cn(action, 'border-signal bg-signal text-signal-ink hover:bg-signal/90')} disabled={busy || (key.trim().length < 16 && !(saved?.readable && !key.trim()))}>
                        {busy ? 'Checking…' : saved?.readable && !key.trim() ? 'Save model' : 'Check and save'}
                      </button>
                    </div>
                  </div>
                </form>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
