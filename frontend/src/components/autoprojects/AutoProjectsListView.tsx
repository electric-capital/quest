import { Fragment, useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  Archive,
  ArchiveRestore,
  ChevronRight,
  Folder,
  FolderInput,
  FolderPlus,
  ListChecks,
  LoaderCircle,
  MoreHorizontal,
  Pencil,
  Pin,
  PinOff,
  Plus,
  Trash2,
} from 'lucide-react'
import './AutoProjectsListView.css'
import {
  archiveAutoProject,
  createAutoProjectFolder,
  deleteAutoProject,
  deleteAutoProjectFolder,
  unarchiveAutoProject,
  updateAutoProject,
  updateAutoProjectFolder,
} from '../../api/autoprojectsApi'
import type { AutoProjectFolder, AutoProjectListRow } from '../../api/types'
import { PUBLIC_AUTOPROJECT_TITLE } from '../../constants/autoprojects'
import { useAutoProjects } from '../../hooks/useAutoProjects'
import { useAutoProjectFolders } from '../../hooks/useAutoProjectFolders'
import { useAutoProjectUnread } from '../../hooks/useAutoProjectUnread'
import {
  buildFolderBreadcrumbs,
  collectDescendantFolderIds,
  deriveSubfolders,
  formatFolderPathLabel,
} from '../../utils/autoprojectFolders'
import { formatRelativeTimestamp, parseUTCTimestamp } from '../../utils/formatters'
import {
  autoprojectFolderPath,
  autoprojectPath,
  autoprojectsListPath,
  newAutoProjectPath,
} from '../../utils/autoprojectsRoute'
import { errorMessage } from '../../utils/errorMessage'
import { DocConfirmDialog } from '../docs/DocConfirmDialog'
import { GlobeIcon } from '../sidebar/icons'
import { FolderNameDialog, FolderPickerDialog } from './AutoProjectFolderDialogs'
import { AutoProjectNotice } from './AutoProjectNotice'
import { AutoProjectLoadError, AutoProjectViewState } from './AutoProjectViewState'

type RowAction = 'archive' | 'unarchive'

function formatFolderCounts(folder: AutoProjectFolder): string {
  const parts: string[] = []
  if (folder.subfolder_count > 0) {
    parts.push(`${folder.subfolder_count} ${folder.subfolder_count === 1 ? 'folder' : 'folders'}`)
  }
  if (folder.autoproject_count > 0) {
    parts.push(
      `${folder.autoproject_count} ${folder.autoproject_count === 1 ? 'AutoProject' : 'AutoProjects'}`,
    )
  }
  return parts.length > 0 ? parts.join(' · ') : 'Empty'
}

/**
 * The AutoProjects folder listing (/autoprojects, /autoprojects/folders/<id>,
 * and /autoprojects?archived=true).
 *
 * For active views (root and any nested folder): shows the current folder's
 * direct subfolders in a grid layout with the list of AutoProjects directly in
 * that folder below. Folders are identified by UUID primary keys so renaming
 * or moving never breaks permalinks, support arbitrary nesting depth with
 * breadcrumb navigation, and can be pinned to the sidebar AutoProjects section
 * as shortcuts.
 */
