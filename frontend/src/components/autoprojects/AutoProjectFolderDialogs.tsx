import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { Folder, Home } from 'lucide-react'
import { AUTOPROJECT_FOLDER_NAME_MAX_CHARS } from '../../api/autoprojectsApi'
import type { AutoProjectFolder } from '../../api/types'
import { flattenFolderTree, formatFolderPathLabel } from '../../utils/autoprojectFolders'
import { DocConfirmDialog } from '../docs/DocConfirmDialog'
import './AutoProjectFolderDialogs.css'

export interface FolderNameDialogProps {
  isOpen: boolean
  title: string
  confirmLabel: string
  busyLabel: string
  initialName?: string
  /** Optional location context line (e.g. "Inside: Engineering"). */
  contextLabel?: string | null
  busy: boolean
  error: string | null
  onSubmit: (name: string) => void
  onClose: () => void
}

/** Create or rename a folder. Enter submits; Escape cancels (via DocConfirmDialog). */
export function FolderNameDialog({
  isOpen,
  title,
  confirmLabel,
  busyLabel,
  initialName = '',
  contextLabel = null,
  busy,
  error,
  onSubmit,
  onClose,
}: FolderNameDialogProps) {
  const inputId = useId()
  const [name, setName] = useState(initialName)
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!isOpen) return
    setName(initialName)
    // Autofocus + select text after mount so the user can type immediately.
    const frame = window.requestAnimationFrame(() => {
      inputRef.current?.focus()
      inputRef.current?.select()
    })
    return () => window.cancelAnimationFrame(frame)
  }, [isOpen, initialName])

  const trimmed = name.trim()
  const canSubmit = trimmed.length > 0 && trimmed.length <= AUTOPROJECT_FOLDER_NAME_MAX_CHARS

  const handleConfirm = () => {
    if (!canSubmit || busy) return
    onSubmit(trimmed)
  }

  return (
    <DocConfirmDialog
      isOpen={isOpen}
      title={title}
      confirmLabel={confirmLabel}
      busyLabel={busyLabel}
      busy={busy}
      error={error}
      confirmDisabled={!canSubmit}
      onConfirm={handleConfirm}
      onClose={onClose}
    >
      {contextLabel && <p className="ap-folder-name-context">{contextLabel}</p>}
      <div className="ap-folder-name-field">
        <label htmlFor={inputId} className="ap-folder-name-label">
          Folder name
        </label>
        <input
          ref={inputRef}
          id={inputId}
          type="text"
          className="ap-folder-name-input"
          value={name}
          maxLength={AUTOPROJECT_FOLDER_NAME_MAX_CHARS}
          placeholder="e.g. Q4 Planning"
          disabled={busy}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault()
              handleConfirm()
            }
          }}
        />
        <span
          className={`ap-folder-name-count${name.length >= AUTOPROJECT_FOLDER_NAME_MAX_CHARS ? ' at-cap' : ''}`}
        >
          {name.length} / {AUTOPROJECT_FOLDER_NAME_MAX_CHARS}
        </span>
      </div>
    </DocConfirmDialog>
  )
}

export interface FolderPickerDialogProps {
  isOpen: boolean
  title: string
  confirmLabel?: string
  busyLabel?: string
  folders: AutoProjectFolder[]
  /** The item's current folder id (null = root). */
  currentFolderId: string | null
  /** Folder ids that cannot be selected (e.g. the moving folder + its descendants). */
  disabledFolderIds?: Set<string>
  /** When true, selecting `currentFolderId` disables the confirm button (for move actions). */
  requireChange?: boolean
  busy: boolean
  error: string | null
  onSelect: (folderId: string | null) => void
  onClose: () => void
}

const MAX_VISUAL_DEPTH = 6

/**
 * Hierarchical folder picker for moving an AutoProject or folder, or choosing a
 * folder on the New AutoProject page. Renders arbitrary depth with visual
 * indentation capped at MAX_VISUAL_DEPTH and full path tooltips.
 */
export function FolderPickerDialog({
  isOpen,
  title,
  confirmLabel = 'Move here',
  busyLabel = 'Moving...',
  folders,
  currentFolderId,
  disabledFolderIds,
  requireChange = true,
  busy,
  error,
  onSelect,
  onClose,
}: FolderPickerDialogProps) {
  const [selectedId, setSelectedId] = useState<string | null>(currentFolderId)

  useEffect(() => {
    if (!isOpen) return
    setSelectedId(currentFolderId)
  }, [isOpen, currentFolderId])

  const tree = useMemo(() => flattenFolderTree(folders), [folders])
  const confirmDisabled =
    (requireChange && selectedId === currentFolderId) ||
    (selectedId !== null && Boolean(disabledFolderIds?.has(selectedId)))

  return (
    <DocConfirmDialog
      isOpen={isOpen}
      title={title}
      confirmLabel={confirmLabel}
      busyLabel={busyLabel}
      busy={busy}
      error={error}
      confirmDisabled={confirmDisabled}
      onConfirm={() => onSelect(selectedId)}
      onClose={onClose}
    >
      <div className="ap-folder-picker-list" role="listbox" aria-label="Choose a folder">
        <button
          type="button"
          role="option"
          aria-selected={selectedId === null}
          className={`ap-folder-picker-row${selectedId === null ? ' selected' : ''}`}
          onClick={() => setSelectedId(null)}
          disabled={busy}
        >
          <Home size={15} className="ap-folder-picker-icon" aria-hidden="true" />
          <span className="ap-folder-picker-name">AutoProjects (Root)</span>
          {currentFolderId === null && <span className="ap-folder-picker-tag">Current</span>}
        </button>

        {tree.map(({ folder, depth }) => {
          const isDisabled = Boolean(disabledFolderIds?.has(folder.id))
          const isSelected = selectedId === folder.id
          const indentPx = 10 + Math.min(depth + 1, MAX_VISUAL_DEPTH) * 16
          const fullPath = formatFolderPathLabel(folders, folder.id) || folder.name
          return (
            <button
              key={folder.id}
              type="button"
              role="option"
              aria-selected={isSelected}
              className={`ap-folder-picker-row${isSelected ? ' selected' : ''}`}
              style={{ paddingLeft: `${indentPx}px` }}
              onClick={() => setSelectedId(folder.id)}
              disabled={busy || isDisabled}
              title={fullPath}
            >
              <Folder size={15} className="ap-folder-picker-icon" aria-hidden="true" />
              <span className="ap-folder-picker-name">{folder.name}</span>
              {currentFolderId === folder.id && (
                <span className="ap-folder-picker-tag">Current</span>
              )}
            </button>
          )
        })}
      </div>
      {tree.length === 0 && (
        <p className="ap-folder-picker-empty">
          No folders yet. Create a folder from the AutoProjects page to organize your work.
        </p>
      )}
    </DocConfirmDialog>
  )
}
