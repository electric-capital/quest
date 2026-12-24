/**
 * DocHeader -- the title unit at the top of the doc viewer (/docs/<id>).
 *
 * Same interaction model as ConversationHeader: the title plus a chevron
 * open a small dropdown, single-key hints act while it is open, and Rename
 * swaps the title for an inline input. Items follow the viewer's access
 * flags: Rename (can_rename), History (can_edit, view mode only: earlier
 * versions may hold text the owner removed before sharing), the "Require
 * approval for agent writes" checkbox (can_require_approval, owner only:
 * flips the doc's `require_approval` switch through the rename endpoint, so
 * every change a conversation proposes goes through a write_doc approval
 * card even on an unshared doc; the menu stays open so the new state is
 * visible), the two downloads and Save to Google Drive (always), Delete
 * (can_delete, behind a confirm). There is no mode switch: user docs are
 * always private and a
 * project or AutoProject doc takes that parent's mode
 * (`access.can_switch_mode` is always false).
 *
 * Beside the title sit the mode badge (a public doc only, see utils/docMode),
 * a folder chip for a project doc (a link to that project's docs when the
 * project is the viewer's own, plain text for a doc shared from someone
 * else's project), an "AutoProject" chip for an AutoProject doc (a link to
 * the AutoProject page for its owner), a share chip: for the owner of a shared doc, "Shared
 * with N people" / "Shared with everyone" opening the Share dialog; for a
 * recipient, who shared it and whether they can edit; and, while the
 * switch is on, an "Approval required" chip for every viewer. On the right, the
 * action buttons: Edit (can_edit, view mode only), Share (can_share) and
 * the Show source / Show rendered toggle (view mode only). Edit and Share
 * sit there rather than in the dropdown because they are the two actions
 * a reader reaches for most.
 *
 * Writes report the returned row through `onRowApplied` (useDoc.applyRow)
 * rather than waiting for the realtime re-fetch. The body editor, History
 * and the Share dialog are separate components the viewer swaps in.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  ChevronDown,
  Code,
  Eye,
  FileArchive,
  FileDown,
  FilePen,
  FileUp,
  Folder,
  History,
  Pencil,
  ShieldCheck,
  Square,
  SquareCheck,
  Trash2,
  Users,
} from 'lucide-react';
import {
  deleteDoc,
  docDownloadUrl,
  isStaleUpdateError,
  saveDocToDrive,
  staleUpdateCurrent,
  updateDoc,
} from '../../api/docsApi';
import { ApiClientError } from '../../api/request';
import type { Doc, DocDetail } from '../../api/types';
import { useProjects } from '../../contexts/ProjectsContext';
import { shouldShowDocModeBadge } from '../../utils/docMode';
import { ownerShareSummary, recipientShareSummary, shareChipTitle } from '../../utils/docSharing';
import { autoprojectPath } from '../../utils/autoprojectsRoute';
import { docsListPath } from '../../utils/docsRoute';
import { DocConfirmDialog } from './DocConfirmDialog';
import { DocModeBadge } from './DocModeBadge';
import { SaveToDriveDialog } from '../SaveToDriveDialog';
import './DocHeader.css';

/** Server cap on a doc title (chat/docs/constants.py DOC_TITLE_MAX_LEN). */
const TITLE_MAX_LENGTH = 200;
const NOTICE_MS = 5000;
const STALE_RENAME_NOTICE = 'This doc changed elsewhere; the title was reloaded.';
const REQUIRE_APPROVAL_ON_NOTICE = 'Agents now need your approval before changing this doc.';
const REQUIRE_APPROVAL_OFF_NOTICE = 'Agents can change this doc without approval again.';
/** The chip and the checkbox's tooltip, for every viewer. */
export const REQUIRE_APPROVAL_CHIP_TITLE =
  "Conversations need the owner's approval before changing this doc.";
/** Rename rejections the user fixes by editing the typed title. */
const KEEP_EDITING_ERRORS = new Set(['duplicate_title', 'invalid_title']);

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

/** What the viewer body shows: the doc, the editor, or History. */
export type DocViewerMode = 'view' | 'edit' | 'history';

export interface DocHeaderProps {
  doc: DocDetail;
  /** Defaults to 'view'. Edit and History hide the Show source toggle. */
  mode?: DocViewerMode;
  showSource: boolean;
  onToggleSource: () => void;
  /** A row returned by the rename endpoint (or a stale_update's `current`). */
  onRowApplied: (row: Doc) => void;
  onDeleted: () => void;
  /** Open the body editor (offered when `access.can_edit`). */
  onEdit?: () => void;
  /** Open History. */
  onShowHistory?: () => void;
  /** Open the Share dialog (offered when `access.can_share`). */
  onShare?: () => void;
}

