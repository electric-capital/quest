/**
 * DocShareDialog -- the owner's Share dialog for Quest Docs, built on the
 * shared ArtifactShareDialog and wired to the docs share API and notes.
 */

import { removeDocShare, shareDoc } from '../../api/docsApi';
import type { Doc, DocDetail } from '../../api/types';
import { shareDialogNotes } from '../../utils/docSharing';
import {
  ArtifactShareDialog,
  SHARE_SEARCH_DEBOUNCE_MS,
  SHARE_SEARCH_MIN_CHARS,
} from './ArtifactShareDialog';

export { SHARE_SEARCH_DEBOUNCE_MS, SHARE_SEARCH_MIN_CHARS };

export interface DocShareDialogProps {
  doc: DocDetail;
  isOpen: boolean;
  onClose: () => void;
  /** The owner's row returned by a share add / change / remove. */
  onRowApplied: (row: Doc) => void;
}

export function DocShareDialog({ doc, isOpen, onClose, onRowApplied }: DocShareDialogProps) {
  return (
    <ArtifactShareDialog
      artifactId={doc.id}
      title={doc.title}
      noun="doc"
      shares={doc.shares}
      notes={shareDialogNotes(doc)}
      isOpen={isOpen}
      onClose={onClose}
      onAddShare={shareDoc}
      onRemoveShare={removeDocShare}
      onRowApplied={onRowApplied}
    />
  );
}
