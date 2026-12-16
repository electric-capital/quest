/**
 * Project Settings > Project Access: which of the user's public projects and
 * public AutoProjects this private project's conversations may read Quest
 * Docs and Quest Tables from (read-only; one grant covers both, stored as the
 * project's doc sources via GET/PUT /projects/{id}/doc-sources).
 *
 * The candidates are the user's own public projects from ProjectsContext and,
 * while the `autoprojects` feature is on for the user, their public
 * AutoProjects (useAutoProjects); archived ones are included, flagged.
 *
 * Saving replaces the project list in full. The AutoProject list is sent only
 * when it was changed here: with the feature off the server lists no
 * AutoProject sources although some may be stored, so an empty list here is
 * not the user's choice.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { AUTOPROJECTS_FEATURE } from '../api/autoprojectsApi';
import {
  fetchProjectDocSources,
  updateProjectDocSources,
  ApiClientError,
} from '../api/client';
import type { ProjectDocSourcesResponse } from '../api/types';
import { useAuth } from '../contexts/AuthContext';
import { useProjects } from '../contexts/ProjectsContext';
import { useAutoProjects } from '../hooks/useAutoProjects';
import { useSaveStatus } from '../hooks/useSaveStatus';
import { SettingsSaveGutter } from './settings/SettingsSaveGutter';

interface ProjectDocSourcesSectionProps {
  projectId: string;
}

/** The ticked sources, by kind. */
interface Selection {
  projects: string[];
  autoprojects: string[];
}

/** One checkbox row of a group. */
interface SourceRow {
  id: string;
  name: string;
  chip: string | null;
}

const NOTHING: Selection = { projects: [], autoprojects: [] };

function sameSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const set = new Set(a);
  return b.every((id) => set.has(id));
}

function selectionOf(res: ProjectDocSourcesResponse): Selection {
  return {
    projects: res.sources.map((s) => s.id),
    autoprojects: res.autoproject_sources.map((s) => s.id),
  };
}

