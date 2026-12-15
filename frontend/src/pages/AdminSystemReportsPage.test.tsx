import { afterEach, describe, it, expect, vi } from 'vitest';
import { cleanup, render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { AdminSystemReportsPage } from './AdminSystemReportsPage';

let mockIsAdmin = true;

vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({
    isAdmin: mockIsAdmin,
    isImpersonating: false,
    userEmail: 'admin@quest.local',
  }),
}));

vi.mock('../components/LatestActiveConversationsTable', () => ({
  LatestActiveConversationsTable: () => <div data-testid="section-latest">Latest</div>,
}));
vi.mock('../components/TotalUsageReport', () => ({
  TotalUsageReport: () => <div data-testid="section-usage">Usage</div>,
}));
vi.mock('../components/AdminOpsMenu', () => ({
  AdminOpsMenu: () => <div data-testid="admin-ops-menu" />,
}));

describe('AdminSystemReportsPage', () => {
  afterEach(() => {
    cleanup();
    mockIsAdmin = true;
    vi.restoreAllMocks();
  });

  it('renders section nav with aria-current and scrolls active nav item into view on switch', () => {
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;

    render(
      <MemoryRouter>
        <AdminSystemReportsPage />
      </MemoryRouter>,
    );

    const latestBtn = screen.getByRole('button', { name: 'Latest Conversations' });
    const usageBtn = screen.getByRole('button', { name: 'Total Usage' });
    expect(latestBtn.getAttribute('aria-current')).toBe('page');
    expect(usageBtn.getAttribute('aria-current')).toBeNull();
    expect(screen.getByTestId('section-latest')).toBeTruthy();

    fireEvent.click(usageBtn);

    expect(usageBtn.getAttribute('aria-current')).toBe('page');
    expect(latestBtn.getAttribute('aria-current')).toBeNull();
    expect(screen.getByTestId('section-usage')).toBeTruthy();
    expect(scrollIntoView).toHaveBeenCalledWith({
      behavior: 'smooth',
      block: 'nearest',
      inline: 'center',
    });
  });

  it('blocks non-admin users', () => {
    mockIsAdmin = false;
    render(
      <MemoryRouter>
        <AdminSystemReportsPage />
      </MemoryRouter>,
    );
    expect(screen.getByText('Not authorized.')).toBeTruthy();
  });
});
