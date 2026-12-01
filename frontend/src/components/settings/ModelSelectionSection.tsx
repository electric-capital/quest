import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { MoreVertical } from 'lucide-react';
import { fetchModelSelection, updateModelSelection } from '../../api/client';
import type {
  ModelSelectionListResponse,
  ModelSelectionRow,
  RetiredModelReason,
  RetiredModelRow,
} from '../../api/types';
import { formatThinkingEffort } from '../../constants/models';
import type { ModelVisibility } from '../../constants/models';
import { useAppConfig } from '../../contexts/AppConfigContext';
import { SaveActions } from './SaveActions';
import type { SaveStatus } from './SaveActions';
import './ServiceCredentialsSection.css';
import './ModelSelectionSection.css';

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

/** The editable part of an active row, keyed by model id in the draft. */
interface Draft {
  slot: number | null;
  publicSlot: number | null;
  descriptor: string;
  // Thinking level the slotted pick is fixed to (null = the model's default).
  slotEffort: string | null;
  allowPrivate: boolean;
  allowPublic: boolean;
}

const UNSET_DRAFT: Draft = {
  slot: null,
  publicSlot: null,
  descriptor: '',
  slotEffort: null,
  allowPrivate: true,
  allowPublic: true,
};

function draftOf(row: ModelSelectionRow): Draft {
  return {
    slot: row.slot,
    publicSlot: row.public_slot,
    descriptor: row.descriptor,
    slotEffort: row.slot_effort,
    allowPrivate: row.allow_private,
    allowPublic: row.allow_public,
  };
}

function sameDraft(a: Draft, b: Draft): boolean {
  return a.slot === b.slot
    && a.publicSlot === b.publicSlot
    && a.descriptor === b.descriptor
    && a.slotEffort === b.slotEffort
    && a.allowPrivate === b.allowPrivate
    && a.allowPublic === b.allowPublic;
}

/** Unified view of any model that can move between active and retired tables. */
interface UnifiedRow {
  id: string;
  wire_id: string;
  display_name: string;
  provider_label: string;
  instance_id: string | null;
  session_compat_group: string | null;
  available: boolean;
  unavailable_reason: 'not_configured' | 'failing' | null;
  thinking_efforts: string[];
  default_thinking_effort: string | null;
  reason: RetiredModelReason;
  can_unretire: boolean;
  in_use: boolean;
}

function unifiedFromActive(row: ModelSelectionRow): UnifiedRow {
  return {
    id: row.id,
    wire_id: row.wire_id,
    display_name: row.display_name,
    provider_label: row.provider_label,
    instance_id: row.instance_id,
    session_compat_group: row.session_compat_group,
    available: row.available,
    unavailable_reason: row.unavailable_reason,
    thinking_efforts: row.thinking_efforts,
    default_thinking_effort: row.default_thinking_effort,
    reason: 'retired',
    can_unretire: true,
    in_use: false,
  };
}

function unifiedFromRetired(row: RetiredModelRow): UnifiedRow {
  return {
    id: row.id,
    wire_id: row.wire_id,
    display_name: row.display_name,
    provider_label: row.provider_label,
    instance_id: row.instance_id,
    session_compat_group: row.session_compat_group,
    available: false,
    unavailable_reason: null,
    thinking_efforts: [],
    default_thinking_effort: null,
    reason: row.reason,
    can_unretire: row.can_unretire,
    in_use: row.in_use,
  };
}

const REASON_LABELS: Partial<Record<RetiredModelReason, string>> = {
  discontinued: 'Discontinued',
  deprecated: 'Deprecated',
  disabled: 'Disabled',
  removed: 'Removed',
};

/** Sublabel of a slotted pick in the previews: the model name under a
 *  descriptor, with the fixed thinking level after it when one is set. */
function previewSub(row: UnifiedRow, draft: Draft): string | undefined {
  const level = draft.slotEffort ? formatThinkingEffort(draft.slotEffort) : null;
  if (draft.descriptor) return level ? `${row.display_name} · ${level}` : row.display_name;
  return level ? `${level} thinking` : undefined;
}

function slotOf(draft: Draft, visibility: ModelVisibility): number | null {
  return visibility === 'public' ? draft.publicSlot : draft.slot;
}

