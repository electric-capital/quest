/**
 * Pure helpers for how a Quest Table's sharing rules read in the Share dialog.
 * Mirrors utils/docSharing.ts against chat/tables/access.py.
 */

import type { TableListRow } from '../api/types';

/**
 * What sharing does for this table, as the owner's Share dialog explains it
 * (matching chat/tables/access.py):
 * - private tables: once shared, conversation writes need approval (a user
 *   table is always private);
 * - scope: recipients' conversations can use a shared user table, never a
 *   project or AutoProject table;
 * - history and columns: editors (owner and write shares) see and restore the
 *   full change log from creation, while column edits in the Columns panel
 *   stay owner-only.
 */
export function tableShareDialogNotes(table: TableListRow): string[] {
  const notes: string[] = [];
  const isUserTable = !table.project_id && !table.autoproject_id;
  const isPrivate = isUserTable || table.mode === 'private';
  if (isPrivate) {
    notes.push('Once shared, Quest asks for approval before any conversation changes this table.');
  }
  if (table.project_id) {
    notes.push("People you add can open it in Quest; their conversations can't use project tables.");
  } else if (table.autoproject_id) {
    notes.push("People you add can open it in Quest; their conversations can't use AutoProject tables.");
  } else {
    notes.push('People you add can open it in Quest and use it in their own conversations.');
  }
  notes.push(
    'People with edit access can see and restore the full change history, including changes from before you shared it. Only you can edit columns in the Columns panel.',
  );
  return notes;
}