export function AutoProjectsListView({
  archived,
  folderId = null,
}: {
  archived: boolean
  folderId?: string | null
}) {
  const navigate = useNavigate()
  const { autoprojects, loading, error, refresh } = useAutoProjects({ archived })
  const {
    folders,
    loading: foldersLoading,
    error: foldersError,
    refresh: refreshFolders,
  } = useAutoProjectFolders()

  const [pending, setPending] = useState<Record<string, boolean>>({})
  const [actionError, setActionError] = useState<string | null>(null)

  // AutoProject delete dialog
  const [deleteTarget, setDeleteTarget] = useState<AutoProjectListRow | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState<string | null>(null)

  // AutoProject move dialog
  const [moveAutoProjectTarget, setMoveAutoProjectTarget] = useState<AutoProjectListRow | null>(null)
  const [movingAutoProject, setMovingAutoProject] = useState(false)
  const [moveAutoProjectError, setMoveAutoProjectError] = useState<string | null>(null)

  // Folder create dialog
  const [createFolderOpen, setCreateFolderOpen] = useState(false)
  const [creatingFolder, setCreatingFolder] = useState(false)
  const [createFolderError, setCreateFolderError] = useState<string | null>(null)

  // Folder rename dialog
  const [renameFolderTarget, setRenameFolderTarget] = useState<AutoProjectFolder | null>(null)
  const [renamingFolder, setRenamingFolder] = useState(false)
  const [renameFolderError, setRenameFolderError] = useState<string | null>(null)

  // Folder move dialog
  const [moveFolderTarget, setMoveFolderTarget] = useState<AutoProjectFolder | null>(null)
  const [movingFolder, setMovingFolder] = useState(false)
  const [moveFolderError, setMoveFolderError] = useState<string | null>(null)

  // Folder delete dialog
  const [deleteFolderTarget, setDeleteFolderTarget] = useState<AutoProjectFolder | null>(null)
  const [deletingFolder, setDeletingFolder] = useState(false)
  const [deleteFolderError, setDeleteFolderError] = useState<string | null>(null)

  // Open "..." menu on a folder card (at most one at a time)
  const [openMenuFolderId, setOpenMenuFolderId] = useState<string | null>(null)

  useEffect(() => {
    if (!openMenuFolderId) return
    const close = () => setOpenMenuFolderId(null)
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpenMenuFolderId(null)
    }
    document.addEventListener('click', close)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('click', close)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [openMenuFolderId])

  // Clear inline notices when navigating between folders / views.
  useEffect(() => {
    setActionError(null)
    setOpenMenuFolderId(null)
  }, [folderId, archived])

  const foldersById = useMemo(() => new Map(folders.map((f) => [f.id, f])), [folders])
  const currentFolder = folderId ? (foldersById.get(folderId) ?? null) : null
  const breadcrumbs = useMemo(
    () => (folderId ? buildFolderBreadcrumbs(folders, folderId) : []),
    [folders, folderId],
  )
  const subfolders = useMemo(
    () => (archived ? [] : deriveSubfolders(folders, folderId)),
    [archived, folders, folderId],
  )
  const visibleAutoProjects = useMemo(
    () => (archived ? autoprojects : autoprojects.filter((ap) => ap.folder_id === folderId)),
    [archived, autoprojects, folderId],
  )
  const moveFolderDisabledIds = useMemo(
    () => (moveFolderTarget ? collectDescendantFolderIds(folders, moveFolderTarget.id) : undefined),
    [folders, moveFolderTarget],
  )

  const refreshAll = useCallback(async () => {
    await Promise.all([refresh(), refreshFolders()])
  }, [refresh, refreshFolders])

  const setItemPending = useCallback((id: string, value: boolean) => {
    setPending((prev) => {
      const next = { ...prev }
      if (value) next[id] = true
      else delete next[id]
      return next
    })
  }, [])

  // --- AutoProject row actions ----------------------------------------------

  const runRowAction = useCallback(
    async (row: AutoProjectListRow, action: RowAction) => {
      setItemPending(row.id, true)
      setActionError(null)
      try {
        if (action === 'archive') await archiveAutoProject(row.id)
        else await unarchiveAutoProject(row.id)
        await refreshAll()
      } catch (err) {
        const verb = action === 'archive' ? 'archived' : 'unarchived'
        setActionError(errorMessage(err, `"${row.title}" could not be ${verb}.`))
      } finally {
        setItemPending(row.id, false)
      }
    },
    [refreshAll, setItemPending],
  )

  const openDelete = useCallback((row: AutoProjectListRow) => {
    setDeleteError(null)
    setDeleteTarget(row)
  }, [])

  const confirmDelete = useCallback(async () => {
    if (!deleteTarget) return
    const row = deleteTarget
    setDeleting(true)
    setDeleteError(null)
    setItemPending(row.id, true)
    try {
      await deleteAutoProject(row.id)
      setDeleteTarget(null)
      await refreshAll()
    } catch (err) {
      setDeleteError(errorMessage(err, 'The AutoProject could not be deleted.'))
    } finally {
      setDeleting(false)
      setItemPending(row.id, false)
    }
  }, [deleteTarget, refreshAll, setItemPending])

  const openMoveAutoProject = useCallback((row: AutoProjectListRow) => {
    setMoveAutoProjectError(null)
    setMoveAutoProjectTarget(row)
  }, [])

  const confirmMoveAutoProject = useCallback(
    async (destinationFolderId: string | null) => {
      if (!moveAutoProjectTarget) return
      const row = moveAutoProjectTarget
      setMovingAutoProject(true)
      setMoveAutoProjectError(null)
      setItemPending(row.id, true)
      try {
        await updateAutoProject(row.id, { folder_id: destinationFolderId })
        setMoveAutoProjectTarget(null)
        await refreshAll()
      } catch (err) {
        setMoveAutoProjectError(errorMessage(err, 'The AutoProject could not be moved.'))
      } finally {
        setMovingAutoProject(false)
        setItemPending(row.id, false)
      }
    },
    [moveAutoProjectTarget, refreshAll, setItemPending],
  )

  // --- Folder actions -------------------------------------------------------

  const openCreateFolder = useCallback(() => {
    setCreateFolderError(null)
    setCreateFolderOpen(true)
  }, [])

  const submitCreateFolder = useCallback(
    async (name: string) => {
      setCreatingFolder(true)
      setCreateFolderError(null)
      try {
        await createAutoProjectFolder({ name, parent_id: folderId })
        setCreateFolderOpen(false)
        await refreshFolders()
      } catch (err) {
        setCreateFolderError(errorMessage(err, 'The folder could not be created.'))
      } finally {
        setCreatingFolder(false)
      }
    },
    [folderId, refreshFolders],
  )

  const toggleFolderPin = useCallback(
    async (folder: AutoProjectFolder) => {
      setItemPending(folder.id, true)
      setActionError(null)
      try {
        await updateAutoProjectFolder(folder.id, { pinned: !folder.pinned })
        await refreshFolders()
      } catch (err) {
        setActionError(
          errorMessage(
            err,
            `"${folder.name}" could not be ${folder.pinned ? 'unpinned' : 'pinned'}.`,
          ),
        )
      } finally {
        setItemPending(folder.id, false)
      }
    },
    [refreshFolders, setItemPending],
  )

  const openRenameFolder = useCallback((folder: AutoProjectFolder) => {
    setOpenMenuFolderId(null)
    setRenameFolderError(null)
    setRenameFolderTarget(folder)
  }, [])

  const submitRenameFolder = useCallback(
    async (name: string) => {
      if (!renameFolderTarget) return
      setRenamingFolder(true)
      setRenameFolderError(null)
      try {
        await updateAutoProjectFolder(renameFolderTarget.id, { name })
        setRenameFolderTarget(null)
        await refreshFolders()
      } catch (err) {
        setRenameFolderError(errorMessage(err, 'The folder could not be renamed.'))
      } finally {
        setRenamingFolder(false)
      }
    },
    [renameFolderTarget, refreshFolders],
  )

  const openMoveFolder = useCallback((folder: AutoProjectFolder) => {
    setOpenMenuFolderId(null)
    setMoveFolderError(null)
    setMoveFolderTarget(folder)
  }, [])

  const submitMoveFolder = useCallback(
    async (destinationParentId: string | null) => {
      if (!moveFolderTarget) return
      setMovingFolder(true)
      setMoveFolderError(null)
      try {
        await updateAutoProjectFolder(moveFolderTarget.id, { parent_id: destinationParentId })
        setMoveFolderTarget(null)
        await refreshFolders()
      } catch (err) {
        setMoveFolderError(errorMessage(err, 'The folder could not be moved.'))
      } finally {
        setMovingFolder(false)
      }
    },
    [moveFolderTarget, refreshFolders],
  )

  const openDeleteFolder = useCallback((folder: AutoProjectFolder) => {
    setOpenMenuFolderId(null)
    setDeleteFolderError(null)
    setDeleteFolderTarget(folder)
  }, [])

  const confirmDeleteFolder = useCallback(async () => {
    if (!deleteFolderTarget) return
    const target = deleteFolderTarget
    setDeletingFolder(true)
    setDeleteFolderError(null)
    try {
      const result = await deleteAutoProjectFolder(target.id)
      setDeleteFolderTarget(null)
      await refreshAll()
      if (folderId === target.id) {
        navigate(
          result.parent_id ? autoprojectFolderPath(result.parent_id) : autoprojectsListPath(),
          { replace: true },
        )
      }
    } catch (err) {
      setDeleteFolderError(errorMessage(err, 'The folder could not be deleted.'))
    } finally {
      setDeletingFolder(false)
    }
  }, [deleteFolderTarget, folderId, navigate, refreshAll])

  // --- Missing folder state -------------------------------------------------

  if (folderId && !foldersLoading && !currentFolder) {
    if (foldersError) {
      return (
        <div className="autoprojects-list">
          <div className="autoprojects-list-content">
            <AutoProjectLoadError message={foldersError} onRetry={refreshFolders} />
          </div>
        </div>
      )
    }
    return (
      <div className="autoprojects-list">
        <div className="autoprojects-list-content">
          <AutoProjectViewState>
            <p className="autoproject-view-state-title">Folder not found</p>
            <p className="autoproject-view-state-text">
              This folder may have been deleted or the link is no longer valid.
            </p>
            <Link to={autoprojectsListPath()} className="autoprojects-list-switch">
              Back to AutoProjects
            </Link>
          </AutoProjectViewState>
        </div>
      </div>
    )
  }

  // --- Body rendering -------------------------------------------------------

  const initialLoading =
    (loading && autoprojects.length === 0) || (folderId !== null && foldersLoading && !currentFolder)

  let body
  if (initialLoading) {
    body = (
      <AutoProjectViewState>
        <p className="autoproject-view-state-text">Loading AutoProjects...</p>
      </AutoProjectViewState>
    )
  } else if (error && autoprojects.length === 0) {
    body = <AutoProjectLoadError message={error} onRetry={refreshAll} />
  } else if (archived) {
    body =
      visibleAutoProjects.length === 0 ? (
        <div className="autoprojects-list-empty">
          <p className="autoprojects-list-empty-title">No archived AutoProjects.</p>
        </div>
      ) : (
        <ul className="autoprojects-list-rows">
          {visibleAutoProjects.map((row) => (
            <AutoProjectsListRow
              key={row.id}
              row={row}
              folderLabel={row.folder_id ? formatFolderPathLabel(folders, row.folder_id) : ''}
              busy={Boolean(pending[row.id])}
              onArchive={() => void runRowAction(row, 'archive')}
              onUnarchive={() => void runRowAction(row, 'unarchive')}
              onMove={() => openMoveAutoProject(row)}
              onDelete={() => openDelete(row)}
            />
          ))}
        </ul>
      )
  } else if (subfolders.length === 0 && visibleAutoProjects.length === 0) {
    body = folderId ? (
      <div className="autoprojects-list-empty">
        <p className="autoprojects-list-empty-title">This folder is empty.</p>
        <p className="autoprojects-list-empty-hint">
          Create a subfolder or start a new AutoProject here, or move existing AutoProjects into
          this folder.
        </p>
        <div className="autoprojects-list-empty-actions">
          <button type="button" className="autoprojects-list-secondary" onClick={openCreateFolder}>
            <FolderPlus size={16} aria-hidden="true" />
            New folder
          </button>
          <Link to={newAutoProjectPath({ folderId })} className="autoprojects-list-new">
            <Plus size={16} aria-hidden="true" />
            New AutoProject
          </Link>
        </div>
      </div>
    ) : (
      <div className="autoprojects-list-empty">
        <p className="autoprojects-list-empty-title">No AutoProjects yet.</p>
        <p className="autoprojects-list-empty-hint">
          An AutoProject keeps a brief and a log of updates, so you can come back to the same piece
          of work again and again.
        </p>
        <Link to={newAutoProjectPath()} className="autoprojects-list-new">
          <Plus size={16} aria-hidden="true" />
          New AutoProject
        </Link>
      </div>
    )
  } else {
    body = (
      <>
        {subfolders.length > 0 && (
          <section className="autoprojects-folders-section" aria-label="Folders">
            <h2 className="autoprojects-section-heading">Folders</h2>
            <div className="autoprojects-folder-grid">
              {subfolders.map((folder) => (
                <FolderCard
                  key={folder.id}
                  folder={folder}
                  busy={Boolean(pending[folder.id])}
                  menuOpen={openMenuFolderId === folder.id}
                  onToggleMenu={() =>
                    setOpenMenuFolderId((prev) => (prev === folder.id ? null : folder.id))
                  }
                  onTogglePin={() => void toggleFolderPin(folder)}
                  onRename={() => openRenameFolder(folder)}
                  onMove={() => openMoveFolder(folder)}
                  onDelete={() => openDeleteFolder(folder)}
                />
              ))}
            </div>
          </section>
        )}

        <section className="autoprojects-items-section" aria-label="AutoProjects">
          {subfolders.length > 0 && (
            <h2 className="autoprojects-section-heading">AutoProjects</h2>
          )}
          {visibleAutoProjects.length > 0 ? (
            <ul className="autoprojects-list-rows">
              {visibleAutoProjects.map((row) => (
                <AutoProjectsListRow
                  key={row.id}
                  row={row}
                  folderLabel=""
                  busy={Boolean(pending[row.id])}
                  onArchive={() => void runRowAction(row, 'archive')}
                  onUnarchive={() => void runRowAction(row, 'unarchive')}
                  onMove={() => openMoveAutoProject(row)}
                  onDelete={() => openDelete(row)}
                />
              ))}
            </ul>
          ) : (
            <p className="autoprojects-list-folder-empty-items">
              {folderId
                ? 'No AutoProjects directly in this folder.'
                : 'No unfiled AutoProjects at the top level.'}
            </p>
          )}
        </section>
      </>
    )
  }

  const deleteFolderParentName = deleteFolderTarget?.parent_id
    ? (foldersById.get(deleteFolderTarget.parent_id)?.name ?? 'its parent folder')
    : 'AutoProjects root'
  const deleteFolderHasContents =
    deleteFolderTarget !== null &&
    (deleteFolderTarget.subfolder_count > 0 || deleteFolderTarget.autoproject_count > 0)

  const ancestorCrumbs = breadcrumbs.slice(0, -1)

  return (
    <div className="autoprojects-list">
      <header className="autoprojects-list-header">
        <div className="autoprojects-list-header-main">
          {currentFolder && (
            <nav className="autoprojects-breadcrumbs" aria-label="Folder breadcrumb">
              <Link to={autoprojectsListPath()} className="autoprojects-breadcrumb-link">
                AutoProjects
              </Link>
              {ancestorCrumbs.map((crumb) => (
                <Fragment key={crumb.id}>
                  <ChevronRight
                    size={14}
                    className="autoprojects-breadcrumb-sep"
                    aria-hidden="true"
                  />
                  <Link
                    to={autoprojectFolderPath(crumb.id)}
                    className="autoprojects-breadcrumb-link"
                  >
                    {crumb.name}
                  </Link>
                </Fragment>
              ))}
            </nav>
          )}
          <div className="autoprojects-list-title-row">
            <h1 className="autoprojects-list-title">
              {currentFolder ? (
                <Folder size={20} className="autoprojects-list-title-icon" aria-hidden="true" />
              ) : (
                <ListChecks size={20} className="autoprojects-list-title-icon" aria-hidden="true" />
              )}
              <span className="autoprojects-list-title-text">
                {currentFolder
                  ? currentFolder.name
                  : archived
                    ? 'Archived AutoProjects'
                    : 'AutoProjects'}
              </span>
            </h1>
            {currentFolder && (
              <div className="autoprojects-folder-header-tools">
                <button
                  type="button"
                  className={`autoprojects-folder-tool-button${currentFolder.pinned ? ' pinned' : ''}`}
                  onClick={() => void toggleFolderPin(currentFolder)}
                  disabled={Boolean(pending[currentFolder.id])}
                  title={
                    currentFolder.pinned ? 'Unpin from left navigation' : 'Pin to left navigation'
                  }
                  aria-pressed={currentFolder.pinned}
                >
                  {currentFolder.pinned ? (
                    <PinOff size={14} aria-hidden="true" />
                  ) : (
                    <Pin size={14} aria-hidden="true" />
                  )}
                  <span>{currentFolder.pinned ? 'Pinned' : 'Pin'}</span>
                </button>
                <button
                  type="button"
                  className="autoprojects-folder-tool-button icon-only"
                  onClick={() => openRenameFolder(currentFolder)}
                  title="Rename folder"
                  aria-label={`Rename ${currentFolder.name}`}
                >
                  <Pencil size={14} aria-hidden="true" />
                </button>
                <button
                  type="button"
                  className="autoprojects-folder-tool-button icon-only"
                  onClick={() => openMoveFolder(currentFolder)}
                  title="Move folder"
                  aria-label={`Move ${currentFolder.name}`}
                >
                  <FolderInput size={14} aria-hidden="true" />
                </button>
                <button
                  type="button"
                  className="autoprojects-folder-tool-button icon-only danger"
                  onClick={() => openDeleteFolder(currentFolder)}
                  title="Delete folder"
                  aria-label={`Delete ${currentFolder.name}`}
                >
                  <Trash2 size={14} aria-hidden="true" />
                </button>
              </div>
            )}
          </div>
        </div>
        <div className="autoprojects-list-actions">
          {!currentFolder && (
            <Link
              to={autoprojectsListPath({ archived: !archived })}
              className="autoprojects-list-switch"
            >
              {archived ? 'Active AutoProjects' : 'Archived AutoProjects'}
            </Link>
          )}
          {!archived && (
            <>
              <button
                type="button"
                className="autoprojects-list-secondary"
                onClick={openCreateFolder}
              >
                <FolderPlus size={16} aria-hidden="true" />
                New folder
              </button>
              <Link to={newAutoProjectPath({ folderId })} className="autoprojects-list-new">
                <Plus size={16} aria-hidden="true" />
                New AutoProject
              </Link>
            </>
          )}
        </div>
      </header>

      <div className="autoprojects-list-content">
        {actionError && (
          <div className="autoprojects-list-error">
            <AutoProjectNotice message={actionError} onDismiss={() => setActionError(null)} />
          </div>
        )}
        {body}
      </div>

      {/* Delete AutoProject confirmation */}
      <DocConfirmDialog
        isOpen={deleteTarget !== null}
        title="Delete AutoProject?"
        confirmLabel="Delete"
        busyLabel="Deleting..."
        tone="danger"
        busy={deleting}
        error={deleteError}
        onConfirm={() => void confirmDelete()}
        onClose={() => setDeleteTarget(null)}
      >
        <p>
          <strong>{deleteTarget?.title}</strong> is deleted for good, with all its updates and the
          work behind them, its brief and its files.
        </p>
        <p>This cannot be undone.</p>
      </DocConfirmDialog>

      {/* Move AutoProject to folder */}
      <FolderPickerDialog
        isOpen={moveAutoProjectTarget !== null}
        title={`Move "${moveAutoProjectTarget?.title ?? ''}"`}
        folders={folders}
        currentFolderId={moveAutoProjectTarget?.folder_id ?? null}
        busy={movingAutoProject}
        error={moveAutoProjectError}
        onSelect={(destId) => void confirmMoveAutoProject(destId)}
        onClose={() => setMoveAutoProjectTarget(null)}
      />

      {/* Create folder */}
      <FolderNameDialog
        isOpen={createFolderOpen}
        title="New folder"
        confirmLabel="Create folder"
        busyLabel="Creating..."
        contextLabel={
          currentFolder ? `Inside: ${currentFolder.name}` : 'Inside: AutoProjects (Root)'
        }
        busy={creatingFolder}
        error={createFolderError}
        onSubmit={(name) => void submitCreateFolder(name)}
        onClose={() => setCreateFolderOpen(false)}
      />

      {/* Rename folder */}
      <FolderNameDialog
        isOpen={renameFolderTarget !== null}
        title="Rename folder"
        confirmLabel="Save"
        busyLabel="Saving..."
        initialName={renameFolderTarget?.name ?? ''}
        busy={renamingFolder}
        error={renameFolderError}
        onSubmit={(name) => void submitRenameFolder(name)}
        onClose={() => setRenameFolderTarget(null)}
      />

      {/* Move folder */}
      <FolderPickerDialog
        isOpen={moveFolderTarget !== null}
        title={`Move "${moveFolderTarget?.name ?? ''}"`}
        folders={folders}
        currentFolderId={moveFolderTarget?.parent_id ?? null}
        disabledFolderIds={moveFolderDisabledIds}
        busy={movingFolder}
        error={moveFolderError}
        onSelect={(destId) => void submitMoveFolder(destId)}
        onClose={() => setMoveFolderTarget(null)}
      />

      {/* Delete folder confirmation */}
      <DocConfirmDialog
        isOpen={deleteFolderTarget !== null}
        title="Delete folder?"
        confirmLabel="Delete folder"
        busyLabel="Deleting..."
        tone="danger"
        busy={deletingFolder}
        error={deleteFolderError}
        onConfirm={() => void confirmDeleteFolder()}
        onClose={() => setDeleteFolderTarget(null)}
      >
        <p>
          <strong>{deleteFolderTarget?.name}</strong> will be deleted.
        </p>
        {deleteFolderHasContents && (
          <p>
            Its subfolders and AutoProjects will be moved to{' '}
            <strong>{deleteFolderParentName}</strong>. No AutoProjects will be deleted.
          </p>
        )}
      </DocConfirmDialog>
    </div>
  )
}

