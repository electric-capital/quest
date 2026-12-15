/**
 * TableShareDialog -- the owner's Share dialog for Quest Tables, built on
 * ArtifactShareDialog and wired to the tables share API (/app/api/tables/{id}/shares)
 * and table sharing notes (utils/tableSharing).
 */

import { addTableShare, removeTableShare } from '../../api/tablesApi';
import type { TableDetail, TableListRow } from '../../api/types';
import { tableShareDialogNotes } from '../../utils/tableSharing';
import {
  ArtifactShareDialog,
  SHARE_SEARCH_DEBOUNCE_MS,
  SHARE_SEARCH_MIN_CHARS,
} from '../docs/ArtifactShareDialog';

export { SHARE_SEARCH_DEBOUNCE_MS, SHARE_SEARCH_MIN_CHARS };

export interface TableShareDialogProps {
  table: TableDetail;
  isOpen: boolean;
  onClose: () => void;
  /** The owner's row returned by a share add / change / remove. */
  onRowApplied: (row: TableListRow) => void;
}

export function TableShareDialog({ table, isOpen, onClose, onRowApplied }: TableShareDialogProps) {
  return (
    <ArtifactShareDialog
      artifactId={table.id}
      title={table.title}
      noun="table"
      shares={table.shares}
      notes={tableShareDialogNotes(table)}
      isOpen={isOpen}
      onClose={onClose}
      onAddShare={addTableShare}
      onRemoveShare={removeTableShare}
      onRowApplied={onRowApplied}
    />
  );
}
