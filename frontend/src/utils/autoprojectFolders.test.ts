import { describe, expect, it } from 'vitest';
import type { AutoProjectFolder } from '../api/types';
import {
  buildFolderBreadcrumbs,
  collectDescendantFolderIds,
  derivePinnedFolders,
  deriveSubfolders,
  flattenFolderTree,
  formatFolderPathLabel,
} from './autoprojectFolders';

function folder(
  id: string,
  name: string,
  overrides: Partial<AutoProjectFolder> = {},
): AutoProjectFolder {
  return {
    id,
    name,
    parent_id: null,
    pinned: false,
    pinned_at: null,
    subfolder_count: 0,
    autoproject_count: 0,
    created_at: '2026-12-01T10:00:00',
    updated_at: '2026-12-01T10:00:00',
    ...overrides,
  };
}

describe('autoprojectFolders helpers', () => {
  it('orders pinned folders by pinned_at ascending, then name', () => {
    const list = [
      folder('f1', 'Zebra', { pinned: true, pinned_at: '2026-12-02T10:00:00' }),
      folder('f2', 'Alpha', { pinned: false }),
      folder('f3', 'Beta', { pinned: true, pinned_at: '2026-12-01T10:00:00' }),
      folder('f4', 'Gamma', { pinned: true, pinned_at: null }),
    ];
    expect(derivePinnedFolders(list).map((f) => f.id)).toEqual(['f3', 'f1', 'f4']);
  });

  it('returns direct subfolders sorted alphabetically', () => {
    const list = [
      folder('r2', 'zebra'),
      folder('r1', 'Alpha'),
      folder('c1', 'Child', { parent_id: 'r1' }),
    ];
    expect(deriveSubfolders(list, null).map((f) => f.id)).toEqual(['r1', 'r2']);
    expect(deriveSubfolders(list, 'r1').map((f) => f.id)).toEqual(['c1']);
    expect(deriveSubfolders(list, 'r2')).toEqual([]);
  });

  it('builds arbitrarily deep breadcrumbs and formats labels safely', () => {
    const list = [
      folder('f1', 'Engineering'),
      folder('f2', 'Platform', { parent_id: 'f1' }),
      folder('f3', 'Storage', { parent_id: 'f2' }),
      folder('f4', 'Migrations', { parent_id: 'f3' }),
    ];
    expect(buildFolderBreadcrumbs(list, 'f4').map((f) => f.id)).toEqual([
      'f1', 'f2', 'f3', 'f4',
    ]);
    expect(formatFolderPathLabel(list, 'f4')).toBe('Engineering / Platform / Storage / Migrations');
    expect(buildFolderBreadcrumbs(list, null)).toEqual([]);
  });

  it('collects descendants including self for cycle-safe move pickers', () => {
    const list = [
      folder('a', 'A'),
      folder('b', 'B', { parent_id: 'a' }),
      folder('c', 'C', { parent_id: 'b' }),
      folder('d', 'D'),
    ];
    expect([...collectDescendantFolderIds(list, 'a')].sort()).toEqual(['a', 'b', 'c']);
    expect([...collectDescendantFolderIds(list, 'd')]).toEqual(['d']);
  });

  it('flattens the folder tree in DFS alphabetical order with depths', () => {
    const list = [
      folder('b', 'Beta'),
      folder('a', 'Alpha'),
      folder('a2', 'Sub Two', { parent_id: 'a' }),
      folder('a1', 'Sub One', { parent_id: 'a' }),
      folder('a1x', 'Deep', { parent_id: 'a1' }),
    ];
    expect(flattenFolderTree(list).map((n) => `${n.folder.id}:${n.depth}`)).toEqual([
      'a:0',
      'a1:1',
      'a1x:2',
      'a2:1',
      'b:0',
    ]);
  });
});