export function ProjectDocSourcesSection({
  projectId,
}: ProjectDocSourcesSectionProps) {
  const { projects } = useProjects();
  const { enabledFeatures } = useAuth();
  const autoprojectsEnabled = enabledFeatures.includes(AUTOPROJECTS_FEATURE);
  const activeAutoProjects = useAutoProjects({ enabled: autoprojectsEnabled });
  const archivedAutoProjects = useAutoProjects({ archived: true, enabled: autoprojectsEnabled });

  // The sources as the server last returned them, and the checkboxes.
  const [saved, setSaved] = useState<ProjectDocSourcesResponse | null>(null);
  const [selected, setSelected] = useState<Selection>(NOTHING);
  const [loadError, setLoadError] = useState<string | null>(null);
  const { saveStatus, saveError, runSave, resetSaveStatus } = useSaveStatus();

  // Sources the server reports that are not in the context's project list
  // come last, so the user can still clear them.
  const projectRows = useMemo<SourceRow[]>(() => {
    const known = new Set(projects.map((p) => p.id));
    return [
      ...projects
        .filter((p) => p.public && p.id !== projectId)
        .map((p) => ({ id: p.id, name: p.name, chip: p.archived ? 'Archived' : null })),
      ...(saved?.sources ?? [])
        .filter((s) => !known.has(s.id))
        .map((s) => ({ id: s.id, name: s.name, chip: 'Not available' })),
    ];
  }, [projects, projectId, saved]);

  const autoprojectRows = useMemo<SourceRow[]>(() => {
    if (!autoprojectsEnabled) return [];
    const listed = [...activeAutoProjects.autoprojects, ...archivedAutoProjects.autoprojects];
    const rows = new Map<string, SourceRow>();
    // The saved sources come last: they only add a row a failed list is missing.
    for (const a of [...listed, ...(saved?.autoproject_sources ?? [])]) {
      if (a.public && !rows.has(a.id)) {
        rows.set(a.id, { id: a.id, name: a.title, chip: a.archived ? 'Archived' : null });
      }
    }
    return [...rows.values()];
  }, [autoprojectsEnabled, activeAutoProjects.autoprojects, archivedAutoProjects.autoprojects, saved]);

  useEffect(() => {
    let cancelled = false;
    setSaved(null);
    setLoadError(null);
    resetSaveStatus();
    fetchProjectDocSources(projectId)
      .then((res) => {
        if (cancelled) return;
        setSaved(res);
        setSelected(selectionOf(res));
      })
      .catch((err) => {
        if (cancelled) return;
        setLoadError(err instanceof ApiClientError ? err.message : 'Failed to load project access');
      });
    return () => {
      cancelled = true;
    };
  }, [projectId, resetSaveStatus]);

  const toggle = useCallback((kind: keyof Selection, id: string, checked: boolean) => {
    resetSaveStatus();
    setSelected((prev) => {
      const others = prev[kind].filter((x) => x !== id);
      return { ...prev, [kind]: checked ? [...others, id] : others };
    });
  }, [resetSaveStatus]);

  const savedSelection = useMemo(() => (saved ? selectionOf(saved) : NOTHING), [saved]);
  const autoprojectsDirty = !sameSet(savedSelection.autoprojects, selected.autoprojects);
  const dirty = saved !== null
    && (autoprojectsDirty || !sameSet(savedSelection.projects, selected.projects));

  const handleDiscard = useCallback(() => {
    setSelected(savedSelection);
    resetSaveStatus();
  }, [savedSelection, resetSaveStatus]);

  const handleSave = useCallback(async () => {
    await runSave(async () => {
      const res = await updateProjectDocSources(projectId, {
        source_project_ids: selected.projects,
        ...(autoprojectsDirty ? { source_autoproject_ids: selected.autoprojects } : {}),
      });
      setSaved(res);
      setSelected(selectionOf(res));
    }, 'Failed to save project access:');
  }, [projectId, selected, autoprojectsDirty, runSave]);

  const isSaving = saveStatus === 'saving';
  const loading = saved === null || activeAutoProjects.loading || archivedAutoProjects.loading;
  const autoprojectsError = activeAutoProjects.error ?? archivedAutoProjects.error;
  const hasChoices = projectRows.length > 0 || autoprojectRows.length > 0;
  const kinds = autoprojectsEnabled ? 'public projects and public AutoProjects' : 'public projects';

  const renderGroup = (kind: keyof Selection, title: string, rows: SourceRow[]) =>
    rows.length > 0 && (
      <>
        {autoprojectsEnabled && <h4 className="project-doc-sources-group-title">{title}</h4>}
        <div className="project-doc-sources-list" role="group" aria-label={title}>
          {rows.map((row) => (
            <label key={row.id} className="project-doc-source-row">
              <input
                type="checkbox"
                checked={selected[kind].includes(row.id)}
                disabled={isSaving}
                onChange={(e) => toggle(kind, row.id, e.target.checked)}
              />
              <span className="project-doc-source-name">{row.name}</span>
              {row.chip && <span className="project-doc-source-chip">{row.chip}</span>}
            </label>
          ))}
        </div>
      </>
    );

  let body;
  if (loadError) {
    body = <div className="project-settings-error">{loadError}</div>;
  } else if (loading) {
    body = <div className="project-settings-loading">Loading project access...</div>;
  } else {
    body = (
      <>
        {autoprojectsError && <div className="project-settings-error">{autoprojectsError}</div>}
        {renderGroup('projects', 'Public projects', projectRows)}
        {renderGroup('autoprojects', 'Public AutoProjects', autoprojectRows)}
        {!hasChoices && !autoprojectsError && (
          <div className="project-doc-sources-empty">
            You have no {autoprojectsEnabled ? 'public projects or public AutoProjects' : 'public projects'}.
            {' '}Create one to give this project access to its docs and tables.
          </div>
        )}
      </>
    );
  }

  return (
    <div className="project-doc-sources">
      <h3>Project Access</h3>
      <p className="project-doc-sources-intro">
        Let conversations in this project read the Quest Docs and Quest Tables
        of your {kinds}. Each one you tick covers both its docs and its
        tables. Access is read-only: conversations here can look things up in
        those docs and tables but never change them, and your {kinds} never
        see this project's docs or tables.
      </p>
      {body}
      {!loadError && !loading && hasChoices && (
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
