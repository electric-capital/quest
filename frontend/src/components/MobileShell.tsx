import { useState, useEffect, useCallback, useRef } from 'react'
import { Menu, Folder, SquarePen } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import './MobileShell.css'
import { useAppConfig } from '../contexts/AppConfigContext'
import { useNavigationState } from '../contexts/NavigationContext'
import { useProjects } from '../contexts/ProjectsContext'
import { Sidebar } from './Sidebar'
import { ChatPanel } from './ChatPanel'
import { HomeComposer } from './HomeComposer'
import { RequestsView } from './RequestsView'
import { RightPanel } from './RightPanel'
import { SettingsModal } from './SettingsModal'
import { DocsListView } from './docs/DocsListView'
import { DocViewer } from './docs/DocViewer'
import { DocsGateClosed } from './docs/DocsGateClosed'
import type { DocsRoute } from '../utils/docsRoute'
import { TablesGateClosed } from './tables/TablesGateClosed'
import { TableViewer } from './tables/TableViewer'
import { TablesListView } from './tables/TablesListView'
import type { TablesRoute } from '../utils/tablesRoute'
import { AutoProjectsMain } from './autoprojects/AutoProjectsMain'
import type { AutoProjectsRoute } from '../utils/autoprojectsRoute'

interface MobileShellProps {
  activeConversationId: string | null
  projectId: string | null
  onConversationSelect: (id: string, projectId?: string | null) => void
  onNewConversation: (id: string, projectId?: string | null) => void
  onProjectIdLoaded: (conversationId: string, projectId: string) => void
  /** A conversation opened by its URL turned out to be an AutoProject run. */
  onAutoProjectIdLoaded: (conversationId: string, autoprojectId: string) => void
  /** Parsed /docs URL (parseDocsRoute), or null off the docs routes. */
  docsRoute: DocsRoute | null
  /** Whether the `docs` feature gate is open for the current user. */
  docsEnabled: boolean
  /** Parsed /tables URL (parseTablesRoute), or null off the tables routes. */
  tablesRoute: TablesRoute | null
  /** Whether the `tables` feature gate is open for the current user. */
  tablesEnabled: boolean
  /** Parsed /autoprojects URL (parseAutoProjectsRoute), or null off the AutoProjects routes. */
  autoprojectsRoute: AutoProjectsRoute | null
  /** Whether the `autoprojects` feature gate is open for the current user. */
  autoprojectsEnabled: boolean
}

interface ConversationSelectOpts {
  implicit?: boolean
}

/**
 * Phone-width shell rendered by AppContent instead of the desktop
 * Sidebar/ChatPanel/RightPanel row when useIsMobile() matches. Same routes,
 * same data layer — only the layout tree differs: a fixed top bar, a slide-in
 * drawer hosting the existing Sidebar, and a single main pane (chat, home
 * composer, requests, or a Quest Docs, Tables or AutoProjects view). The
 * RightPanel lives in the workspace drawer behind the top bar's folder
 * button, for a chat; the docs, tables and AutoProjects views have no workspace
 * (an AutoProject page shows its files in its main column, and a run's Chat Files
 * in its full-screen run view).
 */
