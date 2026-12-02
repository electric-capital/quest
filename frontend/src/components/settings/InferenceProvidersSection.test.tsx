import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type {
  InferenceInstanceStatus,
  InferenceInstanceUpdate,
  InferenceProvidersListResponse,
} from '../../api/types';
import { InferenceProvidersSection } from './InferenceProvidersSection';

const mocks = vi.hoisted(() => ({
  fetchInferenceProviders: vi.fn<() => Promise<InferenceProvidersListResponse>>(),
  updateInferenceInstance: vi.fn<
    (instanceId: string, body: InferenceInstanceUpdate) => Promise<InferenceInstanceStatus>
  >(),
  refreshAppConfig: vi.fn(),
}));

vi.mock('../../api/client', () => ({
  fetchInferenceProviders: () => mocks.fetchInferenceProviders(),
  updateInferenceInstance: (id: string, body: InferenceInstanceUpdate) =>
    mocks.updateInferenceInstance(id, body),
  updateVertexModels: vi.fn(),
  createInferenceInstance: vi.fn(),
  deleteInferenceInstance: vi.fn(),
  searchInstanceCatalog: vi.fn().mockResolvedValue({ models: [], error: null }),
  searchOpenRouterCatalog: vi.fn().mockResolvedValue({ models: [], fetched_at: null, stale: false, error: null }),
  testInferenceModel: vi.fn(),
}));

vi.mock('../../contexts/AppConfigContext', () => ({
  useAppConfig: () => ({ refreshAppConfig: mocks.refreshAppConfig }),
}));

function sampleResponse(): InferenceProvidersListResponse {
  return {
    vertex: {
      provider: 'vertex',
      label: 'Vertex AI',
      kind: 'detected',
      configured: true,
      detail: {
        credentials: {
          source: 'env',
          key_path: '/tmp/creds.json',
          service_account_email: 'svc@proj.iam.gserviceaccount.com',
          project_id: 'proj',
          problem: null,
        },
        anthropic: {
          configured: true,
          vertex_project_id: 'proj',
          vertex_region: 'us-east5',
          project_source: 'env',
        },
        gemini_vertex: {
          configured: true,
          vertex_project_id: 'proj',
          vertex_region: 'global',
          project_source: 'env',
        },
        configured: true,
      },
      models: [
        {
          id: 'claude-sonnet-5',
          wire_id: 'claude-sonnet-5',
          display_name: 'Claude Sonnet 5',
          family: 'anthropic',
          enabled: true,
          max_input_tokens: 200000,
          discontinued_on: null,
          tee: null,
          status: { ok: true, error: null, checked_at: '2026-12-01T00:00:00Z' },
        },
      ],
    },
    instances: [
      {
        id: 'bedrock',
        kind: 'bedrock',
        kind_label: 'Amazon Bedrock',
        label: 'Amazon Bedrock',
        configured: true,
        source: 'store',
        credentials: { api_key_set: true },
        hint: 'ABSK...',
        key_required: true,
        base_url: null,
        api_type: null,
        region: 'us-east-1',
        project_id: null,
        models: [
          {
            id: 'bedrock:global.moonshotai.kimi-k3.1',
            wire_id: 'global.moonshotai.kimi-k3.1',
            display_name: 'Kimi K3.1',
            family: null,
            enabled: true,
            max_input_tokens: 128000,
            discontinued_on: null,
            tee: null,
            status: { ok: true, error: null, checked_at: '2026-12-01T00:00:00Z' },
          },
          {
            id: 'bedrock:us.zai.glm-5.3',
            wire_id: 'us.zai.glm-5.3',
            display_name: 'GLM 5.3',
            family: null,
            enabled: false,
            max_input_tokens: 128000,
            discontinued_on: null,
            tee: null,
            status: null,
          },
        ],
      },
      {
        id: 'local',
        kind: 'local',
        kind_label: 'Self-hosted',
        label: 'Ollama box',
        configured: true,
        source: null,
        credentials: { api_key_set: false },
        hint: '',
        key_required: false,
        base_url: 'http://192.168.1.20:11434',
        api_type: 'ollama',
        region: null,
        project_id: null,
        models: [
          {
            id: 'local:qwen2.5:7b',
            wire_id: 'qwen2.5:7b',
            display_name: 'Qwen2.5 7b',
            family: null,
            enabled: true,
            max_input_tokens: 32768,
            discontinued_on: null,
            tee: null,
            status: null,
          },
        ],
      },
    ],
    kinds: [
      { kind: 'bedrock', label: 'Amazon Bedrock', endpoint: false, catalog: 'bedrock', hint: 'ABSK...', key_required: true },
      { kind: 'local', label: 'Self-hosted', endpoint: true, catalog: 'server', hint: '', key_required: false },
    ],
    api_types: [
      { id: 'ollama', label: 'Ollama (native)', description: 'Native Ollama API' },
    ],
  };
}

