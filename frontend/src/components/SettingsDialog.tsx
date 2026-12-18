/**
 * Settings: everything that used to fill the bottom of the sidebar, in one window
 * (opened from the account menu, or Ctrl+,).
 *
 * General: theme, typing speed, model, today's usage. The library, memory and
 * connections sections say what's there and open their own panels; Model also holds
 * your own API keys; Account shows who is signed in, name, password, data download,
 * account deletion, the daily limits and Sign out.
 */
import { useEffect, useState, type ReactNode } from 'react';
import { Brain, Cable, Cpu, Library, LogOut, Settings2, UserRound } from 'lucide-react';
import { AccountControls } from '@/components/settings/AccountControls';
import { OwnKeys } from '@/components/settings/OwnKeys';
import { Dialog } from '@/components/ui/Dialog';
import type { ThemeChoice } from '@/hooks/useTheme';
import { api } from '@/lib/api';
import { useAuth } from '@/lib/auth';
import { useChat } from '@/lib/chat-store';
import type { Integration, Usage } from '@/lib/types';
import { TYPING_SPEEDS } from '@/lib/typing';
import { APP_NAME_FALLBACK, cn } from '@/lib/utils';

export type SettingsSection = 'general' | 'model' | 'library' | 'memory' | 'connections' | 'account';

const SECTIONS: { id: SettingsSection; label: string; icon: typeof Settings2 }[] = [
  { id: 'general', label: 'General', icon: Settings2 },
  { id: 'model', label: 'Model', icon: Cpu },
  { id: 'library', label: 'Document library', icon: Library },
  { id: 'memory', label: 'Memory', icon: Brain },
  { id: 'connections', label: 'Connections', icon: Cable },
  { id: 'account', label: 'Account and usage', icon: UserRound },
];

const THEMES: { id: ThemeChoice; label: string }[] = [
  { id: 'light', label: 'Washi' },
  { id: 'kumo', label: 'Kumo' },
  { id: 'dark', label: 'Night' },
  { id: 'system', label: 'System' },
];

interface SettingsProps {
  open: boolean;
  onClose: () => void;
  section: SettingsSection;
  onSection: (s: SettingsSection) => void;
  theme: ThemeChoice;
  onTheme: (t: ThemeChoice) => void;
  onOpenLibrary: () => void;
  onOpenMemory: () => void;
}

/** A row: label and help on the left, the control on the right (stacked on phones). */
function Row({ label, help, children }: { label: string; help?: ReactNode; children?: ReactNode }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3 border-b border-line py-5 last:border-b-0">
      <div className="min-w-0 flex-1 basis-[220px]">
        <p className="text-[15px] font-medium text-ink">{label}</p>
        {help ? <div className="mt-1 text-[13.5px] leading-relaxed text-muted">{help}</div> : null}
      </div>
      {children}
    </div>
  );
}

