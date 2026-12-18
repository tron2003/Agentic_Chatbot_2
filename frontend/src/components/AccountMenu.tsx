/**
 * The foot of the sidebar: one account button. Its menu holds what used to be
 * spread down the sidebar: the library, memory, connections, settings, theme
 * and sign out.
 *
 * Keyboard: Enter or Space opens it with the first item focused, arrow keys
 * move, Home and End jump, Escape closes it and returns to the button.
 */
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { Brain, Cable, ChevronUp, Cloud, Library, LogOut, Monitor, Moon, Settings2, Sun } from 'lucide-react';
import type { ThemeChoice } from '@/hooks/useTheme';
import { useAuth } from '@/lib/auth';
import { useChat } from '@/lib/chat-store';
import { cn } from '@/lib/utils';

const THEME_NAME: Record<ThemeChoice, string> = { light: 'Washi', kumo: 'Kumo', dark: 'Night', system: 'System' };

interface AccountMenuProps {
  onOpenLibrary: () => void;
  onOpenMemory: () => void;
  onOpenSettings: () => void;
  theme: ThemeChoice;
  onCycleTheme: () => void;
}

function Item({ icon, label, detail, onSelect, danger }: { icon: ReactNode; label: string; detail?: string; onSelect: () => void; danger?: boolean }) {
  return (
    <button
      type="button"
      role="menuitem"
      tabIndex={-1}
      onClick={onSelect}
      className={cn(
        'flex min-h-[42px] w-full items-center gap-2.5 rounded-[10px] px-3 text-left text-[14px] outline-none transition-colors duration-200 hover:bg-ink/[0.05] focus-visible:bg-ink/[0.07]',
        danger ? 'text-danger' : 'text-ink',
      )}
    >
      <span className={cn('shrink-0', danger ? 'text-danger' : 'text-muted')}>{icon}</span>
      <span className="min-w-0 flex-1 truncate">{label}</span>
      {detail ? <span className="shrink-0 text-[12.5px] text-faint">{detail}</span> : null}
    </button>
  );
}

export function AccountMenu({ onOpenLibrary, onOpenMemory, onOpenSettings, theme, onCycleTheme }: AccountMenuProps) {
  const { meta, serverDown, scopedDocuments: documents, setConnectionsOpen } = useChat();
  const { user, accounts, signOut } = useAuth();
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);

  const name = accounts && user ? user.name || user.email : 'You';
  const initial = (name.trim()[0] ?? 'Y').toUpperCase();
  const model = serverDown ? 'Server unreachable' : meta ? (meta.llm_ready ? meta.model.model : 'Choose a model') : 'Connecting…';
  const linked = (meta?.integrations?.items ?? []).filter((i) => i.kind === 'mcp' && (i.status === 'ok' || i.status === 'idle')).length;
  const memory = meta?.memory?.long_term;
  const ThemeIcon = theme === 'dark' ? Moon : theme === 'kumo' ? Cloud : theme === 'light' ? Sun : Monitor;

  const items = () => Array.from(menu.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);

  const close = (refocus = true) => {
    setOpen(false);
    if (refocus) button.current?.focus();
  };
  const choose = (fn: () => void) => () => {
    close(false);
    fn();
  };

  useEffect(() => {
    if (!open) return;
    requestAnimationFrame(() => items()[0]?.focus());
    const onDown = (e: PointerEvent) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener('pointerdown', onDown);
    return () => document.removeEventListener('pointerdown', onDown);
  }, [open]);

  const onKeyDown = (e: KeyboardEvent) => {
    if (!open) return;
    const list = items();
    const at = list.indexOf(document.activeElement as HTMLElement);
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      close();
    } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const next = e.key === 'ArrowDown' ? (at + 1) % list.length : (at - 1 + list.length) % list.length;
      list[next]?.focus();
    } else if (e.key === 'Home' || e.key === 'End') {
      e.preventDefault();
      list[e.key === 'Home' ? 0 : list.length - 1]?.focus();
    } else if (e.key === 'Tab') {
      setOpen(false);
    }
  };

  return (
    <div ref={root} className="relative" onKeyDown={onKeyDown}>
      {open && (
        <div
          ref={menu}
          role="menu"
          aria-label="Account and tools"
          className="settle-in absolute inset-x-0 bottom-full z-(--z-raised) mb-2 rounded-2xl border border-line bg-raised p-1.5 shadow-lift"
        >
          {accounts && user?.email ? <p className="truncate px-3 pb-1.5 pt-1 text-[12.5px] text-faint">{user.email}</p> : null}
          <Item icon={<Library className="size-4 text-route-docs" strokeWidth={1.6} />} label="Document library" detail={documents.length ? `${documents.length} ${documents.length === 1 ? 'file' : 'files'}` : undefined} onSelect={choose(onOpenLibrary)} />
          {memory !== 'off' && (
            <Item icon={<Brain className="size-4 text-accent" strokeWidth={1.6} />} label="Memory" detail={memory === 'postgres' ? 'Postgres' : memory ? 'in memory' : undefined} onSelect={choose(onOpenMemory)} />
          )}
          <Item icon={<Cable className="size-4 text-route-agent" strokeWidth={1.6} />} label="Connections" detail={linked ? `${linked} on` : undefined} onSelect={choose(() => setConnectionsOpen(true))} />
          <div className="mx-2 my-1 h-px bg-line" role="separator" />
          <Item icon={<Settings2 className="size-4" strokeWidth={1.6} />} label="Settings" detail="Ctrl ," onSelect={choose(onOpenSettings)} />
          <Item icon={<ThemeIcon className="size-4" strokeWidth={1.6} />} label="Theme" detail={THEME_NAME[theme]} onSelect={onCycleTheme} />
          {accounts && <Item icon={<LogOut className="size-4" strokeWidth={1.6} />} label="Sign out" onSelect={choose(() => void signOut())} danger />}
        </div>
      )}
      <button
        ref={button}
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-haspopup="menu"
        aria-expanded={open}
        className={cn(
          'flex min-h-[54px] w-full items-center gap-2.5 rounded-[14px] px-2.5 text-left transition-colors duration-300',
          open ? 'bg-raised ring-1 ring-line dark:ring-0' : 'hover:bg-ink/[0.05]',
        )}
      >
        <span className="flex size-8 shrink-0 items-center justify-center rounded-full bg-accent text-[14px] font-bold text-accent-ink" aria-hidden>
          {initial}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[14px] text-ink">{name}</span>
          <span className="flex items-center gap-1.5 text-[12px] text-faint">
            <span className={cn('size-1.5 shrink-0 rounded-full', serverDown ? 'bg-danger' : meta?.llm_ready ? 'bg-route-agent' : 'bg-route-docs')} aria-hidden />
            <span className="truncate">{model}</span>
          </span>
        </span>
        <ChevronUp className={cn('size-4 shrink-0 text-faint transition-transform duration-300', !open && 'rotate-180')} strokeWidth={1.6} />
      </button>
    </div>
  );
}