export function DocHeader({
  doc,
  mode = 'view',
  showSource,
  onToggleSource,
  onRowApplied,
  onDeleted,
  onEdit,
  onShowHistory,
  onShare,
}: DocHeaderProps) {
  const { projects } = useProjects();
  const showModeBadge = shouldShowDocModeBadge(doc.mode);
  const { can_rename: canRename, can_delete: canDelete } = doc.access;
  const canEdit = Boolean(onEdit) && doc.access.can_edit && mode === 'view';
  // History is for people who can edit (owner, write share): earlier
  // versions may hold text the owner removed before sharing.
  const canShowHistory = Boolean(onShowHistory) && doc.access.can_edit && mode === 'view';
  const canShare = Boolean(onShare) && doc.access.can_share;
  const canRequireApproval = doc.access.can_require_approval;
  const hasPrimaryItems = canRename || canShowHistory || canRequireApproval;
  const showSourceToggle = mode === 'view';
  const shareSummary = ownerShareSummary(doc) ?? recipientShareSummary(doc);

  const [menuOpen, setMenuOpen] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [renameValue, setRenameValue] = useState('');
  const [renameSaving, setRenameSaving] = useState(false);
  const renameInputRef = useRef<HTMLInputElement>(null);
  // Guards the blur-after-Enter double submit and the blur while saving.
  const renameSubmittedRef = useRef(false);
  // The last title the server refused while the input stayed open: blurring
  // away from it gives up instead of resubmitting the same value.
  const rejectedTitleRef = useRef<string | null>(null);

  // Transient notice under the header; `seq` restarts the timer when the
  // same text is shown again.
  const [notice, setNotice] = useState<{ text: string; seq: number } | null>(null);
  const noticeSeqRef = useRef(0);
  const showNotice = useCallback((text: string) => {
    noticeSeqRef.current += 1;
    setNotice({ text, seq: noticeSeqRef.current });
  }, []);

  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [saveToDriveOpen, setSaveToDriveOpen] = useState(false);
  const [approvalSaving, setApprovalSaving] = useState(false);

  // A doc shared from someone else's project: that project is not in the
  // viewer's list, so the chip is plain text (its docs list would 404).
  const project = doc.project_id ? projects.find((p) => p.id === doc.project_id) : undefined;
  const projectName = doc.project_id ? project?.name || 'Project' : null;

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), NOTICE_MS);
    return () => window.clearTimeout(timer);
  }, [notice]);

  // Close the menu on any outside click (the toggle stops propagation).
  useEffect(() => {
    if (!menuOpen) return;
    const close = () => setMenuOpen(false);
    document.addEventListener('click', close);
    return () => document.removeEventListener('click', close);
  }, [menuOpen]);

  const toggleMenu = useCallback(() => {
    setNotice(null);
    setMenuOpen((open) => !open);
  }, []);

  const startRename = useCallback(() => {
    if (!canRename) return;
    setMenuOpen(false);
    setNotice(null);
    renameSubmittedRef.current = false;
    rejectedTitleRef.current = null;
    setRenameValue(doc.title);
    setRenaming(true);
  }, [canRename, doc.title]);

  useEffect(() => {
    if (renaming) {
      renameInputRef.current?.focus();
      renameInputRef.current?.select();
    }
  }, [renaming]);

  const cancelRename = useCallback(() => {
    renameSubmittedRef.current = true;
    rejectedTitleRef.current = null;
    setRenaming(false);
    setRenameValue('');
  }, []);

  const submitRename = useCallback(
    async (trigger: 'enter' | 'blur') => {
      if (renameSubmittedRef.current) return;
      const title = renameValue.trim();
      if (!title || title === doc.title) {
        cancelRename();
        return;
      }
      if (trigger === 'blur' && title === rejectedTitleRef.current) {
        cancelRename();
        return;
      }
      renameSubmittedRef.current = true;
      setNotice(null);
      setRenameSaving(true);
      try {
        const row = await updateDoc(doc.id, { title, expected_updated_at: doc.updated_at });
        onRowApplied(row);
        setRenaming(false);
        setRenameValue('');
      } catch (err) {
        if (isStaleUpdateError(err)) {
          // Someone (a conversation, another tab) wrote the doc since it was
          // loaded: show the current row instead of overwriting blindly.
          const current = staleUpdateCurrent(err);
          if (current) onRowApplied(current);
          showNotice(STALE_RENAME_NOTICE);
          setRenaming(false);
          setRenameValue('');
        } else if (err instanceof ApiClientError && KEEP_EDITING_ERRORS.has(err.errorCode ?? '')) {
          showNotice(errorMessage(err, 'That title cannot be used.'));
          rejectedTitleRef.current = title;
          renameSubmittedRef.current = false;
          if (trigger === 'enter') renameInputRef.current?.focus();
        } else {
          showNotice(errorMessage(err, 'Failed to rename the doc.'));
          setRenaming(false);
          setRenameValue('');
        }
      } finally {
        setRenameSaving(false);
      }
    },
    [cancelRename, doc.id, doc.title, doc.updated_at, onRowApplied, renameValue, showNotice],
  );

  // The checkbox sends the wanted value without the concurrency token: a
  // body edit landing meanwhile is no reason to refuse a settings flip, and
  // the same value twice is a no-op server-side.
  const toggleRequireApproval = useCallback(async () => {
    if (!canRequireApproval || approvalSaving) return;
    const next = !doc.require_approval;
    setNotice(null);
    setApprovalSaving(true);
    try {
      const row = await updateDoc(doc.id, { require_approval: next });
      onRowApplied(row);
      showNotice(row.require_approval ? REQUIRE_APPROVAL_ON_NOTICE : REQUIRE_APPROVAL_OFF_NOTICE);
    } catch (err) {
      showNotice(errorMessage(err, 'Failed to change the approval setting.'));
    } finally {
      setApprovalSaving(false);
    }
  }, [approvalSaving, canRequireApproval, doc.id, doc.require_approval, onRowApplied, showNotice]);

  const openSaveToDrive = useCallback(() => {
    setMenuOpen(false);
    setNotice(null);
    setSaveToDriveOpen(true);
  }, []);

  const handleSaveToDrive = useCallback(
    (title: string) => saveDocToDrive(doc.id, title),
    [doc.id],
  );

  const openDelete = useCallback(() => {
    if (!canDelete) return;
    setMenuOpen(false);
    setNotice(null);
    setDeleteError(null);
    setDeleteOpen(true);
  }, [canDelete]);

  const confirmDelete = useCallback(async () => {
    setDeleting(true);
    setDeleteError(null);
    try {
      await deleteDoc(doc.id);
      setDeleting(false);
      setDeleteOpen(false);
      onDeleted();
    } catch (err) {
      setDeleting(false);
      setDeleteError(errorMessage(err, 'Failed to delete the doc.'));
    }
  }, [doc.id, onDeleted]);

  // Actions handed to the viewer: close the menu first (the share chip and
  // the header buttons may be clicked while it is open).
  const runEdit = useCallback(() => {
    setMenuOpen(false);
    onEdit?.();
  }, [onEdit]);
  const runHistory = useCallback(() => {
    setMenuOpen(false);
    onShowHistory?.();
  }, [onShowHistory]);
  const runShare = useCallback(() => {
    setMenuOpen(false);
    onShare?.();
  }, [onShare]);

  // Single-key shortcuts while the menu is open (mirror the hint letters).
  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const key = e.key.toLowerCase();
      if (key === 'r' && canRename) { e.preventDefault(); startRename(); }
      else if (key === 'h' && canShowHistory) { e.preventDefault(); runHistory(); }
      else if (key === 'a' && canRequireApproval) { e.preventDefault(); void toggleRequireApproval(); }
      else if (key === 'd' && canDelete) { e.preventDefault(); openDelete(); }
      else if (key === 'escape') { setMenuOpen(false); }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [
    menuOpen, canRename, canShowHistory, canRequireApproval, canDelete,
    startRename, runHistory, toggleRequireApproval, openDelete,
  ]);

  const closeMenu = () => setMenuOpen(false);

  return (
    <div className="doc-header">
      <div className="doc-header-bar">
        <div className="doc-header-left">
          <div className="doc-header-unit">
            {renaming ? (
              <input
                ref={renameInputRef}
                className="doc-header-rename-input"
                value={renameValue}
                placeholder="Doc title"
                maxLength={TITLE_MAX_LENGTH}
                readOnly={renameSaving}
                aria-busy={renameSaving}
                onChange={(e) => setRenameValue(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') { e.preventDefault(); void submitRename('enter'); }
                  else if (e.key === 'Escape') { e.preventDefault(); cancelRename(); }
                }}
                onBlur={() => void submitRename('blur')}
                aria-label="Rename doc"
              />
            ) : (
              <button
                type="button"
                className={`doc-header-title-button${menuOpen ? ' open' : ''}`}
                onClick={(e) => {
                  e.stopPropagation();
                  toggleMenu();
                }}
                aria-haspopup="menu"
                aria-expanded={menuOpen}
                title={doc.title}
              >
                <span className="doc-header-title">{doc.title}</span>
                <span className="doc-header-chevron" aria-hidden="true">
                  <ChevronDown size={16} />
                </span>
              </button>
            )}

            {menuOpen && (
              <div className="doc-header-menu" role="menu" onClick={(e) => e.stopPropagation()}>
                {canRename && (
                  <button type="button" className="doc-header-menu-item" role="menuitem" onClick={startRename}>
                    <Pencil size={16} className="doc-header-menu-icon" />
                    <span>Rename</span>
                    <span className="doc-header-menu-key">R</span>
                  </button>
                )}
                {canShowHistory && (
                  <button type="button" className="doc-header-menu-item" role="menuitem" onClick={runHistory}>
                    <History size={16} className="doc-header-menu-icon" />
                    <span>History</span>
                    <span className="doc-header-menu-key">H</span>
                  </button>
                )}
                {canRequireApproval && (
                  <button
                    type="button"
                    className="doc-header-menu-item doc-header-menu-item--checkbox"
                    role="menuitemcheckbox"
                    aria-checked={doc.require_approval}
                    aria-busy={approvalSaving}
                    disabled={approvalSaving}
                    onClick={() => void toggleRequireApproval()}
                    title={REQUIRE_APPROVAL_CHIP_TITLE}
                  >
                    {doc.require_approval
                      ? <SquareCheck size={16} className="doc-header-menu-icon" aria-hidden="true" />
                      : <Square size={16} className="doc-header-menu-icon" aria-hidden="true" />}
                    <span>Require approval for agent writes</span>
                    <span className="doc-header-menu-key">A</span>
                  </button>
                )}
                {hasPrimaryItems && <div className="doc-header-menu-separator" role="separator" />}
                <a
                  className="doc-header-menu-item"
                  role="menuitem"
                  href={docDownloadUrl(doc.id, 'md')}
                  download
                  onClick={closeMenu}
                >
                  <FileDown size={16} className="doc-header-menu-icon" />
                  <span>Download Markdown</span>
                </a>
                <a
                  className="doc-header-menu-item"
                  role="menuitem"
                  href={docDownloadUrl(doc.id, 'zip')}
                  download
                  onClick={closeMenu}
                >
                  <FileArchive size={16} className="doc-header-menu-icon" />
                  <span>Download with images (.zip)</span>
                </a>
                <button
                  type="button"
                  className="doc-header-menu-item"
                  role="menuitem"
                  onClick={openSaveToDrive}
                  title="Save to Google Drive as a Google Doc"
                >
                  <FileUp size={16} className="doc-header-menu-icon" />
                  <span>Save to Google Drive</span>
                </button>
                <SaveToDriveDialog
        isOpen={saveToDriveOpen}
        defaultName={doc.title}
        note={
          doc.assets.length > 0
            ? 'Embedded images are not included when saving to Google Docs.'
            : undefined
        }
        onSave={handleSaveToDrive}
        onClose={() => setSaveToDriveOpen(false)}
      />

      {canDelete && (
                  <>
                    <div className="doc-header-menu-separator" role="separator" />
                    <button
                      type="button"
                      className="doc-header-menu-item doc-header-menu-item--danger"
                      role="menuitem"
                      onClick={openDelete}
                    >
                      <Trash2 size={16} className="doc-header-menu-icon" />
                      <span>Delete</span>
                      <span className="doc-header-menu-key">D</span>
                    </button>
                  </>
                )}
              </div>
            )}
          </div>

          {(showModeBadge || doc.project_id || doc.autoproject_id || shareSummary || doc.require_approval) && (
            <div className="doc-header-meta">
              {showModeBadge && <DocModeBadge mode={doc.mode} />}
              {doc.require_approval && (
                <span
                  className="doc-header-project-chip doc-header-chip--static doc-header-approval-chip"
                  title={REQUIRE_APPROVAL_CHIP_TITLE}
                >
                  <ShieldCheck size={12} strokeWidth={2.25} aria-hidden="true" />
                  <span className="doc-header-project-name">Approval required</span>
                </span>
              )}
              {doc.project_id && project && (
                <Link
                  to={docsListPath(doc.project_id)}
                  className="doc-header-project-chip"
                  title={`All docs in ${projectName}`}
                >
                  <Folder size={12} strokeWidth={2.25} aria-hidden="true" />
                  <span className="doc-header-project-name">{projectName}</span>
                </Link>
              )}
              {doc.project_id && !project && (
                <span className="doc-header-project-chip doc-header-chip--static" title="A doc from a project">
                  <Folder size={12} strokeWidth={2.25} aria-hidden="true" />
                  <span className="doc-header-project-name">
                    {doc.shared_with_me ? 'Project doc' : projectName}
                  </span>
                </span>
              )}
              {doc.autoproject_id && !doc.shared_with_me && (
                <Link
                  to={autoprojectPath(doc.autoproject_id)}
                  className="doc-header-project-chip"
                  title="Open the AutoProject this doc belongs to"
                >
                  <Folder size={12} strokeWidth={2.25} aria-hidden="true" />
                  <span className="doc-header-project-name">AutoProject</span>
                </Link>
              )}
              {doc.autoproject_id && doc.shared_with_me && (
                <span className="doc-header-project-chip doc-header-chip--static" title="A doc from an AutoProject">
                  <Folder size={12} strokeWidth={2.25} aria-hidden="true" />
                  <span className="doc-header-project-name">AutoProject doc</span>
                </span>
              )}
              {shareSummary && canShare && (
                <button
                  type="button"
                  className="doc-header-project-chip doc-header-share-chip"
                  onClick={runShare}
                  title={shareChipTitle(doc)}
                >
                  <Users size={12} strokeWidth={2.25} aria-hidden="true" />
                  <span className="doc-header-project-name">{shareSummary}</span>
                </button>
              )}
              {shareSummary && !canShare && (
                <span
                  className="doc-header-project-chip doc-header-chip--static"
                  title={doc.owner?.email ? `Shared by ${doc.owner.email}` : undefined}
                >
                  <Users size={12} strokeWidth={2.25} aria-hidden="true" />
                  <span className="doc-header-project-name">{shareSummary}</span>
                </span>
              )}
            </div>
          )}
        </div>

        {(canEdit || canShare || showSourceToggle) && (
          <div className="doc-header-actions">
            {canEdit && (
              <button
                type="button"
                className="doc-header-action-button"
                onClick={runEdit}
                title="Edit the doc"
              >
                <FilePen size={16} aria-hidden="true" />
                <span>Edit</span>
              </button>
            )}
            {canShare && (
              <button
                type="button"
                className="doc-header-action-button"
                onClick={runShare}
                title="Share the doc"
              >
                <Users size={16} aria-hidden="true" />
                <span>Share</span>
              </button>
            )}
            {showSourceToggle && (
              <button
                type="button"
                className="doc-header-action-button doc-header-source-toggle"
                onClick={onToggleSource}
                title={showSource ? 'Show the rendered doc' : 'Show the raw markdown'}
              >
                {showSource ? <Eye size={16} aria-hidden="true" /> : <Code size={16} aria-hidden="true" />}
                <span>{showSource ? 'Show rendered' : 'Show source'}</span>
              </button>
            )}
          </div>
        )}
      </div>

      {notice && (
        <div className="doc-header-notice" role="status">
          {notice.text}
        </div>
      )}

      <SaveToDriveDialog
        isOpen={saveToDriveOpen}
        defaultName={doc.title}
        note={
          doc.assets.length > 0
            ? 'Embedded images are not included when saving to Google Docs.'
            : undefined
        }
        onSave={handleSaveToDrive}
        onClose={() => setSaveToDriveOpen(false)}
      />

      {canDelete && (
        <DocConfirmDialog
          isOpen={deleteOpen}
          title={`Delete '${doc.title}'?`}
          confirmLabel="Delete"
          busyLabel="Deleting..."
          tone="danger"
          busy={deleting}
          error={deleteError}
          onConfirm={() => void confirmDelete()}
          onClose={() => setDeleteOpen(false)}
        >
          <p>This cannot be undone.</p>
        </DocConfirmDialog>
      )}
    </div>
  );
}
