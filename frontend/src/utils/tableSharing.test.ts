import { describe, expect, it } from 'vitest';
import type { TableListRow } from '../api/types';
import { tableShareDialogNotes } from './tableSharing';

function table(overrides: Partial<TableListRow> = {}): TableListRow {
  return {
    id: 't1',
    owner_id: 1,
    project_id: null,
    autoproject_id: null,
    title: 'Leads',
    description: '',
    mode: 'private',
    schema_version: 1,
    row_count: 0,
    last_write_source: null,
    require_approval: false,
    created_at: '2026-10-01T00:00:00',
    updated_at: '2026-10-01T00:00:00',
    scope: overrides.project_id ? 'project' : overrides.autoproject_id ? 'autoproject' : 'user',
    column_count: 1,
    shared: false,
    shared_with_me: false,
    permission: null,
    owner: null,
    shares: [],
    last_write_user: null,
    access: {
      can_read: true,
      rows: 'free',
      schema: 'approval',
      can_edit: true,
      can_restore: true,
      can_rename: true,
      can_delete: true,
      can_share: true,
      can_edit_schema: true,
      can_require_approval: true,
      can_download_history: true,
      deny_reason: null,
      schema_deny_reason: null,
    },
    ...overrides,
  };
}

const APPROVAL = 'Once shared, Quest asks for approval before any conversation changes this table.';
const USER_TABLE = 'People you add can open it in Quest and use it in their own conversations.';
const PROJECT_TABLE = "People you add can open it in Quest; their conversations can't use project tables.";
const AUTOPROJECT_TABLE =
  "People you add can open it in Quest; their conversations can't use AutoProject tables.";
const HISTORY_AND_COLUMNS =
  'People with edit access can see and restore the full change history, including changes from before you shared it. Only you can edit columns in the Columns panel.';

describe('tableShareDialogNotes', () => {
  it('explains a user table (always private, usable in recipient conversations)', () => {
    expect(tableShareDialogNotes(table())).toEqual([APPROVAL, USER_TABLE, HISTORY_AND_COLUMNS]);
    // A user table is always private even if mode were somehow misreported.
    expect(tableShareDialogNotes(table({ mode: 'public' }))[0]).toBe(APPROVAL);
  });

  it('explains a private project table', () => {
    expect(tableShareDialogNotes(table({ project_id: 'p1', mode: 'private' }))).toEqual([
      APPROVAL,
      PROJECT_TABLE,
      HISTORY_AND_COLUMNS,
    ]);
  });

  it('explains a public project table (no approval note)', () => {
    expect(tableShareDialogNotes(table({ project_id: 'p1', mode: 'public' }))).toEqual([
      PROJECT_TABLE,
      HISTORY_AND_COLUMNS,
    ]);
  });

  it('explains an AutoProject table (UI-only for recipients)', () => {
    expect(tableShareDialogNotes(table({ autoproject_id: 'ap1', mode: 'private' }))).toEqual([
      APPROVAL,
      AUTOPROJECT_TABLE,
      HISTORY_AND_COLUMNS,
    ]);
    expect(tableShareDialogNotes(table({ autoproject_id: 'ap1', mode: 'public' }))).toEqual([
      AUTOPROJECT_TABLE,
      HISTORY_AND_COLUMNS,
    ]);
  });
});
