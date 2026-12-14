import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { AdminOpsMenu } from './AdminOpsMenu';

const mockUseAuth = vi.fn();
vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => mockUseAuth(),
}));

const mockFetchAdminUsers = vi.fn();
const mockImpersonateUser = vi.fn();
const mockStopImpersonation = vi.fn();
const mockTriggerAdminShutdown = vi.fn();
vi.mock('../api/client', () => ({
  fetchAdminUsers: () => mockFetchAdminUsers(),
  impersonateUser: (id: number) => mockImpersonateUser(id),
  stopImpersonation: () => mockStopImpersonation(),
  triggerAdminShutdown: () => mockTriggerAdminShutdown(),
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const SAMPLE_USERS = [
  { id: 2, name: 'Alice Smith', email: 'alice@quest.local' },
  { id: 3, name: 'Bob Jones', email: 'bob@electriccapital.com' },
  {
    id: 4,
    name: 'Samantha Rodriguez-Martinez',
    email: 'samantha.rodriguez-martinez@electriccapital.com',
  },
];

describe('AdminOpsMenu', () => {
  it('opens the inline user picker with auto-focused typeahead and tooltips', async () => {
    mockUseAuth.mockReturnValue({
      isAdmin: true,
      isImpersonating: false,
      userEmail: 'admin@quest.local',
    });
    mockFetchAdminUsers.mockResolvedValue({ users: SAMPLE_USERS });

    const { container } = render(
      <MemoryRouter>
        <AdminOpsMenu inline />
      </MemoryRouter>,
    );

    expect(container.querySelector('.admin-ops-container.admin-ops-inline')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Admin operations' }));
    fireEvent.click(screen.getByRole('button', { name: 'Impersonate user' }));

    const input = await screen.findByRole('textbox', { name: 'Filter users' });
    expect(document.activeElement).toBe(input);

    const nameEl = screen.getByText('Samantha Rodriguez-Martinez');
    const emailEl = screen.getByText('samantha.rodriguez-martinez@electriccapital.com');
    expect(nameEl.getAttribute('title')).toBe('Samantha Rodriguez-Martinez');
    expect(emailEl.getAttribute('title')).toBe('samantha.rodriguez-martinez@electriccapital.com');
  });

  it('filters users by name and email and shows an empty-match state', async () => {
    mockUseAuth.mockReturnValue({
      isAdmin: true,
      isImpersonating: false,
      userEmail: 'admin@quest.local',
    });
    mockFetchAdminUsers.mockResolvedValue({ users: SAMPLE_USERS });

    render(
      <MemoryRouter>
        <AdminOpsMenu inline />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Admin operations' }));
    fireEvent.click(screen.getByRole('button', { name: 'Impersonate user' }));

    const input = await screen.findByRole('textbox', { name: 'Filter users' });

    // Match by name (case-insensitive)
    fireEvent.change(input, { target: { value: 'ALICE' } });
    expect(screen.getByText('Alice Smith')).toBeTruthy();
    expect(screen.queryByText('Bob Jones')).toBeNull();

    // Match by email domain
    fireEvent.change(input, { target: { value: 'electriccapital' } });
    expect(screen.queryByText('Alice Smith')).toBeNull();
    expect(screen.getByText('Bob Jones')).toBeTruthy();
    expect(screen.getByText('Samantha Rodriguez-Martinez')).toBeTruthy();

    // No matching users
    fireEvent.change(input, { target: { value: 'nobody-here' } });
    expect(screen.getByText('No matching users')).toBeTruthy();
  });

  it('supports keyboard navigation, Enter to select, and Escape to clear/back', async () => {
    mockUseAuth.mockReturnValue({
      isAdmin: true,
      isImpersonating: false,
      userEmail: 'admin@quest.local',
    });
    mockFetchAdminUsers.mockResolvedValue({ users: SAMPLE_USERS });
    mockImpersonateUser.mockResolvedValue({ success: true });

    render(
      <MemoryRouter>
        <AdminOpsMenu inline />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Admin operations' }));
    fireEvent.click(screen.getByRole('button', { name: 'Impersonate user' }));

    const input = await screen.findByRole('textbox', { name: 'Filter users' });

    // Filter down to two users, arrow down to second, press Enter
    fireEvent.change(input, { target: { value: 'electriccapital' } });
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    fireEvent.keyDown(input, { key: 'Enter' });

    await waitFor(() => {
      expect(mockImpersonateUser).toHaveBeenCalledWith(4);
    });

    // First Escape clears the query; second Escape leaves the user picker
    fireEvent.keyDown(input, { key: 'Escape' });
    expect((input as HTMLInputElement).value).toBe('');
    expect(screen.getByText('Alice Smith')).toBeTruthy();

    fireEvent.keyDown(input, { key: 'Escape' });
    expect(screen.queryByRole('textbox', { name: 'Filter users' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Impersonate user' })).toBeTruthy();
  });

  it('shows impersonation info and stop button while impersonating', () => {
    mockUseAuth.mockReturnValue({
      isAdmin: false,
      isImpersonating: true,
      userEmail: 'christopher.washington@electriccapital.com',
    });

    const { container } = render(
      <MemoryRouter>
        <AdminOpsMenu />
      </MemoryRouter>,
    );

    expect(container.querySelector('.admin-ops-inline')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Impersonation active' }));

    expect(screen.getByText('christopher.washington@electriccapital.com')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'End impersonation' })).toBeTruthy();
  });
});
