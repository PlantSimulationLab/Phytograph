import type { PointCloudData } from '../lib/pointCloudTypes';
import type { Scan } from '../lib/scan';
import type { HistoryTransaction } from './sceneActions';

/**
 * Whether a cloud's data changed in a way undo has no record of: a segmentation,
 * computed normals, a baked label column, recovered misses. Those replace the
 * cloud's data outright.
 *
 * `divergedFromSource` alone does not count: an erase or a label stroke sets it, and
 * those have undo steps of their own.
 */
export function dataReplaced(
  before: PointCloudData | undefined, after: PointCloudData | undefined,
): boolean {
  if (before === after || !after) return false;
  if (!before) return true;
  const differs = (a: object, b: object, ignored: string) =>
    [...new Set([...Object.keys(a), ...Object.keys(b)])].some((k) =>
      k !== ignored && (a as Record<string, unknown>)[k] !== (b as Record<string, unknown>)[k]);
  if (!before.octree || !after.octree) return differs(before, after, '');
  return differs(before, after, 'octree') || differs(before.octree, after.octree, 'divergedFromSource');
}

/**
 * The scans that undoing `tx` would take away along with work undo cannot give back.
 *
 * Pressing Cmd+Z after segmenting a fresh import used to undo the only step there was,
 * the import, so the cloud vanished with its segmentation; any other action before a
 * redo then freed its session for good. A step that also restores something (a stitch
 * puts its inputs back) is left alone.
 */
export function scansHoldingUnrecordedEdits(
  tx: HistoryTransaction | undefined, scans: readonly Scan[],
): Scan[] {
  if (!tx || !tx.actions.every((a) => a.t === 'add')) return [];
  const live = new Map(scans.map((s) => [s.id, s]));
  return tx.actions.flatMap((a) => {
    const scan = a.t === 'add' && a.kind === 'scan' ? live.get(a.id) : undefined;
    return scan && a.t === 'add' && dataReplaced((a.object as Scan).data, scan.data) ? [scan] : [];
  });
}
