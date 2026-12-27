import { describe, expect, it } from 'vitest';
import type { Scan } from '../lib/scan';
import { scansHoldingUnrecordedEdits } from './unrecordedEdits';

const ranges = {};
const scan = (id: string, octree: object, extra: object = {}): Scan => ({
  id, label: id, visible: true, color: '#fff',
  data: { pointCount: 5, octree: { cacheId: 'c', attributeRanges: ranges, ...octree }, ...extra },
} as unknown as Scan);
const added = (...scans: Scan[]) => ({
  label: 'Add scan',
  actions: scans.map((s) => ({ t: 'add' as const, kind: 'scan' as const, id: s.id, object: s })),
});
const kept = (...args: Parameters<typeof scansHoldingUnrecordedEdits>) =>
  scansHoldingUnrecordedEdits(...args).map((s) => s.id);

describe('scansHoldingUnrecordedEdits', () => {
  const a = scan('a', {});
  const b = scan('b', {});

  it('lets an untouched import be undone', () => {
    expect(kept(added(a, b), [a, b])).toEqual([]);
    expect(kept(added(a), [])).toEqual([]);
    expect(kept(undefined, [a])).toEqual([]);
  });

  it('does not count an erase or a stroke, which have undo steps of their own', () => {
    const marked = { ...a, sourcePath: undefined, data: { ...a.data!, octree: { ...a.data!.octree!, divergedFromSource: true } } };
    expect(kept(added(a), [marked])).toEqual([]);
  });

  it('keeps a cloud whose octree or columns were replaced, and names only that one', () => {
    expect(kept(added(a, b), [a, scan('b', { cacheId: 'rebuilt' })])).toEqual(['b']);
    expect(kept(added(a), [scan('a', { attributeRanges: { ground_class: {} } })])).toEqual(['a']);
    expect(kept(added(a), [scan('a', {}, { pointCount: 4 })])).toEqual(['a']);
  });

  it('leaves a step alone when undoing it also brings something back', () => {
    const stitch = added(a);
    const withRemove = { ...stitch, actions: [
      { t: 'remove' as const, kind: 'scan' as const, id: 'b', index: 0, object: b }, ...stitch.actions] };
    expect(kept(withRemove, [scan('a', { cacheId: 'rebuilt' })])).toEqual([]);
  });
});
