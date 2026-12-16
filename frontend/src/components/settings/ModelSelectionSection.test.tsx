import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ModelSelectionListResponse, ModelSelectionUpdate } from '../../api/types';
import { ModelSelectionSection } from './ModelSelectionSection';

const mocks = vi.hoisted(() => ({
  fetchModelSelection: vi.fn<() => Promise<ModelSelectionListResponse>>(),
  updateModelSelection: vi.fn<(body: ModelSelectionUpdate) => Promise<ModelSelectionListResponse>>(),
  refreshAppConfig: vi.fn(),
}));

vi.mock('../../api/client', () => ({
  fetchModelSelection: () => mocks.fetchModelSelection(),
  updateModelSelection: (body: ModelSelectionUpdate) => mocks.updateModelSelection(body),
}));
vi.mock('../../contexts/AppConfigContext', () => ({
  useAppConfig: () => ({ refreshAppConfig: mocks.refreshAppConfig }),
}));

function baseResponse(overrides: Partial<ModelSelectionListResponse> = {}): ModelSelectionListResponse {
  return {
    max_slots: 5,
    max_descriptor_length: 60,
    models: [
      {
        id: 'gemini-3.8-flash',
        wire_id: 'gemini-3.8-flash',
        display_name: 'Gemini 3.8 Flash',
        provider_label: 'Gemini on Vertex',
        instance_id: null,
        session_compat_group: 'gemini:vertex',
        available: true,
        unavailable_reason: null,
        thinking_efforts: ['low', 'medium', 'high'],
        default_thinking_effort: 'medium',
        slot: 3,
        public_slot: 3,
        descriptor: 'Fastest ($)',
        slot_effort: null,
        allow_private: true,
        allow_public: true,
      },
      {
        id: 'gemini-4-neon',
        wire_id: 'gemini-4-neon',
        display_name: 'Gemini 4 Neon',
        provider_label: 'Gemini on Vertex',
        instance_id: null,
        session_compat_group: 'gemini:vertex',
        available: true,
        unavailable_reason: null,
        thinking_efforts: ['low', 'medium', 'high', 'xhigh'],
        default_thinking_effort: 'high',
        slot: null,
        public_slot: null,
        descriptor: '',
        slot_effort: null,
        allow_private: true,
        allow_public: true,
      },
      {
        id: 'claude-opus-4-8',
        wire_id: 'claude-opus-4-8',
        display_name: 'Claude Opus 4.8',
        provider_label: 'Claude on Vertex',
        instance_id: null,
        session_compat_group: 'anthropic:vertex',
        available: true,
        unavailable_reason: null,
        thinking_efforts: ['none', 'low', 'medium', 'high', 'xhigh', 'max'],
        default_thinking_effort: 'medium',
        slot: 1,
        public_slot: 1,
        descriptor: 'Smart ($$$)',
        slot_effort: null,
        allow_private: true,
        allow_public: true,
      },
      {
        id: 'gemini:gemini-3.8-flash',
        wire_id: 'gemini-3.8-flash',
        display_name: 'Gemini 3.8 Flash',
        provider_label: 'Google Gemini API',
        instance_id: 'gemini',
        session_compat_group: 'gemini:instance:gemini',
        available: true,
        unavailable_reason: null,
        thinking_efforts: [],
        default_thinking_effort: null,
        slot: null,
        public_slot: null,
        descriptor: '',
        slot_effort: null,
        allow_private: true,
        allow_public: true,
      },
    ],
    retired: [],
    ...overrides,
  };
}

beforeEach(() => {
  mocks.fetchModelSelection.mockReset();
  mocks.updateModelSelection.mockReset();
  mocks.refreshAppConfig.mockReset();
});

afterEach(cleanup);

