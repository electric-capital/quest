import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiClientError } from '../../api/request';
import type {
  ShareTableRequest,
  TableDetail,
  TableListRow,
  TableShare,
  TableUserRef,
  UserSearchResponse,
} from '../../api/types';
import { TableShareDialog } from './TableShareDialog';

const mocks = vi.hoisted(() => ({
  addTableShare: vi.fn<(id: string, body: ShareTableRequest) => Promise<TableListRow>>(),
  removeTableShare: vi.fn<(id: string, shareId: number) => Promise<TableListRow>>(),
  searchUsers: vi.fn<(query: string) => Promise<UserSearchResponse>>(),
}));

vi.mock('../../api/tablesApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/tablesApi')>()),
  addTableShare: mocks.addTableShare,
  removeTableShare: mocks.removeTableShare,
}));

vi.mock('../../api/client', () => ({
  searchUsers: mocks.searchUsers,
}));

const ANA = { id: 2, name: 'Ana Lopez', email: 'ana@x.test' };
const BO = { id: 3, name: 'Bo Chen', email: 'bo@x.test' };

function share(
  id: number,
  user: TableUserRef | null,
  permission: TableShare['permission'] = 'read',
): TableShare {
  return { id, user_id: user?.id ?? null, permission, created_at: '2026-10-01T00:00:00', user };
}

function detail(overrides: Partial<TableDetail> = {}): TableDetail {
  return {
    id: 't1',
    owner_id: 1,
    project_id: null,
    autoproject_id: null,
    title: 'Leads',
    description: '',
    mode: 'private',
    schema_version: 1,
    row_count: 10,
    last_write_source: 'ui:1',
    require_approval: false,
    created_at: '2026-10-01T00:00:00',
    updated_at: '2026-10-02T00:00:00',
    scope: overrides.project_id ? 'project' : overrides.autoproject_id ? 'autoproject' : 'user',
    column_count: 1,
    shared: (overrides.shares ?? []).length > 0,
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
    schema: [],
    last_write_conversation: null,
    ...overrides,
  };
}

function row(shares: TableShare[]): TableListRow {
  const full: Partial<TableDetail> = detail({ shares });
  delete full.schema;
  delete full.last_write_conversation;
  return full as TableListRow;
}

function renderDialog(
  table: TableDetail,
  props: { onClose?: () => void; onRowApplied?: (row: TableListRow) => void } = {},
) {
  const onClose = props.onClose ?? vi.fn();
  const onRowApplied = props.onRowApplied ?? vi.fn();
  const utils = render(
    <TableShareDialog table={table} isOpen onClose={onClose} onRowApplied={onRowApplied} />,
  );
  return { ...utils, onClose, onRowApplied };
}

function emailInput(): HTMLInputElement {
  return screen.getByRole('combobox', { name: 'Name or email' }) as HTMLInputElement;
}

function addPermissionSelect(): HTMLSelectElement {
  return screen.getByRole('combobox', { name: 'Permission for the person you add' }) as HTMLSelectElement;
}

function everyoneSelect(): HTMLSelectElement {
  return screen.getByRole('combobox', { name: 'Everyone on this install' }) as HTMLSelectElement;
}

function personSelect(who: string): HTMLSelectElement {
  return screen.getByRole('combobox', { name: `Permission for ${who}` }) as HTMLSelectElement;
}

function button(name: string): HTMLButtonElement {
  return screen.getByRole('button', { name }) as HTMLButtonElement;
}

async function click(el: HTMLElement) {
  await act(async () => {
    fireEvent.click(el);
  });
}

beforeEach(() => {
  mocks.addTableShare.mockReset();
  mocks.removeTableShare.mockReset();
  mocks.searchUsers.mockReset();
  mocks.searchUsers.mockResolvedValue({ users: [] });
});

afterEach(() => {
  cleanup();
});

