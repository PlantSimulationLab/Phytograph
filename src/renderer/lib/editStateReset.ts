import type { CloudEditState } from './pointCloudTypes';

/**
 * The edit state a cloud is left with once an edit has been committed: no draft
 * transform and no erased indices, but still everything that says how its
 * CURRENT octree has to be drawn.
 *
 * A committed edit no longer implies a new octree. Crop, erase and Remove Points
 * change the session in milliseconds and leave the old octree on screen until a
 * background rebuild lands (never, for an erase nobody bakes), so these fields
 * still apply to what is drawn:
 *
 *  - `storedPose`: without it a registered or rotated cloud jumps back to its old
 *    position, and the guard that reconciles the two frames before a screen-space
 *    edit (`hasStoredPose`) finds nothing to reconcile, so the next erase or label
 *    stroke hits points other than the ones under the brush.
 *  - `drawnFrom`: without it a split child shows its parent's other classes again.
 *
 * Both retire themselves, so keeping them past a rebuild is safe: the pose applies
 * only to the octree id it was made for, and the class mask is cleared when
 * another octree is drawn. Build the state here rather than from an object
 * literal, which silently drops whatever field it does not list.
 */
export function committedEditState(
  current: CloudEditState | undefined,
  opts: {
    /** Also keep the masks standing in for deletions the drawn octree still
     *  contains. False when the octree has just been rebuilt without them. */
    keepDeletionMasks: boolean;
  },
): CloudEditState {
  return {
    translation: { x: 0, y: 0, z: 0 },
    erasedIndices: new Set<number>(),
    ...(current?.storedPose ? { storedPose: current.storedPose } : {}),
    ...(current?.drawnFrom ? { drawnFrom: current.drawnFrom } : {}),
    ...(opts.keepDeletionMasks
      ? {
          pendingDeletes: current?.pendingDeletes ?? [],
          pendingDeletedCount: current?.pendingDeletedCount ?? 0,
          ...(current?.committedFilters ? { committedFilters: current.committedFilters } : {}),
        }
      : {}),
  };
}