describe('InferenceProvidersSection inline model name editing', () => {
  beforeEach(() => {
    mocks.fetchInferenceProviders.mockReset();
    mocks.updateInferenceInstance.mockReset();
    mocks.refreshAppConfig.mockReset();
  });

  afterEach(() => {
    cleanup();
  });

  it('edits Bedrock display names inline on blur/Enter, reverts on Escape/empty, and keeps Vertex read-only', async () => {
    const data = sampleResponse();
    mocks.fetchInferenceProviders.mockResolvedValue(data);
    mocks.updateInferenceInstance.mockImplementation(async (_id, body) => ({
      ...data.instances[0],
      models: data.instances[0].models.map((m) => {
        const patch = body.models?.find((entry) => entry.id === m.wire_id);
        return patch?.name ? { ...m, display_name: patch.name } : m;
      }),
    }));

    render(<InferenceProvidersSection />);

    // Vertex rows stay read-only (no display-name input)
    await screen.findByText('Claude Sonnet 5');
    expect(screen.queryByLabelText('Display name for claude-sonnet-5')).toBeNull();

    // Bedrock rows render editable inline name inputs (and no context-window input)
    const kimiInput = screen.getByLabelText('Display name for global.moonshotai.kimi-k3.1') as HTMLInputElement;
    expect(kimiInput.value).toBe('Kimi K3.1');
    expect(screen.queryByLabelText('Context window in tokens for global.moonshotai.kimi-k3.1')).toBeNull();

    // Escape reverts without saving
    fireEvent.change(kimiInput, { target: { value: 'Accidental Edit' } });
    fireEvent.keyDown(kimiInput, { key: 'Escape' });
    fireEvent.blur(kimiInput);
    expect(kimiInput.value).toBe('Kimi K3.1');
    expect(mocks.updateInferenceInstance).not.toHaveBeenCalled();

    // Empty input reverts without saving
    fireEvent.change(kimiInput, { target: { value: '   ' } });
    fireEvent.blur(kimiInput);
    expect(kimiInput.value).toBe('Kimi K3.1');
    expect(mocks.updateInferenceInstance).not.toHaveBeenCalled();

    // Committing a new name saves via updateInferenceInstance and refreshes app config
    fireEvent.change(kimiInput, { target: { value: 'Kimi K3.1 Global' } });
    fireEvent.blur(kimiInput);

    await waitFor(() => expect(mocks.updateInferenceInstance).toHaveBeenCalledTimes(1));
    expect(mocks.updateInferenceInstance).toHaveBeenCalledWith('bedrock', {
      models: [
        { id: 'global.moonshotai.kimi-k3.1', enabled: true, name: 'Kimi K3.1 Global' },
        { id: 'us.zai.glm-5.3', enabled: false },
      ],
    });
    expect(mocks.refreshAppConfig).toHaveBeenCalledTimes(1);
    expect((screen.getByLabelText('Display name for global.moonshotai.kimi-k3.1') as HTMLInputElement).value).toBe('Kimi K3.1 Global');
  });

  it('keeps both inline display name and context-window editor on self-hosted instances', async () => {
    const data = sampleResponse();
    mocks.fetchInferenceProviders.mockResolvedValue(data);
    mocks.updateInferenceInstance.mockImplementation(async (_id, body) => ({
      ...data.instances[1],
      models: data.instances[1].models.map((m) => {
        const patch = body.models?.find((entry) => entry.id === m.wire_id);
        return {
          ...m,
          display_name: patch?.name ?? m.display_name,
          max_input_tokens: patch?.context_length ?? m.max_input_tokens,
        };
      }),
    }));

    render(<InferenceProvidersSection />);

    const nameInputs = await screen.findAllByLabelText('Display name for qwen2.5:7b');
    // Only one display-name input (in the main row, not duplicated below)
    expect(nameInputs).toHaveLength(1);

    const ctxInput = screen.getByLabelText('Context window in tokens for qwen2.5:7b') as HTMLInputElement;
    expect(ctxInput.value).toBe('32768');

    fireEvent.change(ctxInput, { target: { value: '65536' } });
    fireEvent.blur(ctxInput);

    await waitFor(() => expect(mocks.updateInferenceInstance).toHaveBeenCalledTimes(1));
    expect(mocks.updateInferenceInstance).toHaveBeenCalledWith('local', {
      models: [{ id: 'qwen2.5:7b', enabled: true, context_length: 65536 }],
    });
  });
});