function Segmented<T extends string>({ label, value, options, onChange }: { label: string; value: T; options: { id: T; label: string; title?: string }[]; onChange: (v: T) => void }) {
  return (
    <div role="group" aria-label={label} className="flex rounded-control bg-ink/[0.06] p-1">
      {options.map((o) => (
        <button
          key={o.id}
          type="button"
          onClick={() => onChange(o.id)}
          aria-pressed={value === o.id}
          title={o.title}
          className={cn(
            'min-h-[36px] rounded-control px-3.5 text-[13.5px] transition-colors duration-300',
            value === o.id ? 'bg-raised font-medium text-ink shadow-sm' : 'text-muted hover:text-ink',
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

const action =
  'inline-flex min-h-[40px] items-center gap-2 rounded-control border border-line-strong px-4 text-[14px] text-ink transition-colors duration-300 hover:bg-ink/[0.04] disabled:opacity-50';

function statusTone(status: string) {
  if (status === 'ok' || status === 'idle') return 'bg-route-agent';
  if (status === 'unknown') return 'bg-line-strong';
  if (status === 'skipped' || status === 'disabled' || status === 'connecting') return 'bg-route-docs';
  return 'bg-danger';
}

function kindLabel(kind: Integration['kind'], app: string): string {
  return { agent: `Agent ${app} can ask`, inbound: `Lets other apps use ${app}`, webhook: 'Sends events', mcp: 'MCP server' }[kind];
}

function useUsage(open: boolean) {
  const { streaming } = useChat();
  const [usage, setUsage] = useState<Usage | null>(null);
  useEffect(() => {
    if (!open || streaming) return;
    let cancelled = false;
    api.usage().then((u) => !cancelled && setUsage(u), () => undefined);
    return () => {
      cancelled = true;
    };
  }, [open, streaming]);
  return usage;
}

/**
 * One usage bar. With a limit, the bar fills toward it (red once it's reached, if enforced).
 * `enforced` false (the admin): the same bar in a quieter colour, since the limit doesn't apply.
 * No limit at all: the number alone.
 */
function Meter({ label, used, limit, unit = '', enforced = true }: { label: string; used: number; limit: number | null; unit?: string; enforced?: boolean }) {
  const pct = limit ? Math.min(100, (used / limit) * 100) : 0;
  const full = enforced && pct >= 100;
  return (
    <div>
      <p className="flex items-baseline justify-between gap-3 text-[14px]">
        <span className="text-ink">{label}</span>
        <span className="tabular-nums text-muted">
          <span className={cn('font-medium', full ? 'text-danger' : 'text-ink')}>
            {used.toLocaleString()}
            {unit}
          </span>
          {limit ? ` of ${limit.toLocaleString()}${unit}` : <span className="text-faint"> · no limit</span>}
        </span>
      </p>
      {limit ? (
        <span
          className="mt-2 block h-1.5 overflow-hidden rounded-full bg-line"
          role="meter"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={limit}
          aria-valuenow={Math.min(used, limit)}
        >
          <span
            className={cn('block h-full min-w-[3px] rounded-full transition-[width] duration-500', full ? 'bg-danger' : enforced ? 'bg-accent' : 'bg-accent/45')}
            style={{ width: `${pct}%` }}
          />
        </span>
      ) : null}
    </div>
  );
}

export function SettingsDialog({ open, onClose, section, onSection, theme, onTheme, onOpenLibrary, onOpenMemory }: SettingsProps) {
  const { meta, serverDown, typingSpeed, setTypingSpeed, setModelPickerOpen, setConnectionsOpen, scopedDocuments: documents } = useChat();
  const { user, accounts, signOut } = useAuth();
  const usage = useUsage(open);
  const app = meta?.app_name ?? APP_NAME_FALLBACK;
  const canPickModel = !accounts || !!user?.is_admin;
  const integrations = meta?.integrations?.items ?? [];
  const passages = documents.reduce((n, d) => n + d.chunks, 0);
  const memory = meta?.memory?.long_term;
  const hours = usage ? Math.max(1, Math.round(usage.resets_in_seconds / 3600)) : 0;

  // Opening a panel replaces this window, so only one layer is ever open.
  const openPanel = (fn: () => void) => () => {
    onClose();
    window.setTimeout(fn, 160);
  };

  const ownKey = meta?.model_source === 'own_key' ? ' · your own key' : '';
  const modelLine = serverDown ? 'Server unreachable' : meta ? (meta.llm_ready ? `${meta.model.provider}: ${meta.model.model}${ownKey}` : (meta.llm_error ?? 'No model chosen yet')) : 'Connecting…';

  return (
    <Dialog
      open={open}
      onClose={onClose}
      labelledBy="settings-title"
      initialFocus="container"
      layer="z-(--z-settings)"
      className="flex h-[min(660px,92vh)] max-w-[940px] flex-col overflow-hidden sm:flex-row"
    >
      <nav className="flex shrink-0 flex-col border-b border-line bg-sunk sm:w-[232px] sm:border-b-0 sm:border-r" aria-label="Settings sections">
        <h2 id="settings-title" className="px-6 pb-2 pt-6 font-display text-[22px] font-semibold text-ink sm:pb-4">
          Settings
        </h2>
        <ul className="scroll-quiet flex gap-1 overflow-x-auto px-3 pb-3 sm:flex-col sm:overflow-visible sm:pb-0">
          {SECTIONS.map((s) => (
            <li key={s.id} className="shrink-0">
              <button
                type="button"
                onClick={() => onSection(s.id)}
                aria-current={section === s.id ? 'page' : undefined}
                className={cn(
                  'flex min-h-[42px] w-full items-center gap-2.5 whitespace-nowrap rounded-[10px] px-3 text-left text-[14.5px] transition-colors duration-300',
                  section === s.id ? 'bg-raised font-medium text-ink ring-1 ring-line dark:ring-0' : 'text-muted hover:bg-ink/[0.04] hover:text-ink',
                )}
              >
                <s.icon className="size-4 shrink-0" strokeWidth={1.6} />
                {s.label}
              </button>
            </li>
          ))}
        </ul>
        {accounts && (
          <button
            type="button"
            onClick={() => void signOut()}
            className="mx-3 mb-4 mt-auto hidden min-h-[42px] items-center gap-2.5 rounded-[10px] px-3 text-[14.5px] text-danger transition-colors hover:bg-danger/10 sm:flex"
          >
            <LogOut className="size-4" strokeWidth={1.6} /> Sign out
          </button>
        )}
      </nav>

      <section className="scroll-quiet min-h-0 flex-1 overflow-y-auto px-6 pb-6 pt-5 sm:px-8 sm:pt-7">
        {section === 'general' && (
          <>
            <h3 className="font-display text-[20px] font-semibold text-ink">General</h3>
            <Row label="Theme" help="Washi (paper) or Kumo (clean white) by day, Tsukimi by night. System follows your computer.">
              <Segmented label="Theme" value={theme} options={THEMES} onChange={onTheme} />
            </Row>
            <Row label="Typing speed" help="How fast answers appear on screen.">
              <Segmented
                label="Typing speed"
                value={typingSpeed}
                options={TYPING_SPEEDS.map((s) => ({ id: s.id, label: s.label, title: s.id === 'instant' ? 'As fast as they arrive' : `About ${s.cps} characters per second` }))}
                onChange={setTypingSpeed}
              />
            </Row>
            <Row
              label="Model"
              help={
                <span className="flex items-center gap-2">
                  <span className={cn('size-2 shrink-0 rounded-full', serverDown ? 'bg-danger' : meta?.llm_ready ? 'bg-route-agent' : 'bg-route-docs')} aria-hidden />
                  <span className="min-w-0 truncate">{modelLine}</span>
                </span>
              }
            >
              <button type="button" className={action} disabled={!canPickModel || serverDown || !meta} onClick={() => setModelPickerOpen(true)}>
                Change model
              </button>
            </Row>
            {usage?.limited && usage.messages.limit ? (
              <Row label="Today" help={`Resets at midnight UTC, in about ${hours} h.`}>
                <div className="w-full sm:w-[260px]">
                  <Meter label="Messages" used={usage.messages.used} limit={usage.messages.limit} />
                </div>
              </Row>
            ) : null}
          </>
        )}

        {section === 'model' && (
          <>
            <h3 className="font-display text-[20px] font-semibold text-ink">Model</h3>
            <Row label="Answers" help={modelLine}>
              <button type="button" className={action} disabled={!canPickModel || serverDown || !meta} onClick={() => setModelPickerOpen(true)}>
                <Cpu className="size-4" strokeWidth={1.6} /> Choose a model
              </button>
            </Row>
            {meta?.router_model && (
              <Row label="Routing, titles and summaries" help={`${meta.router_model.provider}: ${meta.router_model.model}`} />
            )}
            {meta?.model_fallback?.length ? (
              <Row
                label="When it's busy"
                help={`If ${meta.model.provider} is rate limited or down, answers move to ${meta.model_fallback.join(', then ')} automatically.`}
              />
            ) : null}
            {!canPickModel && <p className="pt-4 text-[13.5px] text-muted">The admin chooses the model for everyone on this server.</p>}
            <OwnKeys />
          </>
        )}

        {section === 'library' && (
          <>
            <h3 className="font-display text-[20px] font-semibold text-ink">Document library</h3>
            <Row
              label={`${documents.length} ${documents.length === 1 ? 'file' : 'files'}`}
              help={documents.length ? `${passages} passages ${app} can cite in answers.` : 'Add PDFs, Word files or spreadsheets to ask about them.'}
            >
              <button type="button" className={action} onClick={openPanel(onOpenLibrary)}>
                <Library className="size-4 text-route-docs" strokeWidth={1.6} /> Open library
              </button>
            </Row>
            {meta?.limits?.max_upload_mb ? <Row label="Largest file" help={`${meta.limits.max_upload_mb} MB per file`} /> : null}
          </>
        )}

        {section === 'memory' && (
          <>
            <h3 className="font-display text-[20px] font-semibold text-ink">Memory</h3>
            <Row
              label="Long-term memory"
              help={
                memory === 'off'
                  ? 'Switched off on this server.'
                  : memory === 'postgres'
                    ? `${app} remembers facts you share across chats. Saved in PostgreSQL.`
                    : `${app} remembers facts you share across chats. Kept in server memory until PostgreSQL is reachable.`
              }
            >
              {memory !== 'off' && (
                <button type="button" className={action} onClick={openPanel(onOpenMemory)}>
                  <Brain className="size-4 text-accent" strokeWidth={1.6} /> See what it knows
                </button>
              )}
            </Row>
          </>
        )}

        {section === 'connections' && (
          <>
            <div className="flex flex-wrap items-center justify-between gap-3">
              <h3 className="font-display text-[20px] font-semibold text-ink">Connections</h3>
              <button type="button" className={action} onClick={openPanel(() => setConnectionsOpen(true))}>
                <Cable className="size-4 text-route-agent" strokeWidth={1.6} /> Manage
              </button>
            </div>
            {meta?.integrations?.error ? <p className="pt-3 text-[13.5px] text-danger">{meta.integrations.error}</p> : null}
            {integrations.length ? (
              <ul className="pt-3">
                {integrations.map((i) => (
                  <li key={i.name} className="flex items-center gap-3 border-b border-line py-3.5 last:border-b-0" title={i.detail}>
                    <span className={cn('size-2 shrink-0 rounded-full', statusTone(i.status))} aria-hidden />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-[14.5px] text-ink">{i.label}</span>
                      <span className="block truncate text-[12.5px] text-faint">{kindLabel(i.kind, app)}</span>
                    </span>
                    <span className="shrink-0 text-[13px] text-muted">
                      {i.status === 'ok' || i.status === 'idle' ? (i.kind === 'mcp' ? i.detail : 'on') : i.status}
                    </span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="pt-4 text-[14px] leading-relaxed text-muted">No connections yet. Add MCP servers like GitHub or Notion to give {app} more tools.</p>
            )}
            {meta ? <p className="pt-4 text-[13px] text-faint">{meta.tools.length} tools ready. Actions wait for your OK.</p> : null}
          </>
        )}

        {section === 'account' && (
          <>
            <h3 className="font-display text-[20px] font-semibold text-ink">Account and usage</h3>
            {accounts && user ? (
              <Row label={user.name || user.email} help={`${user.email}${user.is_admin ? ' · Admin' : ''}`}>
                <button type="button" className={cn(action, 'text-danger')} onClick={() => void signOut()}>
                  <LogOut className="size-4" strokeWidth={1.6} /> Sign out
                </button>
              </Row>
            ) : (
              <Row label="Local mode" help="Accounts are off on this server, so everything belongs to one local user." />
            )}
            {accounts && user ? <AccountControls /> : null}
            {usage ? (
              <div className="space-y-5 pt-5">
                <p className="text-[13.5px] leading-relaxed text-muted">
                  {usage.limited
                    ? `Today's usage against your daily limits. They reset at midnight UTC, in about ${hours} h.`
                    : usage.messages.limit || usage.tokens.limit || usage.storage_mb.limit
                      ? `Today's usage against the daily limits other accounts have. As ${user?.is_admin ? 'admin' : 'an exempt account'} they don't apply to you. Counts reset at midnight UTC, in about ${hours} h.`
                      : 'Today’s usage. There are no daily limits on this server.'}
                </p>
                <Meter label="Messages today" used={usage.messages.used} limit={usage.messages.limit} enforced={usage.limited} />
                <Meter label="Tokens today" used={usage.tokens.used} limit={usage.tokens.limit} enforced={usage.limited} />
                <Meter label="Uploaded today" used={usage.upload_mb.used} limit={usage.upload_mb.limit} unit=" MB" enforced={usage.limited} />
                <Meter label="Documents" used={usage.documents.used} limit={usage.documents.limit} enforced={usage.limited} />
                <Meter label="Storage" used={usage.storage_mb.used} limit={usage.storage_mb.limit} unit=" MB" enforced={usage.limited} />
              </div>
            ) : null}
          </>
        )}
      </section>
    </Dialog>
  );
}