export function MobileShell({
  activeConversationId,
  projectId,
  onConversationSelect,
  onNewConversation,
  onProjectIdLoaded,
  onAutoProjectIdLoaded,
  docsRoute,
  docsEnabled,
  tablesRoute,
  tablesEnabled,
  autoprojectsRoute,
  autoprojectsEnabled,
}: MobileShellProps) {
  const { appName } = useAppConfig()
  const {
    isSettingsOpen,
    setSettingsOpen,
    showRequestsView,
    setShowRequestsView,
  } = useNavigationState()
  const { drilledProjectId, projects } = useProjects()
  const navigate = useNavigate()

  // While the sidebar is drilled into a project, the top bar names that
  // project (folder glyph + name) instead of the app.
  const drilledProject = drilledProjectId
    ? projects.find((p) => p.id === drilledProjectId) ?? null
    : null

  const [drawerOpen, setDrawerOpen] = useState(false)
  const [workspaceOpen, setWorkspaceOpen] = useState(false)
  const shellRef = useRef<HTMLDivElement>(null)

  // iOS Safari viewport hardening. Two failure modes without this:
  // 1. The document itself can be panned/rubber-banded, leaving the shell in
  //    a stuck state (top bar off-screen, gap under the composer). Lock
  //    document scrolling while the shell is mounted.
  // 2. The on-screen keyboard shrinks only the *visual* viewport; Safari then
  //    pans the page to reveal the focused composer. Instead, size the shell
  //    to the visual viewport so the layout resizes and nothing pans, and
  //    reset any residual pan when the keyboard opens/closes.
  useEffect(() => {
    document.documentElement.classList.add('mobile-shell-lock')
    document.body.classList.add('mobile-shell-lock')

    const vv = window.visualViewport
    const applyVisualViewport = () => {
      const shell = shellRef.current
      if (!shell || !vv) return
      // Cover exactly the visible area: height from the visual viewport, and
      // translate by its pan offset. Safari pans the visual viewport for the
      // keyboard even when the document can't scroll, and that pan can't be
      // programmatically reset — so the shell follows it instead, keeping the
      // top bar on-screen and the composer glued above the keyboard.
      shell.style.height = `${vv.height}px`
      shell.style.transform = vv.offsetTop > 0 ? `translateY(${vv.offsetTop}px)` : ''
    }
    vv?.addEventListener('resize', applyVisualViewport)
    vv?.addEventListener('scroll', applyVisualViewport)
    applyVisualViewport()

    return () => {
      vv?.removeEventListener('resize', applyVisualViewport)
      vv?.removeEventListener('scroll', applyVisualViewport)
      if (shellRef.current) {
        shellRef.current.style.height = ''
        shellRef.current.style.transform = ''
      }
      document.documentElement.classList.remove('mobile-shell-lock')
      document.body.classList.remove('mobile-shell-lock')
    }
  }, [])

  // Close both overlays when the Requests view or Settings is toggled (taps
  // inside the drawer's Sidebar). Conversation changes are NOT a close
  // trigger here: explicit picks close the drawer in the wrapped handlers
  // below, while the selections the Sidebar emits as a side effect of
  // drilling in/out of a project (marked opts.implicit) must keep the drawer
  // open — the user is still navigating the drawer, not leaving it.
  useEffect(() => {
    setDrawerOpen(false)
    setWorkspaceOpen(false)
  }, [showRequestsView, isSettingsOpen])

  // Arriving at a docs view (All Docs, a project filter, or a doc) also closes
  // both overlays. Keyed on the docs route only -- never on the pathname --
  // so the implicit project drill-in/out selections above still keep the
  // drawer open, and leaving a docs route is not a close trigger either.
  const docsRouteKey = docsRoute
    ? docsRoute.kind === 'list'
      ? `list:${docsRoute.projectId ?? ''}`
      : `viewer:${docsRoute.docId}`
    : null
  useEffect(() => {
    if (docsRouteKey === null) return
    setDrawerOpen(false)
    setWorkspaceOpen(false)
  }, [docsRouteKey])

  // Same for a tables view (All Tables, a project filter, or a table). The
  // viewer's filter / sort are left out of the key: refining a view is not
  // arriving at one.
  const tablesRouteKey = tablesRoute
    ? tablesRoute.kind === 'list'
      ? `list:${tablesRoute.projectId ?? ''}`
      : `viewer:${tablesRoute.tableId}`
    : null
  useEffect(() => {
    if (tablesRouteKey === null) return
    setDrawerOpen(false)
    setWorkspaceOpen(false)
  }, [tablesRouteKey])

  // Same for an AutoProjects view (a list, New AutoProject, an AutoProject page
  // or one of its runs).
  const autoprojectsRouteKey = autoprojectsRoute
    ? autoprojectsRoute.kind === 'list'
      ? `list:${autoprojectsRoute.archived ? 'archived' : 'active'}`
      : autoprojectsRoute.kind === 'folder'
        ? `folder:${autoprojectsRoute.folderId}`
        : autoprojectsRoute.kind === 'new'
          ? `new:${autoprojectsRoute.folderId ?? ''}`
          : autoprojectsRoute.kind === 'page'
            ? `page:${autoprojectsRoute.autoprojectId}`
            : `run:${autoprojectsRoute.autoprojectId}:${autoprojectsRoute.conversationId}`
    : null
  useEffect(() => {
    if (autoprojectsRouteKey === null) return
    setDrawerOpen(false)
    setWorkspaceOpen(false)
  }, [autoprojectsRouteKey])

  const hasWorkspace = !docsRoute && !tablesRoute && !autoprojectsRoute

  const closeOverlays = useCallback(() => {
    setDrawerOpen(false)
    setWorkspaceOpen(false)
  }, [])

  const handleConversationSelect = useCallback(
    (id: string, projectId?: string | null, opts?: ConversationSelectOpts) => {
      if (!opts?.implicit) {
        setDrawerOpen(false)
      }
      onConversationSelect(id, projectId)
    },
    [onConversationSelect],
  )

  const handleNewConversation = useCallback(
    (id: string, projectId?: string | null) => {
      setDrawerOpen(false)
      onNewConversation(id, projectId)
    },
    [onNewConversation],
  )

  // Top-bar "new chat": go to the home composer, which creates the
  // conversation on first send (inside the drilled project, if any -- see
  // HomeComposer). Nothing is created until the user actually sends.
  const handleTopbarNewChat = useCallback(() => {
    setDrawerOpen(false)
    setWorkspaceOpen(false)
    setShowRequestsView(false)
    navigate('/')
  }, [navigate, setShowRequestsView])

  return (
    <div className="mobile-shell" ref={shellRef}>
      <header className="mobile-topbar">
        <button
          className="mobile-topbar-button"
          onClick={() => {
            setWorkspaceOpen(false)
            setDrawerOpen(true)
          }}
          aria-label="Open menu"
        >
          <Menu size={22} />
        </button>
        <button
          className="mobile-topbar-button"
          onClick={handleTopbarNewChat}
          aria-label="New chat"
        >
          <SquarePen size={20} />
        </button>
        <div className="mobile-topbar-title">
          {drilledProject ? (
            <>
              <Folder size={16} className="mobile-topbar-title-icon" aria-hidden="true" />
              <span className="mobile-topbar-title-text">{drilledProject.name}</span>
            </>
          ) : (
            <span className="mobile-topbar-title-text">{appName}</span>
          )}
        </div>
        {/* No workspace beside a docs, tables or AutoProjects view (desktop hides
            the RightPanel there too); keep the slot so the title stays put. */}
        {!hasWorkspace ? (
          <span className="mobile-topbar-button mobile-topbar-button-end" aria-hidden="true" />
        ) : (
          <button
            className="mobile-topbar-button mobile-topbar-button-end"
            onClick={() => {
              setDrawerOpen(false)
              setWorkspaceOpen(true)
            }}
            aria-label="Open workspace"
          >
            <Folder size={20} />
          </button>
        )}
      </header>

      <div className="mobile-main">
        {showRequestsView ? (
          <RequestsView />
        ) : docsRoute ? (
          <div className="main-content docs-main">
            {!docsEnabled ? (
              <DocsGateClosed />
            ) : docsRoute.kind === 'list' ? (
              <DocsListView projectId={docsRoute.projectId} />
            ) : (
              <DocViewer docId={docsRoute.docId} />
            )}
          </div>
        ) : tablesRoute ? (
          <div className="main-content docs-main tables-main">
            {!tablesEnabled ? (
              <TablesGateClosed />
            ) : tablesRoute.kind === 'list' ? (
              <TablesListView projectId={tablesRoute.projectId} />
            ) : (
              <TableViewer
                tableId={tablesRoute.tableId}
                filter={tablesRoute.filter}
                sort={tablesRoute.sort}
              />
            )}
          </div>
        ) : autoprojectsRoute ? (
          <div className="main-content docs-main">
            <AutoProjectsMain route={autoprojectsRoute} enabled={autoprojectsEnabled} />
          </div>
        ) : activeConversationId ? (
          <ChatPanel
            conversationId={activeConversationId}
            onProjectIdLoaded={onProjectIdLoaded}
            onAutoProjectIdLoaded={onAutoProjectIdLoaded}
          />
        ) : (
          <HomeComposer onNewConversation={handleNewConversation} />
        )}
      </div>

      <div
        className={`mobile-drawer-overlay${drawerOpen || workspaceOpen ? ' open' : ''}`}
        onClick={closeOverlays}
      />
      <div className={`mobile-drawer${drawerOpen ? ' open' : ''}`}>
        <Sidebar
          activeConversationId={activeConversationId}
          onConversationSelect={handleConversationSelect}
          onNewConversation={handleNewConversation}
          onNavigateAway={closeOverlays}
        />
      </div>
      <div className={`mobile-workspace-drawer${workspaceOpen ? ' open' : ''}`}>
        <RightPanel
          conversationId={activeConversationId}
          projectId={projectId}
        />
      </div>

      <SettingsModal isOpen={isSettingsOpen} onClose={() => setSettingsOpen(false)} />
    </div>
  )
}
