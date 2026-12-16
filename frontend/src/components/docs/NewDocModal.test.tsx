// NewDocModal opened from an AutoProject page: the fixed location, the mode
// line only for a public AutoProject, and the create body (`autoproject_id`,
// never a `mode`). The project locations are covered in DocsListView.test.tsx.
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { NewDocModal } from './NewDocModal';

const mocks = vi.hoisted(() => ({ createDoc: vi.fn() }));

vi.mock('../../api/docsApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/docsApi')>()),
  createDoc: mocks.createDoc,
}));

function renderModal(isPublic: boolean) {
  return render(
    <MemoryRouter>
      <NewDocModal
        isOpen
        onClose={vi.fn()}
        onCreated={vi.fn()}
        projects={[]}
        initialProjectId={null}
        autoproject={{ id: 'ap1', title: 'Market study', public: isPublic }}
      />
    </MemoryRouter>,
  );
}

afterEach(cleanup);

describe('NewDocModal from an AutoProject page', () => {
  it('says a public AutoProject makes the doc public', async () => {
    mocks.createDoc.mockResolvedValue({ id: 'd1' });
    renderModal(true);
    expect(screen.getByText(/Mode:/).textContent).toBe(
      'Mode: Public — inherited from the AutoProject',
    );
    fireEvent.change(document.querySelector('#new-doc-title-input')!, { target: { value: 'Findings' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create Doc' }));
    await waitFor(() => expect(mocks.createDoc).toHaveBeenCalledWith({ title: 'Findings', autoproject_id: 'ap1' }));
  });

  it('has no mode line for a private one', () => {
    renderModal(false);
    expect(screen.getByText('Market study')).toBeTruthy();
    expect(screen.queryByText(/Mode:/)).toBeNull();
  });
});
