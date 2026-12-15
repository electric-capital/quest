/**
 * Pure tree and sorting helpers for AutoProject folders.
 *
 * The backend returns the user's folders as a flat list (GET
 * /app/api/autoprojects/folders). Everything the sidebar, folder grid,
 * breadcrumbs and folder picker need is derived here with no React or I/O so
 * it stays fast and unit-testable.
 */

import type { AutoProjectFolder } from '../api/types';
import { parseUTCTimestamp } from './formatters';

function compareNames(a: AutoProjectFolder, b: AutoProjectFolder): number {
  const cmp = a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
  if (cmp !== 0) return cmp;
  if (a.created_at !== b.created_at) return a.created_at < b.created_at ? -1 : 1;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

function timestampMs(ts: string | null): number | null {
  if (!ts) return null;
  const ms = parseUTCTimestamp(ts).getTime();
  return Number.isNaN(ms) ? null : ms;
}

/**
 * Pinned folders for the sidebar AutoProjects section, ordered by `pinned_at`
 * ascending (pin order, so renaming a pinned shortcut does not jump it), then
 * by name ascending.
 */
export function derivePinnedFolders(folders: AutoProjectFolder[]): AutoProjectFolder[] {
  return folders
    .filter((f) => f.pinned)
    .sort((a, b) => {
      const ta = timestampMs(a.pinned_at);
      const tb = timestampMs(b.pinned_at);
      if (ta !== null && tb !== null && ta !== tb) return ta - tb;
      if (ta !== null && tb === null) return -1;
      if (ta === null && tb !== null) return 1;
      if (a.pinned_at && b.pinned_at && a.pinned_at !== b.pinned_at) {
        return a.pinned_at < b.pinned_at ? -1 : 1;
      }
      return compareNames(a, b);
    });
}

/** Direct child folders of `parentId` (null = root), sorted alphabetically. */
export function deriveSubfolders(
  folders: AutoProjectFolder[],
  parentId: string | null,
): AutoProjectFolder[] {
  return folders.filter((f) => f.parent_id === parentId).sort(compareNames);
}

/**
 * Ancestor chain from root down to `folderId` inclusive, or `[]` when
 * `folderId` is null or not found. Cycle-safe.
 */
export function buildFolderBreadcrumbs(
  folders: AutoProjectFolder[],
  folderId: string | null,
): AutoProjectFolder[] {
  if (!folderId) return [];
  const byId = new Map(folders.map((f) => [f.id, f]));
  const chain: AutoProjectFolder[] = [];
  const visited = new Set<string>();
  let curr: string | null = folderId;
  while (curr && !visited.has(curr)) {
    const folder = byId.get(curr);
    if (!folder) break;
    visited.add(curr);
    chain.push(folder);
    curr = folder.parent_id;
  }
  chain.reverse();
  return chain;
}

/**
 * Set of `folderId` and all of its descendants (used to disable invalid targets
 * when moving a folder). Cycle-safe.
 */
export function collectDescendantFolderIds(
  folders: AutoProjectFolder[],
  folderId: string,
): Set<string> {
  const childrenByParent = new Map<string, string[]>();
  for (const f of folders) {
    if (f.parent_id) {
      const list = childrenByParent.get(f.parent_id);
      if (list) list.push(f.id);
      else childrenByParent.set(f.parent_id, [f.id]);
    }
  }
  const result = new Set<string>([folderId]);
  const stack = [folderId];
  while (stack.length > 0) {
    const current = stack.pop()!;
    for (const childId of childrenByParent.get(current) ?? []) {
      if (!result.has(childId)) {
        result.add(childId);
        stack.push(childId);
      }
    }
  }
  return result;
}

export interface FlattenedFolderNode {
  folder: AutoProjectFolder;
  depth: number;
}

/**
 * Depth-first list of all folders with their nesting depth (0 for root
 * folders), children sorted alphabetically at each level. Orphaned rows (if a
 * parent is missing during a partial update) are placed at depth 0 so nothing
 * disappears.
 */
export function flattenFolderTree(folders: AutoProjectFolder[]): FlattenedFolderNode[] {
  const ids = new Set(folders.map((f) => f.id));
  const childrenByParent = new Map<string | null, AutoProjectFolder[]>();
  for (const f of folders) {
    const parentKey = f.parent_id && ids.has(f.parent_id) ? f.parent_id : null;
    const list = childrenByParent.get(parentKey);
    if (list) list.push(f);
    else childrenByParent.set(parentKey, [f]);
  }
  for (const list of childrenByParent.values()) {
    list.sort(compareNames);
  }

  const out: FlattenedFolderNode[] = [];
  const visited = new Set<string>();
  const walk = (parentKey: string | null, depth: number) => {
    for (const folder of childrenByParent.get(parentKey) ?? []) {
      if (visited.has(folder.id)) continue;
      visited.add(folder.id);
      out.push({ folder, depth });
      walk(folder.id, depth + 1);
    }
  };
  walk(null, 0);
  return out;
}

/** Human-readable path like `"Engineering / Q4"`, or `""` for root / unknown. */
export function formatFolderPathLabel(
  folders: AutoProjectFolder[],
  folderId: string | null,
): string {
  return buildFolderBreadcrumbs(folders, folderId)
    .map((f) => f.name)
    .join(' / ');
}