function FolderCard({
  folder,
  busy,
  menuOpen,
  onToggleMenu,
  onTogglePin,
  onRename,
  onMove,
  onDelete,
}: {
  folder: AutoProjectFolder
  busy: boolean
  menuOpen: boolean
  onToggleMenu: () => void
  onTogglePin: () => void
  onRename: () => void
  onMove: () => void
  onDelete: () => void
}) {
  return (
    <div className={`autoprojects-folder-card${folder.pinned ? ' pinned' : ''}`}>
      <Link
        to={autoprojectFolderPath(folder.id)}
        className="autoprojects-folder-card-link"
        title={folder.name}
      >
        <span className="autoprojects-folder-card-icon-wrap" aria-hidden="true">
          <Folder size={18} className="autoprojects-folder-card-icon" />
        </span>
        <span className="autoprojects-folder-card-body">
          <span className="autoprojects-folder-card-name">{folder.name}</span>
          <span className="autoprojects-folder-card-meta">{formatFolderCounts(folder)}</span>
        </span>
      </Link>
      <div className="autoprojects-folder-card-actions">
        <button
          type="button"
          className={`autoprojects-folder-card-btn${folder.pinned ? ' pinned' : ''}`}
          onClick={onTogglePin}
          disabled={busy}
          title={folder.pinned ? 'Unpin from left navigation' : 'Pin to left navigation'}
          aria-label={`${folder.pinned ? 'Unpin' : 'Pin'} ${folder.name}`}
          aria-pressed={folder.pinned}
        >
          <Pin size={14} aria-hidden="true" />
        </button>
        <div className="autoprojects-folder-card-menu-wrap">
          <button
            type="button"
            className="autoprojects-folder-card-btn"
            onClick={(e) => {
              e.stopPropagation()
              onToggleMenu()
            }}
            disabled={busy}
            title="Folder actions"
            aria-label={`Actions for ${folder.name}`}
            aria-haspopup="menu"
            aria-expanded={menuOpen}
          >
            <MoreHorizontal size={15} aria-hidden="true" />
          </button>
          {menuOpen && (
            <div
              className="autoprojects-folder-card-menu"
              role="menu"
              aria-label={`Actions for ${folder.name}`}
              onClick={(e) => e.stopPropagation()}
            >
              <button
                type="button"
                role="menuitem"
                className="autoprojects-folder-card-menu-item"
                onClick={onTogglePin}
              >
                {folder.pinned ? (
                  <PinOff size={14} aria-hidden="true" />
                ) : (
                  <Pin size={14} aria-hidden="true" />
                )}
                <span>{folder.pinned ? 'Unpin from sidebar' : 'Pin to sidebar'}</span>
              </button>
              <button
                type="button"
                role="menuitem"
                className="autoprojects-folder-card-menu-item"
                onClick={onRename}
              >
                <Pencil size={14} aria-hidden="true" />
                <span>Rename</span>
              </button>
              <button
                type="button"
                role="menuitem"
                className="autoprojects-folder-card-menu-item"
                onClick={onMove}
              >
                <FolderInput size={14} aria-hidden="true" />
                <span>Move</span>
              </button>
              <div className="autoprojects-folder-card-menu-sep" role="separator" />
              <button
                type="button"
                role="menuitem"
                className="autoprojects-folder-card-menu-item danger"
                onClick={onDelete}
              >
                <Trash2 size={14} aria-hidden="true" />
                <span>Delete</span>
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

function AutoProjectsListRow({
  row,
  folderLabel,
  busy,
  onArchive,
  onUnarchive,
  onMove,
  onDelete,
}: {
  row: AutoProjectListRow
  folderLabel: string
  busy: boolean
  onArchive: () => void
  onUnarchive: () => void
  onMove: () => void
  onDelete: () => void
}) {
  const unread = useAutoProjectUnread(row)
  const active = row.active_run
  const activity = row.last_activity_at
  const activityDate = activity ? parseUTCTimestamp(activity) : null
  const activityTitle =
    activityDate && !Number.isNaN(activityDate.getTime())
      ? `Last activity ${activityDate.toLocaleString()}`
      : undefined

  return (
    <li className={`autoprojects-list-item${row.archived ? ' archived' : ''}`}>
      <Link to={autoprojectPath(row.id)} className="autoprojects-list-row">
        <span className={`autoprojects-list-row-title${unread ? ' unread' : ''}`}>
          {row.title}
        </span>
        {row.public && (
          <GlobeIcon className="autoprojects-list-row-public" title={PUBLIC_AUTOPROJECT_TITLE} />
        )}
        {folderLabel && (
          <span className="autoprojects-list-row-folder" title={folderLabel}>
            <Folder size={12} aria-hidden="true" />
            <span>{folderLabel}</span>
          </span>
        )}
        {active && active.status === 'waiting' && (
          <span className="autoprojects-list-row-state waiting">Needs you</span>
        )}
        {active && active.status === 'running' && (
          <span className="autoprojects-list-row-state" title="An update is in progress">
            <LoaderCircle size={13} className="autoprojects-list-row-spinner" aria-hidden="true" />
            <span>Working</span>
          </span>
        )}
        {activity && (
          <span className="autoprojects-list-row-time" title={activityTitle}>
            {formatRelativeTimestamp(activity)}
          </span>
        )}
        <span className="autoprojects-list-row-dot-slot">
          {unread && <span className="autoprojects-list-row-unread" role="img" aria-label="Unread" />}
        </span>
      </Link>
      <div className="autoprojects-list-row-actions">
        {row.archived ? (
          <>
            <button
              type="button"
              className="autoprojects-list-row-button"
              onClick={onUnarchive}
              disabled={busy}
              title="Move this AutoProject back to the active list"
              aria-label={`Unarchive ${row.title}`}
            >
              <ArchiveRestore size={14} aria-hidden="true" />
              <span className="autoprojects-list-row-button-label">Unarchive</span>
            </button>
            <button
              type="button"
              className="autoprojects-list-row-button danger"
              onClick={onDelete}
              disabled={busy}
              title="Delete this AutoProject, its updates and its files"
              aria-label={`Delete ${row.title}`}
            >
              <Trash2 size={14} aria-hidden="true" />
              <span className="autoprojects-list-row-button-label">Delete</span>
            </button>
          </>
        ) : (
          <>
            <button
              type="button"
              className="autoprojects-list-row-button icon-only"
              onClick={onMove}
              disabled={busy}
              title="Move to folder"
              aria-label={`Move ${row.title} to folder`}
            >
              <FolderInput size={15} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="autoprojects-list-row-button icon-only"
              onClick={onArchive}
              disabled={busy || active !== null}
              title={
                active
                  ? 'Stop or finish the update in progress to archive this AutoProject'
                  : 'Archive'
              }
              aria-label={`Archive ${row.title}`}
            >
              <Archive size={15} aria-hidden="true" />
            </button>
          </>
        )}
      </div>
    </li>
  )
}
