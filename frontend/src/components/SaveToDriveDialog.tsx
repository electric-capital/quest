/**
 * Shared "Save to Google Drive" dialog for uploading markdown content to
 * Google Drive as a Google Doc. Used by FileViewerModal (workspace `.md`
 * files) and DocHeader (Quest Docs).
 *
 * Mounts via ModalShell (z-index above FileViewerModal) and handles Escape
 * in the capture phase so dismissing it never dismisses an underlying modal
 * (e.g. FileViewerModal). While a save request is in flight, backdrop clicks
 * and Escape are ignored so the result or error is never silently dropped.
 */

import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { errorMessage } from '../utils/errorMessage';
import { ModalShell } from './ModalShell';
import './SaveToDriveDialog.css';

export interface SaveToDriveResult {
  id: string;
  name: string;
  url: string;
}

export interface SaveToDriveDialogProps {
  isOpen: boolean;
  /** Pre-filled document name when the dialog opens. */
  defaultName: string;
  /** Optional muted note displayed below the input (e.g. about embedded images). */
  note?: string;
  onSave: (title: string) => Promise<SaveToDriveResult>;
  onClose: () => void;
}

export function SaveToDriveDialog({
  isOpen,
  defaultName,
  note,
  onSave,
  onClose,
}: SaveToDriveDialogProps) {
  const titleId = useId();
  const inputId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const sessionRef = useRef(0);

  const [docName, setDocName] = useState(defaultName);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saveSuccess, setSaveSuccess] = useState<string | null>(null);

  // Reset form state and select the pre-filled name each time the dialog opens.
  useEffect(() => {
    sessionRef.current += 1;
    if (!isOpen) return;
    setDocName(defaultName);
    setSaving(false);
    setSaveError(null);
    setSaveSuccess(null);
    const timer = window.setTimeout(() => {
      inputRef.current?.focus();
      inputRef.current?.select();
    }, 0);
    return () => window.clearTimeout(timer);
    // defaultName is captured on open so external prop churn doesn't wipe edits.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen]);

  const handleClose = useCallback(() => {
    if (!saving) {
      onClose();
    }
  }, [saving, onClose]);

  // Capture-phase Escape so dismissing this dialog does not also close a
  // parent ModalShell (such as FileViewerModal).
  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        handleClose();
      }
    };
    document.addEventListener('keydown', handleKeyDown, true);
    return () => document.removeEventListener('keydown', handleKeyDown, true);
  }, [isOpen, handleClose]);

  const handleSave = useCallback(async () => {
    const trimmed = docName.trim();
    if (!trimmed) {
      setSaveError('Document name cannot be empty');
      return;
    }
    const session = sessionRef.current;
    setSaving(true);
    setSaveError(null);
    try {
      const result = await onSave(trimmed);
      if (sessionRef.current !== session) return;
      setSaveSuccess(result.url);
    } catch (err) {
      if (sessionRef.current !== session) return;
      setSaveError(errorMessage(err, 'Failed to save to Google Drive'));
    } finally {
      if (sessionRef.current === session) {
        setSaving(false);
      }
    }
  }, [docName, onSave]);

  return (
    <ModalShell
      isOpen={isOpen}
      onClose={handleClose}
      onEscape={null}
      overlayClassName="save-to-drive-overlay"
      modalClassName="save-to-drive-dialog"
      ariaLabelledBy={titleId}
    >
      <h3 id={titleId} className="save-to-drive-title">Save to Google Drive</h3>
      {saveSuccess ? (
        <div className="save-to-drive-success">
          <span>Saved successfully!</span>
          <a
            href={saveSuccess}
            target="_blank"
            rel="noopener noreferrer"
            className="save-to-drive-link"
          >
            Open in Google Docs
          </a>
          <div className="save-to-drive-actions">
            <button
              type="button"
              className="save-to-drive-btn save-to-drive-btn-secondary"
              onClick={handleClose}
            >
              Close
            </button>
          </div>
        </div>
      ) : (
        <>
          <label htmlFor={inputId} className="save-to-drive-label">Document name</label>
          <input
            id={inputId}
            ref={inputRef}
            className="save-to-drive-input"
            type="text"
            value={docName}
            onChange={(e) => setDocName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !saving) void handleSave();
            }}
            disabled={saving}
            autoFocus
          />
          {note && <p className="save-to-drive-note">{note}</p>}
          {saveError && (
            <div className="save-to-drive-error" role="alert">
              {saveError}
            </div>
          )}
          <div className="save-to-drive-actions">
            <button
              type="button"
              className="save-to-drive-btn save-to-drive-btn-secondary"
              onClick={handleClose}
              disabled={saving}
            >
              Cancel
            </button>
            <button
              type="button"
              className="save-to-drive-btn save-to-drive-btn-primary"
              onClick={() => void handleSave()}
              disabled={saving}
            >
              {saving ? 'Saving...' : 'Save'}
            </button>
          </div>
        </>
      )}
    </ModalShell>
  );
}
