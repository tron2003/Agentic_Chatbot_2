import { Download, Library, PanelLeft } from 'lucide-react';
import { useChat } from '@/lib/chat-store';
import { cn } from '@/lib/utils';

/**
 * A quiet header: the project and the chat's title in the display face, separated by a
 * full-width slash (／), and two small actions. No panels or glass: it sits on the paper.
 */
export function TopBar({ sidebarOpen, onToggleSidebar, onOpenLibrary }: { sidebarOpen: boolean; onToggleSidebar: () => void; onOpenLibrary: () => void }) {
  const { activeId, conversations, exportConversation, scopedDocuments: documents, activeProject, openProject } = useChat();
  const title = conversations.find((c) => c.id === activeId)?.title;
  const pill =
    'inline-flex h-9 items-center gap-1.5 rounded-control border border-line-strong/70 px-3.5 text-[13px] text-muted transition-colors duration-300 hover:border-line-strong hover:text-ink';

  return (
    <header className="pointer-events-none absolute inset-x-0 top-0 z-(--z-topbar)">
      <div className={cn('pointer-events-auto flex min-h-[68px] items-center gap-3 px-4 sm:px-8', title && 'border-b border-line/70')}>
        {!sidebarOpen && (
          <button type="button" onClick={onToggleSidebar} className="rounded-[10px] p-2 text-muted transition-colors hover:bg-ink/[0.05] hover:text-ink" aria-label="Open sidebar">
            <PanelLeft className="size-[18px]" strokeWidth={1.6} />
          </button>
        )}
        {activeProject && activeId ? (
          <>
            <button
              type="button"
              onClick={() => openProject(activeProject.id)}
              className="min-w-0 max-w-[35%] shrink-0 truncate text-[13.5px] text-muted transition-colors hover:text-ink"
              title={`Back to ${activeProject.name}`}
            >
              {activeProject.name}
            </button>
            <span className="text-line-strong" aria-hidden>
              ／
            </span>
          </>
        ) : null}
        {title ? <h1 className="min-w-0 truncate font-display text-[19px] font-semibold text-ink">{title}</h1> : null}
        <div className="ml-auto flex items-center gap-2">
          {activeId && (
            <button type="button" onClick={() => void exportConversation(activeId)} className={pill} title="Download this conversation as Markdown">
              <Download className="size-4" strokeWidth={1.6} />
              <span className="hidden sm:inline">Export</span>
            </button>
          )}
          <button type="button" onClick={onOpenLibrary} className={cn(pill, sidebarOpen && 'lg:hidden')}>
            <Library className="size-4 text-route-docs" strokeWidth={1.6} />
            <span className="hidden sm:inline">Documents</span>
            {documents.length ? <span className="text-faint">{documents.length}</span> : null}
          </button>
        </div>
      </div>
    </header>
  );
}
