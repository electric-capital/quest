/**
 * Project Settings > Project Access: which of the user's public projects this
 * private project's conversations may read Quest Docs and Quest Tables from
 * (read-only; one grant covers both, stored as the project's doc sources via
 * GET/PUT /projects/{id}/doc-sources). The candidate list is the user's own
 * public projects from ProjectsContext (archived ones included, flagged);
 * the saved list is a full replacement.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  fetchProjectDocSources,
  updateProjectDocSources,
  ApiClientError,
} from '../api/client';
import { useProjects } from '../contexts/ProjectsContext';
import { useSaveStatus } from '../hooks/useSaveStatus';
import { SettingsSaveGutter } from './settings/SettingsSaveGutter';

interface ProjectDocSourcesSectionProps {
  projectId: string;
}

function sameSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const set = new Set(a);
  return b.every((id) => set.has(id));
}

export function ProjectDocSourcesSection({
  projectId,
}: ProjectDocSourcesSectionProps) {
  const { projects } = useProjects();
  const [saved, setSaved] = useState<string[] | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  // Sources the server reports that are not in the context's project list
  // (e.g. the public_projects gate closed since): shown by id so the user
  // can still clear them.
  const [unknownSources, setUnknownSources] = useState<{ id: string; name: string }[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const { saveStatus, saveError, runSave, resetSaveStatus } = useSaveStatus();

  const candidates = useMemo(
    () => projects.filter((p) => p.public && p.id !== projectId),
    [projects, projectId],
  );

  useEffect(() => {
    let cancelled = false;
    setSaved(null);
    setLoadError(null);
    resetSaveStatus();
    fetchProjectDocSources(projectId)
      .then((res) => {
        if (cancelled) return;
        const ids = res.sources.map((s) => s.id);
        setSaved(ids);
        setSelected(ids);
        const known = new Set(projects.map((p) => p.id));
        setUnknownSources(res.sources.filter((s) => !known.has(s.id)).map((s) => ({ id: s.id, name: s.name })));
      })
      .catch((err) => {
        if (cancelled) return;
        setLoadError(err instanceof ApiClientError ? err.message : 'Failed to load project access');
        setSaved([]);
      });
    return () => {
      cancelled = true;
    };
    // The candidate list only labels rows; re-fetching on every project
    // list refresh would discard unsaved checkbox changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  const toggle = useCallback((id: string, checked: boolean) => {
    resetSaveStatus();
    setSelected((prev) => (checked ? [...prev.filter((x) => x !== id), id] : prev.filter((x) => x !== id)));
  }, [resetSaveStatus]);

  const handleDiscard = useCallback(() => {
    if (saved === null) return;
    setSelected(saved);
    resetSaveStatus();
  }, [saved, resetSaveStatus]);

  const handleSave = useCallback(async () => {
    await runSave(async () => {
      const res = await updateProjectDocSources(projectId, selected);
      const ids = res.sources.map((s) => s.id);
      setSaved(ids);
      setSelected(ids);
      const known = new Set(projects.map((p) => p.id));
      setUnknownSources(res.sources.filter((s) => !known.has(s.id)).map((s) => ({ id: s.id, name: s.name })));
    }, 'Failed to save project access:');
  }, [projectId, selected, projects, runSave]);

  const dirty = saved !== null && !sameSet(saved, selected);
  const isSaving = saveStatus === 'saving';
  const hasChoices = candidates.length > 0 || unknownSources.length > 0;

  return (
    <div className="project-doc-sources">
      <h3>Project Access</h3>
      <p className="project-doc-sources-intro">
        Let conversations in this project read the Quest Docs and Quest Tables
        of your public projects. One setting covers both. Access is read-only:
        conversations here can look things up in those docs and tables but
        never change them, and public projects never see this project's docs
        or tables.
      </p>
      {loadError && <div className="project-settings-error">{loadError}</div>}
      {saved === null && !loadError ? (
        <div className="project-settings-loading">Loading project access...</div>
      ) : !hasChoices ? (
        <div className="project-doc-sources-empty">
          You have no public projects. Create one to give this project access to its docs and tables.
        </div>
      ) : (
        <div className="project-doc-sources-list" role="group" aria-label="Public projects">
          {candidates.map((p) => (
            <label key={p.id} className="project-doc-source-row">
              <input
                type="checkbox"
                checked={selected.includes(p.id)}
                disabled={isSaving}
                onChange={(e) => toggle(p.id, e.target.checked)}
              />
              <span className="project-doc-source-name">{p.name}</span>
              {p.archived && <span className="project-doc-source-chip">Archived</span>}
            </label>
          ))}
          {unknownSources.map((s) => (
            <label key={s.id} className="project-doc-source-row">
              <input
                type="checkbox"
                checked={selected.includes(s.id)}
                disabled={isSaving}
                onChange={(e) => toggle(s.id, e.target.checked)}
              />
              <span className="project-doc-source-name">{s.name}</span>
              <span className="project-doc-source-chip">Not available</span>
            </label>
          ))}
        </div>
      )}
      {saved !== null && hasChoices && (
        <SettingsSaveGutter
          dirty={dirty}
          saveStatus={saveStatus}
          saveError={saveError}
          onSave={handleSave}
          onDiscard={handleDiscard}
        />
      )}
    </div>
  );
}
