// The AutoProject composer around the shared Composer: the host's
// placeholder, Send handing the host a submission (never sending on the
// draft key), the two lock states (busy: no Stop; disabled: Stop), the
// draft text kept per draft key, the model seed, the public state (the
// warning banner, the public model menu and default, no skills), and the
// user's pick against the seeds: kept across a mode change that allows it, and
// never overwritten by a seed that was in flight.
import { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { AppModelInfo } from '../../api/types';
import { setModelCatalog } from '../../constants/models';
import { ConversationModelsProvider, useConversationModels } from '../../contexts/ConversationModelsContext';
import { getAutoProjectDraft, setAutoProjectDraft } from '../../store/autoprojectDrafts';
import { AutoProjectComposer, type AutoProjectComposerProps } from './AutoProjectComposer';

const MODEL = 'claude-sonnet-5';

const mocks = vi.hoisted(() => ({
  available: ['claude-sonnet-5', 'claude-opus-4-8'] as string[],
  auth: { sessionSnapshot: { default_model: null }, isAdmin: false, enabledFeatures: [] as string[] },
  queuedSkills: [] as string[],
  checkSession: vi.fn(),
}));

vi.mock('../../contexts/AppConfigContext', () => ({
  useAppConfig: () => ({
    appName: 'Atlas',
    availableModelIds: mocks.available,
    getAvailableModelIds: () => mocks.available,
    whenConfigLoaded: Promise.resolve(),
    maxUploadBytes: 1024,
    refreshAppConfig: vi.fn(),
  }),
}));

vi.mock('../../contexts/AuthContext', () => ({
  useAuth: () => mocks.auth,
}));

vi.mock('../../utils/auth', () => ({
  checkSession: () => mocks.checkSession(),
}));

vi.mock('../../contexts/ConversationSkillsContext', () => ({
  useConversationSkills: () => ({
    getQueuedSkillsForConversation: () => mocks.queuedSkills,
    setQueuedSkillsForConversation: () => {},
    getLoadedSkillsForConversation: () => [],
    setLoadedSkillsForConversation: () => {},
    markSkillsAsLoaded: () => {},
  }),
}));

vi.mock('../../hooks/useIsMobile', () => ({ useIsMobile: () => false }));

function model(id: string, slot: number, overrides: Partial<AppModelInfo> = {}): AppModelInfo {
  return {
    id,
    display_name: id,
    provider: 'anthropic',
    provider_label: 'Anthropic',
    max_input_tokens: 200000,
    deprecated: false,
    thinking_efforts: [],
    default_thinking_effort: null,
    slot,
    public_slot: slot,
    descriptor: '',
    slot_effort: null,
    allow_private: true,
    allow_public: true,
    ...overrides,
  };
}

function DraftModel({ draftKey }: { draftKey: string }) {
  const { getModelForConversation } = useConversationModels();
  return <span data-testid="draft-model">{getModelForConversation(draftKey)}</span>;
}

function renderComposer(props: Partial<AutoProjectComposerProps> = {}) {
  const onSubmit = vi.fn();
  const all = { draftKey: '__autoproject__:ap1', onSubmit, placeholder: 'What should Atlas do next?', ...props };
  const ui = (p: typeof all) => (
    <ConversationModelsProvider>
      <AutoProjectComposer {...p} />
      <DraftModel draftKey={p.draftKey} />
    </ConversationModelsProvider>
  );
  const utils = render(ui(all));
  return { ...utils, onSubmit, rerenderWith: (next: Partial<AutoProjectComposerProps>) => utils.rerender(ui({ ...all, ...next })) };
}

/** Pick a model in the menu's top level (the trigger shows the current one). */
function pickModel(id: string) {
  fireEvent.click(screen.getByTitle('Choose the model for this conversation'));
  fireEvent.click(within(screen.getByRole('menu')).getByText(id));
}

function input(): HTMLTextAreaElement {
  return screen.getByRole('textbox') as HTMLTextAreaElement;
}

beforeEach(() => {
  setModelCatalog([model('claude-opus-4-8', 1), model(MODEL, 2)]);
  sessionStorage.clear();
  mocks.queuedSkills = [];
  mocks.checkSession.mockReset().mockResolvedValue({ default_model: null });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  // The kept drafts live in memory for the page's life.
  setAutoProjectDraft('__autoproject__:ap1', '');
  setAutoProjectDraft('__autoproject__:ap2', '');
});

describe('AutoProjectComposer', () => {
  it('shows the host placeholder and hands Send to the host as a submission', async () => {
    const { onSubmit } = renderComposer({ initialModel: MODEL });
    expect(input().placeholder).toBe('What should Atlas do next?');
    await waitFor(() => expect(screen.getByTestId('draft-model').textContent).toBe(MODEL));

    fireEvent.change(input(), { target: { value: '  Draft the summary  ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(onSubmit).toHaveBeenCalledWith({
      text: 'Draft the summary',
      model: MODEL,
      modelPicked: false,
      thinkingEffort: null,
      skillIds: [],
      files: [],
      imageFiles: [],
    });
    expect(input().value).toBe('');
  });

  it('locks the input with Stop while a run works', () => {
    const onStop = vi.fn();
    renderComposer({ disabled: true, onStop, placeholder: 'Working...' });
    expect(input().disabled).toBe(true);
    expect(input().placeholder).toBe('Working...');
    expect(screen.queryByRole('button', { name: 'Send' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it('locks the input without Stop while a submit is in flight', () => {
    renderComposer({ busy: true, onStop: vi.fn(), placeholder: 'Starting...' });
    expect(input().disabled).toBe(true);
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull();
  });

  it('keeps the unsent text per draft key across remounts', () => {
    const { unmount } = renderComposer();
    fireEvent.change(input(), { target: { value: 'Half-written prompt' } });
    unmount();

    const { rerenderWith } = renderComposer();
    expect(input().value).toBe('Half-written prompt');

    rerenderWith({ draftKey: '__autoproject__:ap2' });
    expect(input().value).toBe('');
    rerenderWith({ draftKey: '__autoproject__:ap1' });
    expect(input().value).toBe('Half-written prompt');
  });

  it('clears the saved draft when Send immediately unmounts the composer and remounts empty', () => {
    const draftKey = '__autoproject__:ap1';
    function FloatingDockHost() {
      const [working, setWorking] = useState(false);
      return (
        <ConversationModelsProvider>
          {working ? (
            <button type="button" onClick={() => setWorking(false)}>Finish</button>
          ) : (
            <AutoProjectComposer
              draftKey={draftKey}
              initialModel={MODEL}
              placeholder="What should Atlas do next?"
              onSubmit={() => setWorking(true)}
            />
          )}
        </ConversationModelsProvider>
      );
    }

    render(<FloatingDockHost />);
    fireEvent.change(input(), { target: { value: 'test' } });
    expect(getAutoProjectDraft(draftKey)).toBe('test');

    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(getAutoProjectDraft(draftKey)).toBe('');

    // Simulate the run finishing and the dock turning back into a composer.
    fireEvent.click(screen.getByRole('button', { name: 'Finish' }));
    expect(input().value).toBe('');
    expect(input().placeholder).toBe('What should Atlas do next?');
  });

  it('seeds the draft model from the AutoProject and not again on a later prop change', async () => {
    const { rerenderWith } = renderComposer({ initialModel: 'claude-opus-4-8' });
    await waitFor(() => expect(screen.getByTestId('draft-model').textContent).toBe('claude-opus-4-8'));
    rerenderWith({ initialModel: MODEL });
    expect(screen.getByTestId('draft-model').textContent).toBe('claude-opus-4-8');
  });
});

describe('AutoProjectComposer on a public AutoProject', () => {
  const PRIVATE_ONLY = 'claude-opus-4-8';

  beforeEach(() => {
    // jsdom does not implement scrollIntoView (the model menu uses it).
    Element.prototype.scrollIntoView = vi.fn();
    setModelCatalog([model(PRIVATE_ONLY, 1, { allow_public: false, public_slot: null }), model(MODEL, 2)]);
  });

  it('warns that input may leave, in AutoProject words, and has no Skill button', () => {
    const { rerenderWith } = renderComposer({ isPublic: true });
    const banner = document.querySelector('.public-project-warning');
    expect(banner?.textContent).toBe(
      'Public AutoProject: its updates have internet access, and anything you write here may be sent to '
      + 'third-party websites. Do not include private or sensitive information.',
    );
    expect(screen.queryByRole('button', { name: 'Load skills' })).toBeNull();

    rerenderWith({ isPublic: false });
    expect(document.querySelector('.public-project-warning')).toBeNull();
    expect(screen.getByRole('button', { name: 'Load skills' })).toBeTruthy();
  });

  it('seeds the default for the mode again when the mode changes', async () => {
    const { rerenderWith } = renderComposer();
    await waitFor(() => expect(screen.getByTestId('draft-model').textContent).toBe(PRIVATE_ONLY));
    rerenderWith({ isPublic: true });
    await waitFor(() => expect(screen.getByTestId('draft-model').textContent).toBe(MODEL));
  });

  it('offers only the models allowed for public conversations', async () => {
    renderComposer({ isPublic: true });
    const trigger = await screen.findByRole('button', { name: new RegExp(MODEL) });
    fireEvent.click(trigger);
    fireEvent.click(screen.getByText('All models'));
    expect(screen.getAllByText(MODEL).length).toBeGreaterThan(1);
    expect(screen.queryByText(PRIVATE_ONLY)).toBeNull();
  });

  it('keeps a stored model that is not allowed here visible and blocks Send until another is picked', async () => {
    const { onSubmit } = renderComposer({ isPublic: true, initialModel: PRIVATE_ONLY });
    expect(await screen.findByText(`${PRIVATE_ONLY} (not allowed here)`)).toBeTruthy();
    fireEvent.change(input(), { target: { value: 'Survey' } });
    const send = screen.getByRole('button', { name: 'Send' }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.click(send);
    fireEvent.keyDown(input(), { key: 'Enter' });
    expect(onSubmit).not.toHaveBeenCalled();
    expect(input().value).toBe('Survey');
    expect(getAutoProjectDraft('__autoproject__:ap1')).toBe('Survey');

    pickModel(MODEL);
    fireEvent.keyDown(input(), { key: 'Enter' });
    expect(onSubmit).toHaveBeenCalledWith(expect.objectContaining({ text: 'Survey', model: MODEL, modelPicked: true }));
    expect(input().value).toBe('');
  });

  it('never submits skills queued before the mode was switched', async () => {
    mocks.queuedSkills = ['s1'];
    const { onSubmit, rerenderWith } = renderComposer({ isPublic: true, initialModel: MODEL });
    fireEvent.change(input(), { target: { value: 'Survey' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(onSubmit.mock.calls[0][0]).toMatchObject({ text: 'Survey', model: MODEL, skillIds: [] });

    rerenderWith({ isPublic: false });
    fireEvent.change(input(), { target: { value: 'Survey' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(onSubmit.mock.calls[1][0]).toMatchObject({ skillIds: ['s1'] });
  });
});

describe("AutoProjectComposer, the user's model pick against the seeds", () => {
  const PRIVATE_ONLY = 'claude-opus-4-8';
  const BOTH = 'claude-haiku-4-5';
  const shown = () => screen.getByTestId('draft-model').textContent;

  /** Holds every GET /me back until `land()`. */
  function holdSeeds() {
    const pending: (() => void)[] = [];
    mocks.checkSession.mockImplementation(
      () => new Promise((resolve) => { pending.push(() => resolve({ default_model: null })); }),
    );
    return { land: () => act(async () => { for (const resolve of pending.splice(0)) resolve(); }) };
  }

  function submitted(onSubmit: ReturnType<typeof vi.fn>) {
    fireEvent.change(input(), { target: { value: 'Survey' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    return onSubmit.mock.calls.at(-1)?.[0];
  }

  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.available = [PRIVATE_ONLY, MODEL, BOTH];
    // The defaults: PRIVATE_ONLY in private, MODEL in public.
    setModelCatalog([
      model(PRIVATE_ONLY, 1, { allow_public: false, public_slot: null }), model(MODEL, 2), model(BOTH, 3),
    ]);
  });

  it('keeps a pick that is allowed in the new mode, both ways', async () => {
    const { onSubmit, rerenderWith } = renderComposer();
    await waitFor(() => expect(mocks.checkSession).toHaveBeenCalled());
    pickModel(BOTH);
    for (const isPublic of [true, false, true]) {
      rerenderWith({ isPublic });
      await act(async () => {});
      expect(shown()).toBe(BOTH);
    }
    expect(submitted(onSubmit)).toMatchObject({ model: BOTH, modelPicked: true });
  });

  it('seeds again over a pick that is not allowed in the new mode, which is then no pick', async () => {
    const { onSubmit, rerenderWith } = renderComposer();
    await act(async () => {});
    pickModel(PRIVATE_ONLY);
    rerenderWith({ isPublic: true });
    await waitFor(() => expect(shown()).toBe(MODEL));
    expect(submitted(onSubmit)).toMatchObject({ model: MODEL, modelPicked: false });
  });

  it('keeps that pick when the mode goes back before the seed lands', async () => {
    const { onSubmit, rerenderWith } = renderComposer();
    await act(async () => {});
    pickModel(PRIVATE_ONLY);
    const seeds = holdSeeds();
    rerenderWith({ isPublic: true });
    rerenderWith({ isPublic: false });
    await seeds.land();
    expect(shown()).toBe(PRIVATE_ONLY);
    expect(submitted(onSubmit)).toMatchObject({ model: PRIVATE_ONLY, modelPicked: true });
  });

  it('lets a pick made while a seed is in flight win, on mount and after a mode change', async () => {
    const seeds = holdSeeds();
    const onModelChange = vi.fn();
    const { onSubmit, rerenderWith } = renderComposer({ onModelChange });
    pickModel(MODEL);
    await seeds.land();
    expect(shown()).toBe(MODEL);

    pickModel(PRIVATE_ONLY);
    rerenderWith({ isPublic: true });
    pickModel(BOTH);
    await seeds.land();
    expect(shown()).toBe(BOTH);
    // What was reported as the pick is what is shown and submitted.
    expect(onModelChange).toHaveBeenLastCalledWith(BOTH, null);
    expect(submitted(onSubmit)).toMatchObject({ model: BOTH, modelPicked: true });
  });
});