describe('TableShareDialog', () => {
  it('renders nothing while closed', () => {
    render(<TableShareDialog table={detail()} isOpen={false} onClose={vi.fn()} onRowApplied={vi.fn()} />);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('opens with table title, empty roster, and table-specific notes', async () => {
    renderDialog(detail());
    const dialog = screen.getByRole('dialog', { name: "Share 'Leads'" });
    expect(within(dialog).getByRole('heading', { name: "Share 'Leads'" })).toBeTruthy();
    expect(screen.getByText('Not shared with anyone yet.')).toBeTruthy();
    expect(
      screen.getByText('Once shared, Quest asks for approval before any conversation changes this table.'),
    ).toBeTruthy();
    expect(
      screen.getByText('People you add can open it in Quest and use it in their own conversations.'),
    ).toBeTruthy();
    expect(
      screen.getByText(
        'People with edit access can see and restore the full change history, including changes from before you shared it. Only you can edit columns in the Columns panel.',
      ),
    ).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(emailInput()));
  });

  it('adds, updates and removes a person through the tables share API', async () => {
    mocks.searchUsers.mockResolvedValue({ users: [ANA, BO] });
    const added = row([share(11, ANA, 'write')]);
    const downgraded = row([share(11, ANA, 'read')]);
    const cleared = row([]);
    mocks.addTableShare.mockResolvedValueOnce(added).mockResolvedValueOnce(downgraded);
    mocks.removeTableShare.mockResolvedValueOnce(cleared);

    const { onRowApplied } = renderDialog(detail());

    fireEvent.change(emailInput(), { target: { value: 'ana' } });
    const option = await screen.findByRole('option', { name: /Ana Lopez/ });
    fireEvent.mouseDown(option);
    expect(emailInput().value).toBe('ana@x.test');

    fireEvent.change(addPermissionSelect(), { target: { value: 'write' } });
    await click(button('Add'));
    expect(mocks.addTableShare).toHaveBeenLastCalledWith('t1', {
      user_email: 'ana@x.test',
      permission: 'write',
    });
    expect(onRowApplied).toHaveBeenCalledWith(added);
    expect(personSelect('ana@x.test').value).toBe('write');

    await act(async () => {
      fireEvent.change(personSelect('ana@x.test'), { target: { value: 'read' } });
    });
    expect(mocks.addTableShare).toHaveBeenLastCalledWith('t1', {
      user_email: 'ana@x.test',
      permission: 'read',
    });
    expect(onRowApplied).toHaveBeenCalledWith(downgraded);
    expect(personSelect('ana@x.test').value).toBe('read');

    await click(button('Remove ana@x.test'));
    expect(mocks.removeTableShare).toHaveBeenCalledWith('t1', 11);
    expect(onRowApplied).toHaveBeenCalledWith(cleared);
    expect(screen.getByText('Not shared with anyone yet.')).toBeTruthy();
  });

  it('confirms everyone access with table wording, and revokes without confirm', async () => {
    mocks.addTableShare.mockResolvedValueOnce(row([share(20, null, 'write')]));
    mocks.removeTableShare.mockResolvedValueOnce(row([]));
    renderDialog(detail());

    fireEvent.change(everyoneSelect(), { target: { value: 'read' } });
    expect(screen.getByText('Every Quest user will be able to open this table.')).toBeTruthy();
    await click(button('Cancel'));
    expect(mocks.addTableShare).not.toHaveBeenCalled();

    fireEvent.change(everyoneSelect(), { target: { value: 'write' } });
    expect(screen.getByText('Every Quest user will be able to open this table and edit it.')).toBeTruthy();
    await click(button('Share with everyone'));
    expect(mocks.addTableShare).toHaveBeenCalledWith('t1', { everyone: true, permission: 'write' });
    expect(everyoneSelect().value).toBe('write');

    await act(async () => {
      fireEvent.change(everyoneSelect(), { target: { value: 'none' } });
    });
    expect(mocks.removeTableShare).toHaveBeenCalledWith('t1', 20);
    expect(everyoneSelect().value).toBe('none');
  });

  it('surfaces table share API errors inline', async () => {
    mocks.addTableShare.mockRejectedValueOnce(
      new ApiClientError('You own this table; share it with someone else.', 400, 'cannot_share_with_owner'),
    );
    renderDialog(detail());
    fireEvent.change(emailInput(), { target: { value: 'me@x.test' } });
    await click(button('Add'));
    expect(screen.getByRole('alert').textContent).toBe('You own this table; share it with someone else.');
  });

  it('adjusts notes for public project and AutoProject tables', () => {
    renderDialog(detail({ project_id: 'p1', mode: 'public' }));
    expect(
      screen.queryByText('Once shared, Quest asks for approval before any conversation changes this table.'),
    ).toBeNull();
    expect(
      screen.getByText("People you add can open it in Quest; their conversations can't use project tables."),
    ).toBeTruthy();
    cleanup();

    renderDialog(detail({ autoproject_id: 'ap1', mode: 'private' }));
    expect(
      screen.getByText("People you add can open it in Quest; their conversations can't use AutoProject tables."),
    ).toBeTruthy();
  });
});
