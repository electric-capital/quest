// The New AutoProject page with the real composer: the model saved with the
// AutoProject (POST /autoprojects) is the one the user picked and still sees,
// whatever the "Public AutoProject" box did in between. The page's other
// behaviour is covered in NewAutoProjectPage.test.tsx with a stubbed composer.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import type { AppModelInfo } from '../../api/types';
import { AUTOPROJECT_DRAFT_KEY } from '../../constants/drafts';
import { setModelCatalog } from '../../constants/models';
import { ConversationModelsProvider } from '../../contexts/ConversationModelsContext';
import { setAutoProjectDraft } from '../../store/autoprojectDrafts';
import { NewAutoProjectPage } from './NewAutoProjectPage';

const PRIVATE_ONLY = 'claude-opus-4-8';
const PUBLIC_DEFAULT = 'claude-sonnet-5';
const BOTH = 'claude-haiku-4-5';

const mocks = vi.hoisted(() => ({
  available: ['claude-opus-4-8', 'claude-sonnet-5', 'claude-haiku-4-5'],
  auth: { sessionSnapshot: { default_model: null }, isAdmin: false, enabledFeatures: [] as string[] },
  createAutoProject: vi.fn(),
  startAutoProjectRunFromComposer: vi.fn(),
}));

vi.mock('../../contexts/AppConfigContext', () => ({
  useAppConfig: () => ({
    appName: 'Acme',
    availableModelIds: mocks.available,
    getAvailableModelIds: () => mocks.available,
    whenConfigLoaded: Promise.resolve(),
    maxUploadBytes: 1024,
    refreshAppConfig: vi.fn(),
  }),
}));
vi.mock('../../contexts/AuthContext', () => ({ useAuth: () => mocks.auth }));
vi.mock('../../utils/auth', () => ({ checkSession: async () => ({ default_model: null }) }));
vi.mock('../../contexts/ConversationSkillsContext', () => ({
  useConversationSkills: () => ({
    getQueuedSkillsForConversation: () => [],
    setQueuedSkillsForConversation: () => {},
    getLoadedSkillsForConversation: () => [],
    setLoadedSkillsForConversation: () => {},
    markSkillsAsLoaded: () => {},
  }),
}));
vi.mock('../../hooks/useIsMobile', () => ({ useIsMobile: () => false }));
vi.mock('../../hooks/useAutoProjectFolders', () => ({
  useAutoProjectFolders: () => ({ folders: [], loading: false, error: null, refresh: vi.fn() }),
}));
vi.mock('../../api/autoprojectsApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/autoprojectsApi')>()),
  createAutoProject: mocks.createAutoProject,
}));
vi.mock('./autoprojectComposerSend', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./autoprojectComposerSend')>()),
  startAutoProjectRunFromComposer: mocks.startAutoProjectRunFromComposer,
}));

function model(id: string, slot: number, allowPublic = true): AppModelInfo {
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
    public_slot: allowPublic ? slot : null,
    descriptor: '',
    slot_effort: null,
    allow_private: true,
    allow_public: allowPublic,
  };
}

const menuTrigger = () => screen.getByTitle('Choose the model for this conversation');

function pickModel(id: string) {
  fireEvent.click(menuTrigger());
  fireEvent.click(within(screen.getByRole('menu')).getByText(id));
}

async function togglePublic() {
  await act(async () => {
    fireEvent.click(screen.getByRole('checkbox', { name: /Public AutoProject/ }));
  });
}

/** Send, then the create's body and the run's model. */
async function sendAndRead() {
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Survey' } });
  fireEvent.click(screen.getByRole('button', { name: 'Send' }));
  await waitFor(() => expect(mocks.startAutoProjectRunFromComposer).toHaveBeenCalledTimes(1));
  expect(mocks.createAutoProject).toHaveBeenCalledTimes(1);
  return {
    created: mocks.createAutoProject.mock.calls[0][0],
    runModel: mocks.startAutoProjectRunFromComposer.mock.calls[0][1].model,
  };
}

beforeEach(async () => {
  Element.prototype.scrollIntoView = vi.fn();
  setModelCatalog([model(PRIVATE_ONLY, 1, false), model(PUBLIC_DEFAULT, 2), model(BOTH, 3)]);
  setAutoProjectDraft(AUTOPROJECT_DRAFT_KEY, '');
  mocks.createAutoProject.mockReset().mockResolvedValue({ id: 'ap1', title: 'Survey' });
  mocks.startAutoProjectRunFromComposer.mockReset().mockResolvedValue({ conversationId: 'c1', seq: 1 });
  await act(async () => {
    render(
      <MemoryRouter initialEntries={['/autoprojects/new']}>
        <ConversationModelsProvider><NewAutoProjectPage /></ConversationModelsProvider>
      </MemoryRouter>,
    );
  });
});

afterEach(cleanup);

describe('NewAutoProjectPage model pick', () => {
  it('saves a pick made before the tick when it is allowed for public use', async () => {
    pickModel(BOTH);
    await togglePublic();
    expect(menuTrigger().textContent).toContain(BOTH);
    expect(await sendAndRead()).toEqual({
      created: { prompt: 'Survey', public: true, model: BOTH, thinking_effort: null },
      runModel: BOTH,
    });
  });

  it('keeps it after unticking again', async () => {
    pickModel(BOTH);
    await togglePublic();
    await togglePublic();
    expect(menuTrigger().textContent).toContain(BOTH);
    expect((await sendAndRead()).created).toEqual({
      prompt: 'Survey', public: false, model: BOTH, thinking_effort: null,
    });
  });

  it('replaces a pick that is not allowed for public use and saves no default', async () => {
    pickModel(PRIVATE_ONLY);
    await togglePublic();
    expect(menuTrigger().textContent).toContain(PUBLIC_DEFAULT);
    expect(await sendAndRead()).toEqual({
      created: { prompt: 'Survey', public: true },
      runModel: PUBLIC_DEFAULT,
    });
  });
});