function allowedIn(draft: Draft, visibility: ModelVisibility): boolean {
  return visibility === 'public' ? draft.allowPublic : draft.allowPrivate;
}

const UNAVAILABLE_LABELS: Record<NonNullable<ModelSelectionRow['unavailable_reason']>, string> = {
  not_configured: 'Not configured',
  failing: 'Failing health check',
};

function sameRetiredMap(
  a: Record<string, string | null>,
  b: Record<string, string | null>,
): boolean {
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  return keysA.every((k) => Object.prototype.hasOwnProperty.call(b, k) && a[k] === b[k]);
}

/**
 * Static rendering of the composer's model menu for one visibility as the
 * draft would show it: the models slotted in that menu in slot order
 * (descriptor over model name, or the bare name when the descriptor is
 * empty) above the "All models" row. Reuses the real menu's class names
 * from ChatPanel.css so the preview is faithful; the wrapper undoes the
 * popover positioning.
 */
function ModelMenuPreview({
  title,
  visibility,
  rows,
  drafts,
}: {
  title: string;
  visibility: ModelVisibility;
  rows: UnifiedRow[];
  drafts: Record<string, Draft>;
}) {
  const picks = rows
    .filter((row) => drafts[row.id] && slotOf(drafts[row.id], visibility) !== null)
    .sort((a, b) => (slotOf(drafts[a.id], visibility) as number) - (slotOf(drafts[b.id], visibility) as number));
  return (
    <div className="model-selection-preview" aria-label={`${title} preview`}>
      <h5 className="model-selection-side-title">{title}</h5>
      <div className="model-menu" role="presentation">
        {picks.map((row) => {
          const draft = drafts[row.id];
          return (
            <div
              key={row.id}
              className={`model-menu-item${row.available ? '' : ' model-selection-preview-unavailable'}`}
              title={row.available ? undefined : `Hidden from users right now: ${UNAVAILABLE_LABELS[row.unavailable_reason ?? 'not_configured']}`}
            >
              <span className="model-menu-item-text">
                <span className="model-menu-item-label">{draft.descriptor || row.display_name}</span>
                {previewSub(row, draft) && <span className="model-menu-item-sub">{previewSub(row, draft)}</span>}
              </span>
            </div>
          );
        })}
        {picks.length > 0 && <div className="model-menu-divider" />}
        <div className="model-menu-item">
          <span className="model-menu-item-text">
            <span className="model-menu-item-label">All models</span>
          </span>
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <polyline points="9 18 15 12 9 6"></polyline>
          </svg>
        </div>
      </div>
      {picks.length === 0 && (
        <p className="model-selection-preview-note">
          No model has a slot — the menu opens straight onto "All models".
        </p>
      )}
    </div>
  );
}

/** Three-dot row actions menu (Retire). */
function RowActionsMenu({
  modelName,
  disabled,
  onRetire,
}: {
  modelName: string;
  disabled: boolean;
  onRetire: () => void;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointer = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', onPointer);
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('mousedown', onPointer);
      document.removeEventListener('keydown', onKey, true);
    };
  }, [open]);

  return (
    <div className="model-selection-kebab" ref={ref}>
      <button
        type="button"
        className="model-selection-kebab-btn"
        aria-label={`Actions for ${modelName}`}
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => setOpen((v) => !v)}
      >
        <MoreVertical size={15} />
      </button>
      {open && (
        <div className="model-selection-kebab-menu" role="menu">
          <button
            type="button"
            className="model-selection-kebab-item"
            role="menuitem"
            onClick={() => {
              setOpen(false);
              onRetire();
            }}
          >
            Retire
          </button>
        </div>
      )}
    </div>
  );
}

/**
 * Admin-only table of every active model (one row each) with the per-model
 * selection settings persisted server-side in data/model_selection.json,
 * plus a Retired models section below where retired or in-use discontinued
 * models can be mapped to an API session-state compatible replacement.
 * Edits accumulate in a draft and are saved as one full replacement; the
 * previews render the draft.
 */
