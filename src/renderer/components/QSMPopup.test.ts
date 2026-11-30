import { describe, it, expect } from 'vitest';
import { seedQSMSelection, defaultQSMMultiMode } from './QSMPopup';

const set = (...ids: string[]) => new Set(ids);

describe('seedQSMSelection', () => {
  it('honors the panel selection, intersected with eligibility', () => {
    // Panel had scan B selected; both A and B are eligible → check B only (NOT A).
    const result = seedQSMSelection(['A', 'B'], set('B'));
    expect([...result]).toEqual(['B']);
  });

  it('does NOT select a different scan when the selected one is ineligible', () => {
    // Panel had B selected, but only A is eligible (e.g. B is a params-only scan
    // with no point data). Must select NOTHING — never silently check A.
    const result = seedQSMSelection(['A'], set('B'));
    expect([...result]).toEqual([]);
  });

  it('defaults to all eligible when nothing was selected in the panel', () => {
    const result = seedQSMSelection(['A', 'B'], set());
    expect([...result].sort()).toEqual(['A', 'B']);
  });

  it('intersects a multi-scan selection with eligibility', () => {
    const result = seedQSMSelection(['A', 'C'], set('A', 'B', 'C'));
    expect([...result].sort()).toEqual(['A', 'C']);
  });

  it('re-seeds purely from the new selection (no carry-over from a prior open)', () => {
    const firstOpen = seedQSMSelection(['A', 'B'], set('A'));
    expect([...firstOpen]).toEqual(['A']);
    const reopen = seedQSMSelection(['A', 'B'], set('B'));
    expect([...reopen]).toEqual(['B']);
  });
});

describe('defaultQSMMultiMode', () => {
  const box = (x0: number, x1: number) =>
    ({ min: [x0, 0, 0] as [number, number, number], max: [x1, 1, 1] as [number, number, number] });

  it('fuses views whose boxes overlap (one tree)', () => {
    expect(defaultQSMMultiMode([box(0, 2), box(1, 3)])).toBe('aggregate');
  });

  it('builds one QSM per scan when the boxes are apart (separate trees)', () => {
    // The walnut leaf-off pair: two trees whose boxes are ~3.5 m apart. Fusing
    // them modeled only the larger tree.
    expect(defaultQSMMultiMode([box(2, 6), box(-5, -1.5)])).toBe('per-scan');
  });

  it('needs every scan linked to the rest, not just one pair', () => {
    expect(defaultQSMMultiMode([box(0, 2), box(1, 3), box(10, 12)])).toBe('per-scan');
    // A chain counts as linked: A meets B, B meets C.
    expect(defaultQSMMultiMode([box(0, 2), box(1.5, 4), box(3.5, 6)])).toBe('aggregate');
  });

  it('keeps fusing when a scan has no hits-only box to judge by', () => {
    expect(defaultQSMMultiMode([box(0, 2), undefined])).toBe('aggregate');
  });
});
