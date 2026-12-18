import { lazy, Suspense, useEffect, useState, type ReactNode } from 'react';
import { AuthGate } from '@/components/AuthGate';
import { ChatView } from '@/components/ChatView';
import { preloadMarkdown } from '@/components/LazyMarkdown';
import { ProjectHome } from '@/components/ProjectHome';
import { ApiKeyDialog, SetupBanner, Toasts } from '@/components/Overlays';
import type { SettingsSection } from '@/components/SettingsDialog';
import { Sidebar } from '@/components/Sidebar';
import { TopBar } from '@/components/TopBar';
import { NightSky } from '@/components/ui/Marks';
import { Welcome } from '@/components/Welcome';
import { useTheme } from '@/hooks/useTheme';
import { ChatProvider, useChat } from '@/lib/chat-store';
import { cn } from '@/lib/utils';

// Panels load the first time they open, so the first page doesn't carry them.
const LibraryPanel = lazy(() => import('@/components/LibraryPanel').then((m) => ({ default: m.LibraryPanel })));
const MemoryPanel = lazy(() => import('@/components/MemoryPanel').then((m) => ({ default: m.MemoryPanel })));
const ConnectionsPanel = lazy(() => import('@/components/ConnectionsPanel').then((m) => ({ default: m.ConnectionsPanel })));
const ModelPicker = lazy(() => import('@/components/ModelPicker').then((m) => ({ default: m.ModelPicker })));
const SettingsDialog = lazy(() => import('@/components/SettingsDialog').then((m) => ({ default: m.SettingsDialog })));

/**
 * Mounts a lazily loaded panel once it has been opened, and keeps it mounted after,
 * so its closing animation still plays and reopening is instant.
 */
function WhenOpened({ open, children }: { open: boolean; children: ReactNode }) {
  const [opened, setOpened] = useState(open);
  useEffect(() => {
    if (open) setOpened(true);
  }, [open]);
  if (!open && !opened) return null;
  return <Suspense fallback={null}>{children}</Suspense>;
}

function focusComposer() {
  requestAnimationFrame(() => document.getElementById('composer-input')?.focus());
}

function Shell() {
  const {
    hasMessages, activeId, loadingConversation, newChat, stop, streaming, meta, memoryPanelOpen, setMemoryPanelOpen, connectionsOpen,
    setConnectionsOpen, activeProjectId, modelPickerOpen,
  } = useChat();
  const { choice, cycle, setChoice } = useTheme();
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth >= 1024);
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsSection, setSettingsSection] = useState<SettingsSection>('general');
  const showHome = !activeId && !hasMessages && !loadingConversation;
  const showWelcome = showHome && !activeProjectId;
  const showProject = showHome && !!activeProjectId;

  useEffect(() => {
    if (meta?.app_name) document.title = meta.app_name;
  }, [meta?.app_name]);

  // Fetch the answer renderer while the user reads the home page or types.
  useEffect(() => preloadMarkdown(), []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = (e.target as HTMLElement)?.closest('input, textarea, [contenteditable="true"]');
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        newChat();
        focusComposer();
      } else if ((e.metaKey || e.ctrlKey) && e.key === ',') {
        e.preventDefault();
        setSettingsOpen(true);
      } else if (e.key === 'Escape' && streaming) {
        stop();
      } else if (e.key === '/' && !typing) {
        e.preventDefault();
        focusComposer();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [newChat, stop, streaming]);

  return (
    <div className="relative h-full overflow-hidden">
      <NightSky />
      <Sidebar
        open={sidebarOpen}
        onClose={() => setSidebarOpen(false)}
        onOpenLibrary={() => setLibraryOpen(true)}
        onOpenMemory={() => setMemoryPanelOpen(true)}
        onOpenSettings={() => setSettingsOpen(true)}
        theme={choice}
        onCycleTheme={cycle}
      />
      <main className={cn('relative z-(--z-raised) h-full transition-[margin] duration-500 ease-out', sidebarOpen && 'lg:ml-[272px]')}>
        <TopBar sidebarOpen={sidebarOpen} onToggleSidebar={() => setSidebarOpen(true)} onOpenLibrary={() => setLibraryOpen(true)} />
        <div className="pointer-events-none absolute inset-x-0 top-0 z-(--z-raised) flex justify-center">
          <div className="pointer-events-auto">
            <SetupBanner />
          </div>
        </div>
        {showWelcome ? (
          <div className="scroll-quiet h-full overflow-y-auto">
            <Welcome onOpenLibrary={() => setLibraryOpen(true)} />
          </div>
        ) : showProject ? (
          <div className="scroll-quiet h-full overflow-y-auto">
            <ProjectHome onOpenLibrary={() => setLibraryOpen(true)} />
          </div>
        ) : (
          <ChatView />
        )}
      </main>
      <WhenOpened open={libraryOpen}>
        <LibraryPanel open={libraryOpen} onClose={() => setLibraryOpen(false)} />
      </WhenOpened>
      <WhenOpened open={memoryPanelOpen}>
        <MemoryPanel open={memoryPanelOpen} onClose={() => setMemoryPanelOpen(false)} />
      </WhenOpened>
      <WhenOpened open={connectionsOpen}>
        <ConnectionsPanel open={connectionsOpen} onClose={() => setConnectionsOpen(false)} />
      </WhenOpened>
      <WhenOpened open={settingsOpen}>
        <SettingsDialog
          open={settingsOpen}
          onClose={() => setSettingsOpen(false)}
          section={settingsSection}
          onSection={setSettingsSection}
          theme={choice}
          onTheme={setChoice}
          onOpenLibrary={() => setLibraryOpen(true)}
          onOpenMemory={() => setMemoryPanelOpen(true)}
        />
      </WhenOpened>
      <WhenOpened open={modelPickerOpen}>
        <ModelPicker />
      </WhenOpened>
      <Toasts />
      <ApiKeyDialog />
    </div>
  );
}

export default function App() {
  return (
    <AuthGate>
      <ChatProvider>
        <Shell />
      </ChatProvider>
    </AuthGate>
  );
}