describe('ModelSelectionSection retirement', () => {
  it('hides the retired section on a fresh install with no retired or in-use discontinued models', async () => {
    mocks.fetchModelSelection.mockResolvedValue(baseResponse());
    render(<ModelSelectionSection />);
    await waitFor(() => expect(screen.getByText('Gemini 4 Neon')).toBeTruthy());
    expect(screen.queryByRole('heading', { name: 'Retired models' })).toBeNull();
  });

  it('retires an active model via the three-dot menu, limits replacements to session-compatible models, and saves', async () => {
    const initial = baseResponse();
    mocks.fetchModelSelection.mockResolvedValue(initial);
    mocks.updateModelSelection.mockImplementation(async (body) => ({
      ...initial,
      models: initial.models.filter((m) => body.models.some((b) => b.id === m.id)),
      retired: body.retired.map((r) => {
        const src = initial.models.find((m) => m.id === r.id)!;
        return {
          id: src.id,
          wire_id: src.wire_id,
          display_name: src.display_name,
          provider_label: src.provider_label,
          instance_id: src.instance_id,
          session_compat_group: src.session_compat_group,
          replacement: r.replacement,
          reason: 'retired',
          can_unretire: true,
          in_use: false,
        };
      }),
    }));

    render(<ModelSelectionSection />);
    await waitFor(() => expect(screen.getByText('Gemini 4 Neon')).toBeTruthy());

    // Open three-dot menu for Gemini 3.8 Flash (Vertex) and click Retire
    const menuBtns = screen.getAllByRole('button', { name: 'Actions for Gemini 3.8 Flash' });
    fireEvent.click(menuBtns[0]);
    fireEvent.click(screen.getByRole('menuitem', { name: 'Retire' }));

    // Retired section appears below with the retired model
    const retiredSection = screen.getByLabelText('Retired models');
    expect(within(retiredSection).getByText('Gemini 3.8 Flash')).toBeTruthy();

    // Replacement dropdown ONLY lists session-compatible active Vertex Gemini models
    // (Gemini 4 Neon), NOT Claude Opus 4.8 and NOT Gemini Developer API's Gemini 3.8 Flash!
    const select = within(retiredSection).getByLabelText('Replacement model for Gemini 3.8 Flash') as HTMLSelectElement;
    const optionValues = Array.from(select.options).map((o) => o.value);
    expect(optionValues).toEqual(['', 'gemini-4-neon']);

    // Pick replacement and save
    fireEvent.change(select, { target: { value: 'gemini-4-neon' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(mocks.updateModelSelection).toHaveBeenCalledTimes(1));
    const sent = mocks.updateModelSelection.mock.calls[0][0];
    expect(sent.models.map((m) => m.id)).not.toContain('gemini-3.8-flash');
    expect(sent.retired).toEqual([{ id: 'gemini-3.8-flash', replacement: 'gemini-4-neon' }]);
    expect(mocks.refreshAppConfig).toHaveBeenCalledTimes(1);
  });

  it('shows auto-detected in-use discontinued models without Restore and lets active retired models be restored', async () => {
    mocks.fetchModelSelection.mockResolvedValue(baseResponse({
      retired: [
        {
          id: 'gemini-3.6-flash',
          wire_id: 'gemini-3.6-flash',
          display_name: 'Gemini 3.6 Flash',
          provider_label: 'Gemini on Vertex',
          instance_id: null,
          session_compat_group: 'gemini:vertex',
          replacement: null,
          reason: 'discontinued',
          can_unretire: false,
          in_use: true,
        },
      ],
    }));

    render(<ModelSelectionSection />);
    await waitFor(() => expect(screen.getByText('Gemini 3.6 Flash')).toBeTruthy());

    const retiredSection = screen.getByLabelText('Retired models');
    expect(within(retiredSection).getByText('Discontinued')).toBeTruthy();
    expect(within(retiredSection).getByText('In use')).toBeTruthy();
    // Discontinued model cannot be unretired back to the active table
    expect(within(retiredSection).queryByRole('button', { name: 'Restore' })).toBeNull();

    // Compatible replacements for Vertex gemini-3.6-flash are Vertex Gemini models only
    const select = within(retiredSection).getByLabelText('Replacement model for Gemini 3.6 Flash') as HTMLSelectElement;
    expect(Array.from(select.options).map((o) => o.value)).toEqual([
      '',
      'gemini-3.8-flash',
      'gemini-4-neon',
    ]);

    // Retiring an active model gives it a Restore button; clicking Restore returns it
    fireEvent.click(screen.getByRole('button', { name: 'Actions for Claude Opus 4.8' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Retire' }));
    const restoreBtn = within(retiredSection).getByRole('button', { name: 'Restore' });
    fireEvent.click(restoreBtn);
    expect(within(retiredSection).queryByText('Claude Opus 4.8')).toBeNull();
  });

  it('discards unsaved changes from the floating gutter', async () => {
    mocks.fetchModelSelection.mockResolvedValue(baseResponse());
    render(<ModelSelectionSection />);
    await waitFor(() => expect(screen.getByText('Gemini 4 Neon')).toBeTruthy());

    const discard = screen.getByRole('button', { name: 'Discard' }) as HTMLButtonElement;
    const save = screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;
    expect(discard.disabled).toBe(true);
    expect(save.disabled).toBe(true);

    const input = screen.getByLabelText('Descriptor for Gemini 4 Neon') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'Balanced' } });
    expect(discard.disabled).toBe(false);
    expect(save.disabled).toBe(false);

    fireEvent.click(discard);
    expect(input.value).toBe('');
    expect(discard.disabled).toBe(true);
    expect(save.disabled).toBe(true);
  });
});
