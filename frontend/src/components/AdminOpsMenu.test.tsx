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

describe('AdminOpsMenu', () => {
  it('opens the inline user picker with name and email tooltips', async () => {
    mockUseAuth.mockReturnValue({
      isAdmin: true,
      isImpersonating: false,
      userEmail: 'admin@quest.local',
    });
    mockFetchAdminUsers.mockResolvedValue({
      users: [
        {
          id: 4,
          name: 'Samantha Rodriguez-Martinez',
          email: 'samantha.rodriguez-martinez@electriccapital.com',
        },
      ],
    });

    const { container } = render(
      <MemoryRouter>
        <AdminOpsMenu inline />
      </MemoryRouter>,
    );

    expect(container.querySelector('.admin-ops-container.admin-ops-inline')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Admin operations' }));
    fireEvent.click(screen.getByRole('button', { name: 'Impersonate user' }));

    await waitFor(() => {
      expect(screen.getByText('Samantha Rodriguez-Martinez')).toBeTruthy();
    });

    const nameEl = screen.getByText('Samantha Rodriguez-Martinez');
    const emailEl = screen.getByText('samantha.rodriguez-martinez@electriccapital.com');
    expect(nameEl.getAttribute('title')).toBe('Samantha Rodriguez-Martinez');
    expect(emailEl.getAttribute('title')).toBe('samantha.rodriguez-martinez@electriccapital.com');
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