export function ModelSelectionSection() {
  const { refreshAppConfig } = useAppConfig();
  const [data, setData] = useState<ModelSelectionListResponse | null>(null);
  const [loadError, setLoadError] = useState('');
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [retiredMap, setRetiredMap] = useState<Record<string, string | null>>({});
  const [saveStatus, setSaveStatus] = useState<SaveStatus>('idle');
  const [saveError, setSaveError] = useState('');
  const statusTimeoutRef = useRef<number | null>(null);

  const applyResponse = useCallback((response: ModelSelectionListResponse) => {
    setData(response);
    const nextDrafts: Record<string, Draft> = {};
    for (const row of response.models) {
      nextDrafts[row.id] = draftOf(row);
    }
    for (const row of response.retired ?? []) {
      if (row.can_unretire && !nextDrafts[row.id]) {
        nextDrafts[row.id] = { ...UNSET_DRAFT };
      }
    }
    setDrafts(nextDrafts);
    setRetiredMap(
      Object.fromEntries((response.retired ?? []).map((row) => [row.id, row.replacement])),
    );
  }, []);

  useEffect(() => {
    const load = async () => {
      try {
        applyResponse(await fetchModelSelection());
      } catch (error) {
        console.error('Failed to load model selection:', error);
        setLoadError(errorMessage(error, 'Failed to load'));
      }
    };
    load();
    return () => {
      if (statusTimeoutRef.current) clearTimeout(statusTimeoutRef.current);
    };
  }, [applyResponse]);

  // All rows from the latest server response (active first, then retired),
  // preserving provider ordering so moving a row between tables stays stable.
  const allRows = useMemo<UnifiedRow[]>(() => {
    if (!data) return [];
    const seen = new Set<string>();
    const out: UnifiedRow[] = [];
    for (const row of data.models) {
      seen.add(row.id);
      out.push(unifiedFromActive(row));
    }
    for (const row of data.retired ?? []) {
      if (!seen.has(row.id)) {
        seen.add(row.id);
        out.push(unifiedFromRetired(row));
      }
    }
    return out;
  }, [data]);

  const activeRows = useMemo(
    () => allRows.filter((row) => !Object.prototype.hasOwnProperty.call(retiredMap, row.id)),
    [allRows, retiredMap],
  );

  const retiredRows = useMemo(
    () => allRows.filter((row) => Object.prototype.hasOwnProperty.call(retiredMap, row.id)),
    [allRows, retiredMap],
  );

  const initialRetiredMap = useMemo(
    () => Object.fromEntries((data?.retired ?? []).map((row) => [row.id, row.replacement])),
    [data],
  );

  const dirty = useMemo(() => {
    if (data === null) return false;
    if (!sameRetiredMap(retiredMap, initialRetiredMap)) return true;
    return data.models.some((row) => {
      const current = drafts[row.id];
      return current !== undefined && !sameDraft(current, draftOf(row));
    });
  }, [data, drafts, retiredMap, initialRetiredMap]);

  // Slots are unique per menu: giving a model a slot another model holds
  // swaps the two (the other model takes this one's previous slot, possibly
  // none), so nothing silently drops out of the top level.
  const setSlot = useCallback((modelId: string, visibility: ModelVisibility, slot: number | null) => {
    const field = visibility === 'public' ? 'publicSlot' : 'slot';
    setDrafts((prev) => {
      const current = prev[modelId] ?? UNSET_DRAFT;
      const previous = current[field];
      const next = { ...prev, [modelId]: { ...current, [field]: slot } };
      if (slot !== null) {
        const holder = Object.keys(prev).find(
          (id) => id !== modelId && !Object.prototype.hasOwnProperty.call(retiredMap, id) && prev[id][field] === slot,
        );
        if (holder) next[holder] = { ...prev[holder], [field]: previous };
      }
      return next;
    });
  }, [retiredMap]);

  const setDescriptor = useCallback((modelId: string, descriptor: string) => {
    setDrafts((prev) => ({ ...prev, [modelId]: { ...(prev[modelId] ?? UNSET_DRAFT), descriptor } }));
  }, []);

  const setSlotEffort = useCallback((modelId: string, slotEffort: string | null) => {
    setDrafts((prev) => ({ ...prev, [modelId]: { ...(prev[modelId] ?? UNSET_DRAFT), slotEffort } }));
  }, []);

  // Unticking a visibility also vacates that menu's slot (the server would
  // clear it anyway); re-ticking does not restore it.
  const setAllowed = useCallback((modelId: string, visibility: ModelVisibility, allowed: boolean) => {
    setDrafts((prev) => {
      const current = prev[modelId] ?? UNSET_DRAFT;
      const patch: Partial<Draft> = visibility === 'public'
        ? { allowPublic: allowed, publicSlot: allowed ? current.publicSlot : null }
        : { allowPrivate: allowed, slot: allowed ? current.slot : null };
      return { ...prev, [modelId]: { ...current, ...patch } };
    });
  }, []);

  const handleRetire = useCallback((modelId: string) => {
    // Clear top-level slots when retiring so the menu previews update immediately.
    setDrafts((prev) => {
      const current = prev[modelId];
      if (!current) return prev;
      return { ...prev, [modelId]: { ...current, slot: null, publicSlot: null } };
    });
    // Move into the retired map and clear any existing retired entry that had
    // pointed at this model as its replacement.
    setRetiredMap((prev) => {
      const next: Record<string, string | null> = {};
      for (const [id, repl] of Object.entries(prev)) {
        next[id] = repl === modelId ? null : repl;
      }
      next[modelId] = null;
      return next;
    });
  }, []);

  const handleUnretire = useCallback((modelId: string) => {
    setRetiredMap((prev) => {
      const next = { ...prev };
      delete next[modelId];
      return next;
    });
    setDrafts((prev) => (prev[modelId] ? prev : { ...prev, [modelId]: { ...UNSET_DRAFT } }));
  }, []);

  const setReplacement = useCallback((modelId: string, replacement: string | null) => {
    setRetiredMap((prev) => ({ ...prev, [modelId]: replacement }));
  }, []);

  const handleDiscard = useCallback(() => {
    if (data) applyResponse(data);
    setSaveError('');
    setSaveStatus('idle');
  }, [data, applyResponse]);

  const handleSave = useCallback(async () => {
    if (!data) return;
    setSaveStatus('saving');
    setSaveError('');
    try {
      const response = await updateModelSelection({
        models: activeRows.map((row) => {
          const draft = drafts[row.id] ?? UNSET_DRAFT;
          return {
            id: row.id,
            slot: draft.slot,
            public_slot: draft.publicSlot,
            descriptor: draft.descriptor.trim(),
            slot_effort: draft.slotEffort,
            allow_private: draft.allowPrivate,
            allow_public: draft.allowPublic,
          };
        }),
        retired: retiredRows.map((row) => ({
          id: row.id,
          replacement: retiredMap[row.id] ?? null,
        })),
      });
      applyResponse(response);
      setSaveStatus('saved');
      // The composer menu in this tab reads the module-level catalog fed by
      // GET /app/api/config; re-fetch so the change shows without a reload.
      void refreshAppConfig();
      if (statusTimeoutRef.current) clearTimeout(statusTimeoutRef.current);
      statusTimeoutRef.current = window.setTimeout(() => setSaveStatus('idle'), 2000);
    } catch (error) {
      console.error('Failed to save model selection:', error);
      setSaveStatus('error');
      setSaveError(errorMessage(error, 'Failed to save'));
      if (statusTimeoutRef.current) clearTimeout(statusTimeoutRef.current);
      statusTimeoutRef.current = window.setTimeout(() => setSaveStatus('idle'), 4000);
    }
  }, [data, activeRows, retiredRows, drafts, retiredMap, applyResponse, refreshAppConfig]);

  // Active rows grouped by provider label, preserving server order (Vertex
  // families first, then each instance's models).
  const groups = useMemo(() => {
    const out: { label: string; rows: UnifiedRow[] }[] = [];
    for (const row of activeRows) {
      const last = out[out.length - 1];
      if (last && last.label === row.provider_label) last.rows.push(row);
      else out.push({ label: row.provider_label, rows: [row] });
    }
    return out;
  }, [activeRows]);

  const slotOptions = data ? Array.from({ length: data.max_slots }, (_, i) => i + 1) : [];
  const columnCount = 8;

  return (
    <div className="settings-section">
      <h3>Model Selection</h3>
      <p className="settings-description">
        How the enabled models are offered to users. Pin up to {data?.max_slots ?? 5} models
        to the top level of the composer's model menu with a descriptor of your choice
        (everything else stays under "All models"), each fixed to a thinking level of the
        model where it offers one; under "All models" users pick the level themselves.
        Public-project conversations get their own top level, and each model can be allowed
        or blocked for private and for public conversations. Models newly added to a
        provider configuration start out blocked for private conversations — tick "Allowed"
        here to open them up. Retire older models from the row menu to hide them and route
        revived conversations and routines onto a compatible replacement. Applies to all users.
        Admin only.
      </p>
      {loadError ? (
        <div className="svc-cred-load-error">{loadError}</div>
      ) : data === null ? (
        <div className="settings-loading">Loading...</div>
      ) : (
        <div className="model-selection-layout">
          <div className="model-selection-main">
            <table className="model-selection-table">
              <thead>
                <tr className="model-selection-header-groups">
                  <th className="model-selection-col-model" rowSpan={2}>Model</th>
                  <th className="model-selection-col-descriptor" rowSpan={2} title="Label shown for the model in the top level of either menu">Descriptor</th>
                  <th className="model-selection-col-effort" rowSpan={2} title="Thinking level the slotted pick runs at (models without levels have no choice)">Thinking</th>
                  <th colSpan={2} className="model-selection-header-group" title="Standalone and project conversations, routines, Slack and API runs">Private conversations</th>
                  <th colSpan={2} className="model-selection-header-group" title="Public-project conversations (internet-enabled sandbox)">Public conversations</th>
                  <th className="model-selection-col-actions" rowSpan={2} aria-label="Actions" />
                </tr>
                <tr>
                  <th className="model-selection-col-slot" title="Position in the top level of the private menu">Slot</th>
                  <th className="model-selection-col-check" title="May be used in private conversations">Allowed</th>
                  <th className="model-selection-col-slot" title="Position in the top level of the public menu">Slot</th>
                  <th className="model-selection-col-check" title="May be used in public-project conversations">Allowed</th>
                </tr>
              </thead>
              <tbody>
                {groups.map((group) => (
                  <GroupRows
                    key={group.label}
                    label={group.label}
                    rows={group.rows}
                    drafts={drafts}
                    columnCount={columnCount}
                    slotOptions={slotOptions}
                    maxDescriptorLength={data.max_descriptor_length}
                    busy={saveStatus === 'saving'}
                    onSlot={setSlot}
                    onDescriptor={setDescriptor}
                    onSlotEffort={setSlotEffort}
                    onAllowed={setAllowed}
                    onRetire={handleRetire}
                  />
                ))}
              </tbody>
            </table>
            <p className="model-selection-note">
              A dot after a model's name means it is currently hidden from users — its
              provider is not configured (grey) or failing its health check (red); fix that
              in Inference Providers. Unticking Allowed also stops existing conversations of
              that kind from continuing on the model until they switch.
            </p>
            {retiredRows.length > 0 && (
              <div className="model-selection-retired" aria-label="Retired models">
                <h4 className="model-selection-retired-heading">Retired models</h4>
                <p className="model-selection-retired-desc">
                  Retired models are hidden from pickers. Choose an API session-state
                  compatible replacement to automatically continue revived conversations,
                  routines, and defaults.
                </p>
                <table className="model-selection-retired-table">
                  <thead>
                    <tr>
                      <th className="model-selection-retired-col-model">Model</th>
                      <th className="model-selection-retired-col-replacement">Replacement model</th>
                      <th className="model-selection-retired-col-actions" aria-label="Actions" />
                    </tr>
                  </thead>
                  <tbody>
                    {retiredRows.map((row) => {
                      const compatible = row.session_compat_group === null
                        ? []
                        : activeRows.filter(
                            (m) => m.session_compat_group === row.session_compat_group,
                          );
                      const distinctProviders = new Set(compatible.map((m) => m.provider_label)).size;
                      const currentReplacement = retiredMap[row.id] ?? '';
                      const reasonLabel = REASON_LABELS[row.reason];
                      return (
                        <tr key={row.id} className="model-selection-retired-row">
                          <td className="model-selection-retired-col-model">
                            <div className="model-selection-model-name">
                              <span className="model-selection-model-name-text">{row.display_name}</span>
                              {reasonLabel && (
                                <span className="model-selection-retired-badge">{reasonLabel}</span>
                              )}
                              {row.in_use && (
                                <span
                                  className="model-selection-retired-badge in-use"
                                  title="Referenced by existing conversations, routines, AutoProjects, or defaults"
                                >
                                  In use
                                </span>
                              )}
                            </div>
                            <div className="model-selection-model-id" title={row.id}>
                              {row.wire_id}
                              {row.provider_label ? ` · ${row.provider_label}` : ''}
                            </div>
                          </td>
                          <td className="model-selection-retired-col-replacement">
                            <select
                              className="model-selection-slot-select"
                              value={currentReplacement}
                              disabled={saveStatus === 'saving' || compatible.length === 0}
                              aria-label={`Replacement model for ${row.display_name}`}
                              title={
                                compatible.length === 0
                                  ? 'No active models are API session-state compatible with this model'
                                  : undefined
                              }
                              onChange={(e) => setReplacement(row.id, e.target.value || null)}
                            >
                              {compatible.length === 0 ? (
                                <option value="">No compatible active models</option>
                              ) : (
                                <>
                                  <option value="">None (no automatic replacement)</option>
                                  {compatible.map((candidate) => (
                                    <option key={candidate.id} value={candidate.id}>
                                      {candidate.display_name}
                                      {distinctProviders > 1 ? ` (${candidate.provider_label})` : ''}
                                      {!candidate.available ? ' (unavailable)' : ''}
                                    </option>
                                  ))}
                                </>
                              )}
                            </select>
                          </td>
                          <td className="model-selection-retired-col-actions">
                            {row.can_unretire && (
                              <button
                                type="button"
                                className="model-selection-restore-btn"
                                disabled={saveStatus === 'saving'}
                                title="Move back to active models"
                                onClick={() => handleUnretire(row.id)}
                              >
                                Restore
                              </button>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
            <div className="model-selection-actions">
              <SaveActions
                saveStatus={saveStatus}
                saveError={saveError}
                disabled={!dirty}
                onSave={handleSave}
              />
              {dirty && saveStatus !== 'saving' && (
                <button type="button" className="model-selection-discard-btn" onClick={handleDiscard}>
                  Discard changes
                </button>
              )}
            </div>
          </div>
          <aside className="model-selection-side">
            <ModelMenuPreview
              title={`Private menu${dirty ? ' (unsaved)' : ''}`}
              visibility="private"
              rows={activeRows}
              drafts={drafts}
            />
            <ModelMenuPreview
              title={`Public menu${dirty ? ' (unsaved)' : ''}`}
              visibility="public"
              rows={activeRows}
              drafts={drafts}
            />
          </aside>
        </div>
      )}
    </div>
  );
}

function SlotSelect({
  row,
  visibility,
  value,
  disabled,
  slotOptions,
  onChange,
}: {
  row: UnifiedRow;
  visibility: ModelVisibility;
  value: number | null;
  disabled: boolean;
  slotOptions: number[];
  onChange: (slot: number | null) => void;
}) {
  return (
    <select
      className="model-selection-slot-select"
      value={value ?? ''}
      disabled={disabled}
      aria-label={`${visibility === 'public' ? 'Public' : 'Private'} top-level slot for ${row.display_name}`}
      onChange={(e) => onChange(e.target.value === '' ? null : Number(e.target.value))}
    >
      <option value="">—</option>
      {slotOptions.map((n) => (
        <option key={n} value={n}>{n}</option>
      ))}
    </select>
  );
}

function GroupRows({
  label,
  rows,
  drafts,
  columnCount,
  slotOptions,
  maxDescriptorLength,
  busy,
  onSlot,
  onDescriptor,
  onSlotEffort,
  onAllowed,
  onRetire,
}: {
  label: string;
  rows: UnifiedRow[];
  drafts: Record<string, Draft>;
  columnCount: number;
  slotOptions: number[];
  maxDescriptorLength: number;
  busy: boolean;
  onSlot: (modelId: string, visibility: ModelVisibility, slot: number | null) => void;
  onDescriptor: (modelId: string, descriptor: string) => void;
  onSlotEffort: (modelId: string, slotEffort: string | null) => void;
  onAllowed: (modelId: string, visibility: ModelVisibility, allowed: boolean) => void;
  onRetire: (modelId: string) => void;
}) {
  return (
    <>
      <tr className="model-selection-group-row">
        <th colSpan={columnCount} scope="rowgroup">{label}</th>
      </tr>
      {rows.map((row) => {
        const draft = drafts[row.id] ?? UNSET_DRAFT;
        const slotted = draft.slot !== null || draft.publicSlot !== null;
        const modelCell = (
          <td className="model-selection-col-model">
            <div className="model-selection-model-name">
              <span className="model-selection-model-name-text">{row.display_name}</span>
              {!row.available && row.unavailable_reason && (
                <span
                  className={`model-selection-status-dot ${row.unavailable_reason}`}
                  role="img"
                  aria-label={UNAVAILABLE_LABELS[row.unavailable_reason]}
                  title={`${UNAVAILABLE_LABELS[row.unavailable_reason]} — hidden from users until the provider works (see Inference Providers)`}
                />
              )}
            </div>
            <div className="model-selection-model-id" title={row.id}>{row.wire_id}</div>
          </td>
        );
        const descriptorCell = (
          <td className="model-selection-col-descriptor">
            <input
              type="text"
              className="svc-cred-input model-selection-descriptor-input"
              value={draft.descriptor}
              maxLength={maxDescriptorLength}
              disabled={busy}
              placeholder={slotted ? 'e.g. Smart ($$$)' : 'Shown when slotted'}
              aria-label={`Descriptor for ${row.display_name}`}
              onChange={(e) => onDescriptor(row.id, e.target.value)}
            />
          </td>
        );
        // Models without thinking levels get a disabled "—": there is
        // nothing to fix the pick to.
        const effortCell = (
          <td className="model-selection-col-effort">
            <select
              className="model-selection-slot-select"
              value={draft.slotEffort ?? ''}
              disabled={busy || row.thinking_efforts.length === 0}
              aria-label={`Thinking level for ${row.display_name}`}
              title={row.thinking_efforts.length === 0 ? 'This model has no thinking levels' : undefined}
              onChange={(e) => onSlotEffort(row.id, e.target.value === '' ? null : e.target.value)}
            >
              <option value="">{row.thinking_efforts.length === 0 ? '—' : 'Default'}</option>
              {row.thinking_efforts.map((effort) => (
                <option key={effort} value={effort}>
                  {formatThinkingEffort(effort)}{effort === row.default_thinking_effort ? ' (default)' : ''}
                </option>
              ))}
            </select>
          </td>
        );
        const slotCell = (visibility: ModelVisibility) => (
          <td className="model-selection-col-slot">
            <SlotSelect
              row={row}
              visibility={visibility}
              value={slotOf(draft, visibility)}
              disabled={busy || !allowedIn(draft, visibility)}
              slotOptions={slotOptions}
              onChange={(slot) => onSlot(row.id, visibility, slot)}
            />
          </td>
        );
        const allowedCell = (visibility: ModelVisibility) => (
          <td className="model-selection-col-check">
            <input
              type="checkbox"
              checked={allowedIn(draft, visibility)}
              disabled={busy}
              aria-label={`Allow ${row.display_name} in ${visibility} conversations`}
              onChange={(e) => onAllowed(row.id, visibility, e.target.checked)}
            />
          </td>
        );
        const actionsCell = (
          <td className="model-selection-col-actions">
            <RowActionsMenu
              modelName={row.display_name}
              disabled={busy}
              onRetire={() => onRetire(row.id)}
            />
          </td>
        );
        return (
          <tr key={row.id} className={`model-selection-row${row.available ? '' : ' unavailable'}`}>
            {modelCell}
            {descriptorCell}
            {effortCell}
            {slotCell('private')}
            {allowedCell('private')}
            {slotCell('public')}
            {allowedCell('public')}
            {actionsCell}
          </tr>
        );
      })}
    </>
  );
}
