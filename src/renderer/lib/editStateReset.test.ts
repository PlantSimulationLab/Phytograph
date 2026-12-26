import { describe, expect, it } from 'vitest';
import { committedEditState } from './editStateReset';
import { composeCloudPose, hasStoredPose } from './octreePoseCompose';
import type { CloudEditState } from './pointCloudTypes';

const pivot = { x: 0, y: 0, z: 0 };
const REGION = { kind: 'box' as const, min: [0, 0, 0] as [number, number, number], max: [1, 1, 1] as [number, number, number] };

// A registered split child, mid-edit: every field a committed edit has to rule on.
const state = (): CloudEditState => ({
  translation: { x: 5, y: 0, z: 0 },
  rotation: { x: 0, y: 0, z: 45 },
  erasedIndices: new Set([1, 2]),
  pendingDeletes: [REGION],
  pendingDeletedCount: 7,
  committedFilters: {} as CloudEditState['committedFilters'],
  drawnFrom: { cacheId: 'parent', filters: {} as never },
  storedPose: { translation: { x: 3, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 12 }, pivot, cacheId: 'oct' },
});

describe('committedEditState', () => {
  it('still draws a registered cloud where it is after a crop', () => {
    const before = state();
    const after = committedEditState(before, { keepDeletionMasks: true });
    // The draft is spent; the committed pose is not.
    const settled = { ...before, translation: pivot, rotation: undefined };
    expect(composeCloudPose(after, 'oct', pivot)).toEqual(composeCloudPose(settled, 'oct', pivot));
    // The guard that reconciles the frames before an erase or a label stroke.
    expect(hasStoredPose(after, 'oct')).toBe(true);
  });

  it('keeps a split child masked to its own class', () => {
    for (const keepDeletionMasks of [true, false]) {
      expect(committedEditState(state(), { keepDeletionMasks }).drawnFrom?.cacheId).toBe('parent');
    }
  });

  it('drops the draft, and the deletion masks only when the octree no longer needs them', () => {
    const kept = committedEditState(state(), { keepDeletionMasks: true });
    expect(kept.translation).toEqual(pivot);
    expect(kept.rotation).toBeUndefined();
    expect(kept.erasedIndices.size).toBe(0);
    expect(kept.pendingDeletes).toEqual([REGION]);
    expect(kept.pendingDeletedCount).toBe(7);
    expect(kept.committedFilters).toBeDefined();

    const rebuilt = committedEditState(state(), { keepDeletionMasks: false });
    expect(rebuilt.pendingDeletes).toBeUndefined();
    expect(rebuilt.pendingDeletedCount).toBeUndefined();
    expect(rebuilt.committedFilters).toBeUndefined();
  });

  it('starts clean for a cloud with no state', () => {
    expect(committedEditState(undefined, { keepDeletionMasks: false }))
      .toEqual({ translation: pivot, erasedIndices: new Set() });
  });
});
